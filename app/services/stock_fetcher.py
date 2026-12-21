"""
Fetches stock symbols from NASDAQ and categorizes by market cap.
Adapted from stock_api_V2. Uses a local JSON cache to avoid repeated lookups.

The on-disk cache (settings.stocks_cache_file) is the single source of truth
for the stock universe. Screening reads NEVER trigger an inline rebuild;
rebuilds happen only through update_stocks_database(), which is serialized
behind a module-level lock.
"""

import json
import logging
import os
import random
import threading
import time
import urllib.request
from datetime import datetime
from typing import Dict, List, Any, Optional
from concurrent.futures import ThreadPoolExecutor, as_completed

import yfinance as yf
from yfinance.exceptions import YFRateLimitError

from app.core.config import settings
from app.core.exceptions import StockUniverseUnavailableError
from app.schemas.common import MarketCapCategory

logger = logging.getLogger(__name__)

NASDAQ_FTP_URL = "ftp://ftp.nasdaqtrader.com/SymbolDirectory/nasdaqlisted.txt"

LAST_UPDATED_FORMAT = "%Y-%m-%d %H:%M:%S"

MARKET_CAP_THRESHOLDS = {
    MarketCapCategory.mega_cap: 200e9,
    MarketCapCategory.large_cap: 10e9,
    MarketCapCategory.mid_cap: 2e9,
    MarketCapCategory.small_cap: 300e6,
}

# In-memory copy of the parsed cache file, keyed on the file's mtime so the
# ~788KB JSON is parsed once instead of on every request.
_cache_lock = threading.Lock()
_mem_cache: Optional[Dict[str, Any]] = None
_mem_cache_mtime: Optional[float] = None

# Serializes rebuilds so concurrent callers cannot launch duplicate
# 20-worker rebuild storms.
_refresh_lock = threading.Lock()
# Guards _refresh_in_progress so try_claim_refresh() is an atomic
# check-and-set instead of a racy read followed by a later write.
_refresh_state_lock = threading.Lock()
_refresh_in_progress = False


def _get_market_cap_category(market_cap: float) -> str:
    """Map a raw market cap to its category name (the enum's .value string)."""
    if market_cap >= MARKET_CAP_THRESHOLDS[MarketCapCategory.mega_cap]:
        return MarketCapCategory.mega_cap.value
    elif market_cap >= MARKET_CAP_THRESHOLDS[MarketCapCategory.large_cap]:
        return MarketCapCategory.large_cap.value
    elif market_cap >= MARKET_CAP_THRESHOLDS[MarketCapCategory.mid_cap]:
        return MarketCapCategory.mid_cap.value
    elif market_cap >= MARKET_CAP_THRESHOLDS[MarketCapCategory.small_cap]:
        return MarketCapCategory.small_cap.value
    return MarketCapCategory.micro_cap.value


def _fetch_nasdaq_symbols() -> List[str]:
    try:
        with urllib.request.urlopen(NASDAQ_FTP_URL, timeout=30) as response:
            content = response.read().decode("utf-8")

        symbols = []
        for line in content.strip().split("\n")[1:]:
            if not line.strip():
                continue
            parts = line.split("|")
            if len(parts) >= 8 and parts[6].strip() == "N":
                symbols.append(parts[0].strip())
        return symbols
    except Exception as e:
        logger.error("Error fetching NASDAQ symbols from %s: %s", NASDAQ_FTP_URL, e)
        return []


# One pacing gate shared by every rebuild worker: each request reserves the
# next send slot so the pool's aggregate rate stays at universe_fetch_rps,
# and a 429 seen by any thread pushes the gate forward for all of them.
_throttle_lock = threading.Lock()
_next_request_at = 0.0


def _throttle_wait() -> None:
    """Block until this thread's reserved request slot arrives."""
    global _next_request_at
    interval = 1.0 / settings.universe_fetch_rps
    with _throttle_lock:
        now = time.monotonic()
        wait = max(0.0, _next_request_at - now)
        _next_request_at = max(_next_request_at, now) + interval
    if wait > 0:
        time.sleep(wait)


def _yahoo_cooldown(seconds: float) -> None:
    """Pause ALL workers: a 429 is per-IP, so per-thread backoff is useless."""
    global _next_request_at
    with _throttle_lock:
        _next_request_at = max(_next_request_at, time.monotonic() + seconds)


def _fetch_info_throttled(symbol: str) -> Dict[str, Any]:
    """
    Ticker.info behind the shared pacing gate. On a 429, applies a global
    cooldown (doubled per attempt, with jitter so retries don't re-stampede)
    and retries; raises YFRateLimitError once retries are exhausted.
    """
    attempt = 0
    while True:
        _throttle_wait()
        try:
            return yf.Ticker(symbol).info
        except YFRateLimitError:
            if attempt >= settings.universe_fetch_retries:
                raise
            cooldown = settings.universe_fetch_cooldown_seconds * (2 ** attempt)
            cooldown *= 1.0 + random.random() * 0.25
            logger.debug(
                "Rate limited on %s; cooling down %.0fs (retry %d/%d)",
                symbol, cooldown, attempt + 1, settings.universe_fetch_retries,
            )
            _yahoo_cooldown(cooldown)
            attempt += 1


def _check_single_symbol(symbol: str) -> Optional[Dict[str, Any]]:
    """
    Info dict for a symbol, or None when Yahoo has no positive market cap
    for it. Fetch failures (including persistent rate limiting) propagate
    so the rebuild can fall back to the previous cache entry instead of
    discarding the symbol.
    """
    info = _fetch_info_throttled(symbol)
    market_cap = info.get("marketCap", 0)
    if market_cap and market_cap > 0:
        return {
            "symbol": symbol,
            "market_cap": market_cap,
            "category": _get_market_cap_category(market_cap),
            "name": info.get("longName", symbol),
            "sector": info.get("sector", "N/A"),
            "industry": info.get("industry", "N/A"),
        }
    return None


def _load_cache() -> Optional[Dict[str, Any]]:
    """
    Load the universe cache, using an in-memory copy keyed on the file's
    mtime so the JSON is only parsed when the file actually changes.
    """
    global _mem_cache, _mem_cache_mtime

    cache_file = settings.stocks_cache_file
    try:
        mtime = os.path.getmtime(cache_file)
    except OSError:
        return None

    with _cache_lock:
        if _mem_cache is not None and _mem_cache_mtime == mtime:
            return _mem_cache

        try:
            with open(cache_file, "r") as f:
                data = json.load(f)
        except Exception as e:
            logger.warning(
                "Universe cache file %s exists but failed to parse: %s",
                cache_file, e,
            )
            return None

        if not (isinstance(data, dict) and "stocks" in data):
            logger.warning(
                "Universe cache file %s has an unexpected structure "
                "(missing 'stocks' key); ignoring it", cache_file,
            )
            return None

        _mem_cache = data
        # Re-stat inside the lock (mirroring _save_cache): the file may have
        # been atomically replaced between the getmtime above and the open(),
        # and storing the pre-lock mtime would force a needless re-parse on
        # the next request.
        try:
            _mem_cache_mtime = os.path.getmtime(cache_file)
        except OSError:
            _mem_cache_mtime = mtime
        return data


def _save_cache(data: Dict[str, Any]) -> None:
    """
    Atomically write the cache: dump to a sibling .tmp file, then
    os.replace() it over the real file. An interrupted refresh must never
    truncate the only copy of the universe.
    """
    global _mem_cache, _mem_cache_mtime

    cache_file = settings.stocks_cache_file
    tmp_file = cache_file + ".tmp"
    with open(tmp_file, "w") as f:
        json.dump(data, f, indent=2)
    os.replace(tmp_file, cache_file)

    with _cache_lock:
        _mem_cache = data
        try:
            _mem_cache_mtime = os.path.getmtime(cache_file)
        except OSError as e:
            logger.warning("Could not stat freshly written cache file %s: %s", cache_file, e)
            _mem_cache_mtime = None


def _rebuild_database() -> Dict[str, Any]:
    """Fetch the NASDAQ symbol list and rebuild the categorized cache."""
    symbols = _fetch_nasdaq_symbols()
    if not symbols:
        cached = _load_cache()
        if cached:
            logger.warning("NASDAQ symbol fetch failed; serving existing cache instead")
            return cached
        logger.error("NASDAQ symbol fetch failed and no cache exists; universe unavailable")
        return {"error": "No stocks available"}

    logger.info(
        "Rebuilding stock universe: %d symbols, %d workers, %.1f req/s",
        len(symbols), settings.max_workers, settings.universe_fetch_rps,
    )

    categorized: Dict[str, list] = {
        MarketCapCategory.mega_cap.value: [],
        MarketCapCategory.large_cap.value: [],
        MarketCapCategory.mid_cap.value: [],
        MarketCapCategory.small_cap.value: [],
        MarketCapCategory.micro_cap.value: [],
        "uncategorized": [],
    }

    # Previous entries by symbol: when a fetch fails outright (e.g. still
    # rate limited after retries), keep the stale entry rather than dropping
    # the symbol to "uncategorized" and wiping data we already had.
    previous_by_symbol: Dict[str, Dict[str, Any]] = {}
    previous = _load_cache()
    if previous:
        for entries in previous.get("stocks", {}).values():
            if not isinstance(entries, list):
                continue
            for entry in entries:
                if entry.get("symbol") and entry.get("category") in categorized:
                    previous_by_symbol[entry["symbol"]] = entry

    failed = reused = 0
    with ThreadPoolExecutor(max_workers=settings.max_workers) as pool:
        futures = {pool.submit(_check_single_symbol, s): s for s in symbols}
        for future in as_completed(futures):
            symbol = futures[future]
            try:
                result = future.result()
                if result:
                    categorized[result["category"]].append(result)
                else:
                    categorized["uncategorized"].append({"symbol": symbol})
            except Exception as e:
                logger.warning("Failed to fetch market-cap info for %s: %s", symbol, e)
                failed += 1
                stale = previous_by_symbol.get(symbol)
                if stale:
                    reused += 1
                    categorized[stale["category"]].append(stale)
                else:
                    categorized["uncategorized"].append({"symbol": symbol})

    if failed:
        logger.warning(
            "Universe rebuild: %d of %d symbols failed to fetch; "
            "reused stale cache entries for %d of them",
            failed, len(symbols), reused,
        )

    data = {
        "stocks": categorized,
        "last_updated": time.strftime(LAST_UPDATED_FORMAT),
        "summary": {cat: len(lst) for cat, lst in categorized.items()},
    }
    _save_cache(data)
    logger.info("Stock universe rebuilt: %s", data["summary"])
    return data


def update_stocks_database(force: bool = False) -> Dict[str, Any]:
    """
    Rebuild or load the market-cap cache.

    Guarded by a module-level lock with a double-checked cache read so
    concurrent callers cannot launch duplicate rebuilds: whoever loses the
    race re-loads the cache the winner just wrote and returns it.
    """
    global _refresh_in_progress

    if not force:
        cached = _load_cache()
        if cached:
            return cached

    with _refresh_lock:
        # Double check: another caller may have finished a rebuild while
        # we were waiting on the lock.
        if not force:
            cached = _load_cache()
            if cached:
                return cached

        with _refresh_state_lock:
            _refresh_in_progress = True
        try:
            return _rebuild_database()
        finally:
            with _refresh_state_lock:
                _refresh_in_progress = False


def get_symbols_by_categories(categories: List[MarketCapCategory]) -> List[Dict[str, Any]]:
    """
    Return stock info dicts for the requested market-cap categories,
    from the cache ONLY. Each dict has at least: symbol, name, market_cap,
    sector.

    Raises StockUniverseUnavailableError if the cache is missing or
    unreadable. NEVER triggers an inline rebuild: a screening request must
    not absorb a multi-minute, 4000-ticker rebuild.
    """
    data = _load_cache()
    if not data:
        raise StockUniverseUnavailableError()

    stocks_map = data.get("stocks", {})
    results: List[Dict[str, Any]] = []
    seen: set = set()

    for cat in categories:
        cat_key = cat.value if isinstance(cat, MarketCapCategory) else str(cat)
        for entry in stocks_map.get(cat_key, []):
            sym = entry.get("symbol")
            if sym and sym not in seen:
                seen.add(sym)
                results.append(entry)

    return results


def get_stock_info_for_symbols(symbols: List[str]) -> List[Dict[str, Any]]:
    """
    Watchlist helper: return info dicts for explicit symbols, preserving
    input order. Uses cache entries when present; falls back to bare
    {"symbol": SYM} dicts otherwise. Dedupes and uppercases. NEVER raises,
    even when no cache exists.
    """
    info_by_symbol: Dict[str, Dict[str, Any]] = {}
    data = _load_cache()
    if data:
        for entries in data.get("stocks", {}).values():
            if not isinstance(entries, list):
                continue
            for entry in entries:
                sym = entry.get("symbol")
                if sym:
                    info_by_symbol[str(sym).upper()] = entry

    results: List[Dict[str, Any]] = []
    seen: set = set()
    for raw in symbols:
        if not raw:
            continue
        sym = str(raw).strip().upper()
        if not sym or sym in seen:
            continue
        seen.add(sym)
        results.append(info_by_symbol.get(sym, {"symbol": sym}))

    return results


def _compute_staleness_days(last_updated: Optional[str]) -> Optional[int]:
    """Days since last_updated, or None if missing/unparseable."""
    if not last_updated:
        return None
    try:
        updated_at = datetime.strptime(last_updated, LAST_UPDATED_FORMAT)
    except (ValueError, TypeError) as e:
        logger.warning("Could not parse universe last_updated %r: %s", last_updated, e)
        return None
    return max(0, (datetime.now() - updated_at).days)


def get_universe_status() -> Dict[str, Any]:
    """
    Status snapshot of the universe cache.

    category_counts is computed from the length of each list in
    data["stocks"], NOT from data["summary"]: the cache file on disk may
    have been written by an older script whose summary block has a
    different shape.
    """
    data = _load_cache()
    if not data:
        return {
            "available": False,
            "last_updated": None,
            "staleness_days": None,
            "refresh_in_progress": is_refresh_in_progress(),
            "category_counts": {},
            "total_stocks": 0,
        }

    stocks_map = data.get("stocks", {})
    category_counts = {
        cat: len(entries)
        for cat, entries in stocks_map.items()
        if isinstance(entries, list)
    }
    last_updated = data.get("last_updated")

    return {
        "available": True,
        "last_updated": last_updated,
        "staleness_days": _compute_staleness_days(last_updated),
        "refresh_in_progress": is_refresh_in_progress(),
        "category_counts": category_counts,
        "total_stocks": sum(category_counts.values()),
    }


def try_claim_refresh() -> bool:
    """
    Atomically claim the refresh-in-progress flag.

    Returns True if the caller now owns the claim (no refresh was running
    or already scheduled), False otherwise. POST /universe/refresh claims
    BEFORE scheduling its background task, closing the window in which two
    rapid POSTs would both see refresh_in_progress == False and schedule
    duplicate force rebuilds. The claim is released by the finally block in
    update_stocks_database(), which the scheduled task always runs.
    """
    global _refresh_in_progress
    with _refresh_state_lock:
        if _refresh_in_progress:
            return False
        _refresh_in_progress = True
        return True


def is_refresh_in_progress() -> bool:
    """True while update_stocks_database() is rebuilding the universe."""
    return _refresh_in_progress


def get_universe_last_updated() -> Optional[str]:
    """The cache's last_updated string, or None if no cache."""
    data = _load_cache()
    if not data:
        return None
    return data.get("last_updated")
