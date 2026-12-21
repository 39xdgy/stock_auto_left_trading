"""
Core screening logic for left-side trading stock selection.

For each candidate stock, fetches hourly OHLCV data and checks:
  1. Every completed trading day in the lookback window has at least one
     hour where (high - low) / low >= volatility_threshold%.
  2. Average daily volume exceeds the minimum threshold.
  3. Optional filters: maximum trailing P/E, minimum last close price,
     maximum 14-period hourly ATR as a percent of last close, minimum
     drawdown from the fetched-window high, and maximum hourly RSI.

Per-stock metrics (ATR%, Bollinger band width%, average dollar volume) and
left-side entry signals (drawdown from high, Wilder RSI, last gap%) are
computed from the already-fetched hourly bars with no extra API calls.

Session logic (completed-session cutoff, half days, stale-data detection)
delegates to app.services.market_calendar. Fetching runs on the process-wide
shared executor, either as chunked bulk downloads or one request per symbol
depending on the bulk_fetch feature flag.
"""

import datetime
import logging
import math
import time
from typing import Any, Callable, Dict, List, Optional, Set, Tuple
from concurrent.futures import Future, as_completed
from concurrent.futures import TimeoutError as FuturesTimeoutError

import pandas as pd
import yfinance as yf

from app.core.config import settings
from app.core.executor import get_shared_executor
from app.services import market_calendar
from app.services.feature_flags import get_flag
from app.services.stock_fetcher import (
    get_symbols_by_categories,
    get_stock_info_for_symbols,
    get_universe_last_updated,
)
from app.schemas.requests import ScreenerRequest, SortOrder
from app.schemas.responses import StockResult, DailyVolatilityDetail, ScreenerResponse

logger = logging.getLogger(__name__)

ProgressCallback = Callable[[int, int], None]


def _now(tz: Any) -> pd.Timestamp:
    """
    The single place that asks for the current time, so tests can freeze
    the clock by monkeypatching this seam.
    """
    return pd.Timestamp.now(tz=tz)


def _report_progress(
    progress_callback: Optional[ProgressCallback], completed: int, total: int
) -> None:
    """Invoke the caller's progress callback; a broken callback never kills a screen."""
    if progress_callback is None:
        return
    try:
        progress_callback(completed, total)
    except Exception:
        logger.debug("progress_callback raised; ignoring", exc_info=True)


def _download_chunk(symbols: List[str], period: str, repair: bool) -> pd.DataFrame:
    """Bulk-download hourly history for one chunk of symbols."""
    return yf.download(
        tickers=symbols,
        period=period,
        interval="1h",
        group_by="ticker",
        auto_adjust=True,
        prepost=False,
        repair=repair,
        threads=False,
        progress=False,
    )


def _split_chunk_frame(
    chunk_df: Optional[pd.DataFrame], symbols: List[str]
) -> Dict[str, pd.DataFrame]:
    """
    Split a yf.download chunk frame into per-symbol frames. Multi-symbol
    chunks come back with a (ticker, field) column MultiIndex; single-symbol
    chunks may come back with flat columns — both are handled. Symbols
    missing from the result (or all-NaN) are simply absent from the returned
    dict, and the caller records them as fetch errors.
    """
    frames: Dict[str, pd.DataFrame] = {}
    if chunk_df is None or chunk_df.empty:
        return frames

    if isinstance(chunk_df.columns, pd.MultiIndex):
        present = set(chunk_df.columns.get_level_values(0))
        for symbol in symbols:
            if symbol not in present:
                continue
            sub = chunk_df[symbol].dropna(how="all")
            if not sub.empty:
                frames[symbol] = sub
    elif len(symbols) == 1:
        sub = chunk_df.dropna(how="all")
        if not sub.empty:
            frames[symbols[0]] = sub
    else:
        logger.warning(
            "Bulk fetch returned flat columns for a %d-symbol chunk; cannot attribute data",
            len(symbols),
        )
    return frames


def _evaluate_frame(
    stock_info: Dict[str, Any],
    df: pd.DataFrame,
    request: ScreenerRequest,
    latest_session: datetime.date,
    today: datetime.date,
    calendar_mode: bool,
    compute_signals: bool,
    pe_ratio: Optional[float] = None,
) -> Tuple[Optional[StockResult], bool]:
    """
    Evaluate one symbol's hourly frame against every filter (shared by the
    bulk and per-ticker paths).

    Returns (result, stale): result is a StockResult when the stock passes
    all filters, else None; stale is True when the stale_data_check feature
    rejected the symbol because its data stops short of the latest completed
    session. Stale symbols are neither matches nor errors — they are
    reported in stale_data_symbols on the response.
    """
    symbol = stock_info["symbol"]

    if df is None or df.empty:
        return None, False

    required_cols = {"High", "Low", "Close", "Volume"}
    if not required_cols.issubset(df.columns):
        return None, False

    # --- Bad-bar sanitization ---
    # A single NaN or zero-Low bar would produce NaN/inf range_pct, which
    # fails JSON serialization (Starlette uses allow_nan=False). "Open" is
    # deliberately NOT in the dropna subset: it is only needed for the gap
    # signal, and a missing Open must not discard an otherwise good bar.
    df = df.dropna(subset=["High", "Low", "Close", "Volume"])
    df = df[df["Low"] > 0]
    df = df[df["High"] >= df["Low"]]
    if df.empty:
        return None, False

    df = df.copy()
    df["date"] = df.index.date

    # Keep only COMPLETED sessions. The calendar knows the actual close time
    # (half days close 13:00), so an in-progress session never passes or
    # fails the screen on partial data.
    df = df[df["date"] <= latest_session]
    if df.empty:
        return None, False

    unique_dates = sorted(df["date"].unique())
    last_date = unique_dates[-1]

    # --- Stale-data check ---
    # Data that stops short of the latest completed session (delisted,
    # halted, Yahoo gap) must not silently look like a clean non-match.
    if get_flag("stale_data_check"):
        if calendar_mode:
            if last_date < latest_session:
                return None, True
        elif (today - last_date).days > 4:
            return None, True

    if len(unique_dates) < request.lookback_days:
        return None, False
    target_dates = unique_dates[-request.lookback_days:]

    # Window high comes from the FULL sanitized frame, BEFORE the target
    # window slice, so the drawdown signal sees the entire fetched range.
    window_high = float(df["High"].max()) if compute_signals else None

    df = df[df["date"].isin(target_dates)]
    df["range_pct"] = (df["High"] - df["Low"]) / df["Low"] * 100

    # --- Volume check ---
    daily_volume = df.groupby("date")["Volume"].sum()
    avg_daily_volume = float(daily_volume.mean())
    if avg_daily_volume < request.min_avg_daily_volume:
        return None, False

    # --- Metrics (from already-fetched bars; any NaN result -> None) ---
    last_close = float(df["Close"].iloc[-1])

    prev_close = df["Close"].shift(1)
    true_range = pd.concat(
        [
            df["High"] - df["Low"],
            (df["High"] - prev_close).abs(),
            (df["Low"] - prev_close).abs(),
        ],
        axis=1,
    ).max(axis=1)
    atr = true_range.rolling(14).mean().iloc[-1]
    atr_pct = round(float(atr) / last_close * 100, 4) if pd.notna(atr) else None

    bb_mean = df["Close"].rolling(20).mean().iloc[-1]
    bb_std = df["Close"].rolling(20).std().iloc[-1]
    if pd.notna(bb_mean) and pd.notna(bb_std) and bb_mean != 0:
        bollinger_width_pct = round(float(4 * bb_std / bb_mean * 100), 4)
    else:
        bollinger_width_pct = None

    daily_dollar_volume = (df["Close"] * df["Volume"]).groupby(df["date"]).sum()
    avg_dollar_volume_raw = daily_dollar_volume.mean()
    avg_dollar_volume = (
        round(float(avg_dollar_volume_raw), 0) if pd.notna(avg_dollar_volume_raw) else None
    )

    data_as_of = df.index[-1].isoformat()

    # --- Left-side entry signals ---
    drawdown_from_high_pct: Optional[float] = None
    rsi_14: Optional[float] = None
    last_gap_pct: Optional[float] = None
    if compute_signals:
        if window_high is not None and window_high > 0:
            drawdown_from_high_pct = round(
                (window_high - last_close) / window_high * 100, 4
            )

        # Wilder RSI on the hourly closes of the target window. ewm with
        # alpha=1/14, adjust=False is exactly Wilder's smoothing.
        closes = df["Close"]
        if len(closes) >= 15:
            delta = closes.diff()
            avg_gain = delta.clip(lower=0).ewm(alpha=1 / 14, adjust=False).mean().iloc[-1]
            avg_loss = (-delta).clip(lower=0).ewm(alpha=1 / 14, adjust=False).mean().iloc[-1]
            if pd.notna(avg_gain) and pd.notna(avg_loss):
                if float(avg_loss) == 0.0:
                    rsi_14 = 100.0
                else:
                    rsi_14 = round(
                        100.0 - 100.0 / (1.0 + float(avg_gain) / float(avg_loss)), 2
                    )

        # Overnight gap into the most recent target day.
        if "Open" in df.columns and len(target_dates) >= 2:
            last_day = df[df["date"] == target_dates[-1]]
            prior_day = df[df["date"] == target_dates[-2]]
            if not last_day.empty and not prior_day.empty:
                first_open = last_day["Open"].iloc[0]
                prior_close_px = prior_day["Close"].iloc[-1]
                if (
                    pd.notna(first_open)
                    and pd.notna(prior_close_px)
                    and float(prior_close_px) != 0.0
                ):
                    last_gap_pct = round(
                        (float(first_open) - float(prior_close_px))
                        / float(prior_close_px)
                        * 100,
                        4,
                    )

    # --- Price / ATR / signal filters (None rejects when a filter is active) ---
    if request.min_price is not None and last_close < request.min_price:
        return None, False
    # An uncomputable ATR (fewer than 14 hourly bars in the window) must not
    # silently bypass an active max_atr_pct filter, so None is excluded too.
    if request.max_atr_pct is not None and (atr_pct is None or atr_pct > request.max_atr_pct):
        return None, False
    if request.min_drawdown_pct is not None and (
        drawdown_from_high_pct is None or drawdown_from_high_pct < request.min_drawdown_pct
    ):
        return None, False
    if request.max_rsi is not None and (rsi_14 is None or rsi_14 > request.max_rsi):
        return None, False

    # --- Volatility check: each day needs >= 1 qualifying hour ---
    daily_details: List[DailyVolatilityDetail] = []
    for d in target_dates:
        day_df = df[df["date"] == d]
        qualifying = int((day_df["range_pct"] >= request.volatility_threshold).sum())
        if qualifying == 0:
            return None, False
        daily_details.append(DailyVolatilityDetail(
            date=str(d),
            max_hourly_range_pct=round(float(day_df["range_pct"].max()), 4),
            qualifying_hours=qualifying,
        ))

    return StockResult(
        symbol=symbol,
        name=stock_info.get("name", symbol),
        sector=stock_info.get("sector", "N/A"),
        market_cap=stock_info.get("market_cap", 0),
        pe_ratio=pe_ratio,
        avg_daily_volume=round(avg_daily_volume, 0),
        last_close=last_close,
        atr_pct=atr_pct,
        bollinger_width_pct=bollinger_width_pct,
        avg_dollar_volume=avg_dollar_volume,
        drawdown_from_high_pct=drawdown_from_high_pct,
        rsi_14=rsi_14,
        last_gap_pct=last_gap_pct,
        data_as_of=data_as_of,
        daily_volatility=daily_details,
    ), False


def _screen_single_stock(
    stock_info: Dict[str, Any],
    request: ScreenerRequest,
    period: str,
    repair: bool,
    latest_session: datetime.date,
    today: datetime.date,
    calendar_mode: bool,
    compute_signals: bool,
) -> Tuple[Optional[StockResult], bool]:
    """
    Fetch and screen one stock (per-ticker path). Exceptions propagate to
    the caller so they can be recorded per-symbol instead of being silently
    swallowed; history is called with raise_errors=True so real fetch
    failures raise instead of looking like clean non-matches.
    """
    symbol = stock_info["symbol"]
    ticker = yf.Ticker(symbol)

    # --- P/E ratio check (done first to skip the expensive history fetch) ---
    # ticker.info is yfinance's heaviest, most rate-limited call, so it is
    # only made when a P/E filter is actually requested. Otherwise pe_ratio
    # is backfilled for the returned page only, in run_screen_detailed.
    pe_ratio: Optional[float] = None
    if request.max_pe_ratio is not None:
        info = ticker.info
        pe_ratio = _sanitize_pe(info.get("trailingPE"))
        if pe_ratio is None or pe_ratio > request.max_pe_ratio:
            return None, False

    df = ticker.history(
        period=period,
        interval="1h",
        auto_adjust=True,
        prepost=False,
        repair=repair,
        raise_errors=True,
    )
    return _evaluate_frame(
        stock_info,
        df,
        request,
        latest_session,
        today,
        calendar_mode,
        compute_signals,
        pe_ratio=pe_ratio,
    )


def _run_bulk(
    candidates: List[Dict[str, Any]],
    request: ScreenerRequest,
    period: str,
    repair: bool,
    latest_session: datetime.date,
    today: datetime.date,
    calendar_mode: bool,
    compute_signals: bool,
    progress_callback: Optional[ProgressCallback],
) -> Tuple[List[StockResult], List[str], List[str]]:
    """
    Bulk-fetch path: chunked yf.download calls on the shared executor, then
    one evaluation task per returned frame, all bounded by a single
    request-wide deadline. Pending futures are cancelled individually on
    timeout; the shared pool itself is never shut down here.

    Returns (matched, failed_symbols, stale_symbols).
    """
    executor = get_shared_executor()
    deadline = time.monotonic() + settings.screen_timeout_seconds

    info_by_symbol = {stock["symbol"]: stock for stock in candidates}
    symbols = list(info_by_symbol)
    total = len(symbols)

    matched: List[StockResult] = []
    failed_symbols: List[str] = []
    stale_symbols: List[str] = []
    completed = 0

    def resolve_failed(symbol: str) -> None:
        nonlocal completed
        failed_symbols.append(symbol)
        completed += 1
        _report_progress(progress_callback, completed, total)

    chunk_size = max(1, settings.bulk_fetch_chunk_size)
    chunks = [symbols[i:i + chunk_size] for i in range(0, len(symbols), chunk_size)]
    download_futures: Dict[Future, List[str]] = {
        executor.submit(_download_chunk, chunk, period, repair): chunk
        for chunk in chunks
    }
    eval_futures: Dict[Future, str] = {}

    def resolve_download(future: Future, chunk: List[str]) -> None:
        try:
            chunk_df = future.result()
        except Exception as e:
            logger.warning(
                "Bulk fetch failed for %d-symbol chunk (%s ...): %s",
                len(chunk), chunk[0], e,
            )
            for symbol in chunk:
                resolve_failed(symbol)
            return
        frames = _split_chunk_frame(chunk_df, chunk)
        for symbol in chunk:
            frame = frames.get(symbol)
            if frame is None:
                # A missing/empty frame inside a bulk result is a fetch error.
                resolve_failed(symbol)
                continue
            eval_futures[
                executor.submit(
                    _evaluate_frame,
                    info_by_symbol[symbol],
                    frame,
                    request,
                    latest_session,
                    today,
                    calendar_mode,
                    compute_signals,
                )
            ] = symbol

    def resolve_eval(future: Future, symbol: str) -> None:
        nonlocal completed
        try:
            result, stale = future.result()
        except Exception as e:
            logger.warning("Error screening %s: %s", symbol, e)
            failed_symbols.append(symbol)
        else:
            if stale:
                stale_symbols.append(symbol)
            elif result is not None:
                matched.append(result)
        completed += 1
        _report_progress(progress_callback, completed, total)

    handled: Set[Future] = set()
    try:
        for future in as_completed(download_futures, timeout=deadline - time.monotonic()):
            handled.add(future)
            resolve_download(future, download_futures[future])
    except FuturesTimeoutError:
        # A future can finish between as_completed's last yield and the
        # timeout; resolve those normally so their symbols never silently
        # vanish from the matched/failed/stale accounting.
        for future, chunk in download_futures.items():
            if future in handled:
                continue
            if future.done() and not future.cancelled():
                resolve_download(future, chunk)
            else:
                future.cancel()
                for symbol in chunk:
                    resolve_failed(symbol)
        logger.warning(
            "Bulk fetch did not finish within %ss; unfetched symbols marked as failed",
            settings.screen_timeout_seconds,
        )

    handled = set()
    try:
        for future in as_completed(eval_futures, timeout=deadline - time.monotonic()):
            handled.add(future)
            resolve_eval(future, eval_futures[future])
    except FuturesTimeoutError:
        for future, symbol in eval_futures.items():
            if future in handled:
                continue
            if future.done() and not future.cancelled():
                resolve_eval(future, symbol)
            else:
                future.cancel()
                resolve_failed(symbol)
        logger.warning(
            "Evaluation did not finish within %ss; pending symbols marked as failed",
            settings.screen_timeout_seconds,
        )

    return matched, failed_symbols, stale_symbols


def _run_per_ticker(
    candidates: List[Dict[str, Any]],
    request: ScreenerRequest,
    period: str,
    repair: bool,
    latest_session: datetime.date,
    today: datetime.date,
    calendar_mode: bool,
    compute_signals: bool,
    progress_callback: Optional[ProgressCallback],
) -> Tuple[List[StockResult], List[str], List[str]]:
    """
    Per-ticker path: one fetch+evaluate task per symbol on the shared
    executor. Pending futures are cancelled individually on timeout; the
    shared pool itself is never shut down here.

    Returns (matched, failed_symbols, stale_symbols).
    """
    executor = get_shared_executor()
    total = len(candidates)

    matched: List[StockResult] = []
    failed_symbols: List[str] = []
    stale_symbols: List[str] = []
    completed = 0

    futures = {
        executor.submit(
            _screen_single_stock,
            stock,
            request,
            period,
            repair,
            latest_session,
            today,
            calendar_mode,
            compute_signals,
        ): stock["symbol"]
        for stock in candidates
    }

    def resolve(future: Future, symbol: str) -> None:
        nonlocal completed
        try:
            result, stale = future.result()
        except Exception as e:
            logger.warning("Error screening %s: %s", symbol, e)
            failed_symbols.append(symbol)
        else:
            if stale:
                stale_symbols.append(symbol)
            elif result is not None:
                matched.append(result)
        completed += 1
        _report_progress(progress_callback, completed, total)

    handled: Set[Future] = set()
    try:
        for future in as_completed(futures, timeout=settings.screen_timeout_seconds):
            handled.add(future)
            resolve(future, futures[future])
    except FuturesTimeoutError:
        # A future can finish between as_completed's last yield and the
        # timeout; resolve those normally so their symbols never silently
        # vanish from the matched/failed/stale accounting.
        for future, symbol in futures.items():
            if future in handled:
                continue
            if future.done() and not future.cancelled():
                resolve(future, symbol)
            else:
                future.cancel()
                failed_symbols.append(symbol)
                completed += 1
                _report_progress(progress_callback, completed, total)
                logger.warning(
                    "Screening %s did not finish within %ss; marked as failed",
                    symbol,
                    settings.screen_timeout_seconds,
                )

    return matched, failed_symbols, stale_symbols


def _sanitize_pe(pe: Any) -> Optional[float]:
    """
    Coerce a raw trailingPE value to a rounded, finite float, else None.

    yfinance's JSON parsing accepts the Infinity/NaN literals, and Starlette
    serializes responses with allow_nan=False, so a single non-finite P/E
    would fail serialization of the entire ScreenerResponse.
    """
    if isinstance(pe, (int, float)) and math.isfinite(pe):
        return round(float(pe), 2)
    return None


def _fetch_pe_ratio(symbol: str) -> Optional[float]:
    """Fetch the trailing P/E for one symbol via ticker.info."""
    return _sanitize_pe(yf.Ticker(symbol).info.get("trailingPE"))


def _filter_matches_by_pe(
    matched: List[StockResult], max_pe_ratio: float
) -> List[StockResult]:
    """
    Bulk-path P/E membership filter: fetch trailing P/E for MATCHES ONLY
    (far fewer ticker.info calls than prefiltering every candidate) and keep
    the same final membership the per-ticker prefilter would produce. A
    None/unfetchable P/E rejects, consistent with the per-ticker path.
    """
    executor = get_shared_executor()
    kept: List[StockResult] = []
    futures = {executor.submit(_fetch_pe_ratio, result.symbol): result for result in matched}
    try:
        for future in as_completed(futures, timeout=settings.screen_timeout_seconds):
            result = futures[future]
            try:
                pe_ratio = future.result()
            except Exception as e:
                logger.debug("Could not fetch P/E for %s: %s", result.symbol, e)
                pe_ratio = None
            if pe_ratio is not None and pe_ratio <= max_pe_ratio:
                result.pe_ratio = pe_ratio
                kept.append(result)
    except FuturesTimeoutError:
        pending = []
        for future, result in futures.items():
            if not future.done():
                future.cancel()
                pending.append(result.symbol)
        logger.warning(
            "P/E filter did not finish within %ss; rejected without a P/E: %s",
            settings.screen_timeout_seconds,
            pending,
        )
    return kept


def _backfill_pe_ratios(matched: List[StockResult]) -> None:
    """
    Backfill pe_ratio for the returned page only (typically <20 stocks),
    avoiding a ticker.info call for every scanned candidate. Failures are
    logged at DEBUG and leave pe_ratio as None; they never fail the screen.

    Like the screening pass, this pass runs on the shared executor and is
    time-bounded by settings.screen_timeout_seconds: a single hanging
    ticker.info call must not pin the request, so on timeout the pending
    futures are cancelled individually and abandoned with pe_ratio left
    None. The shared pool itself is never shut down here.
    """
    executor = get_shared_executor()
    futures = {executor.submit(_fetch_pe_ratio, result.symbol): result for result in matched}
    try:
        for future in as_completed(futures, timeout=settings.screen_timeout_seconds):
            result = futures[future]
            try:
                result.pe_ratio = future.result()
            except Exception as e:
                logger.debug("Could not backfill P/E for %s: %s", result.symbol, e)
    except FuturesTimeoutError:
        pending = []
        for future, result in futures.items():
            if not future.done():
                future.cancel()
                pending.append(result.symbol)
        logger.warning(
            "P/E backfill did not finish within %ss; pe_ratio left None for %s",
            settings.screen_timeout_seconds,
            pending,
        )


def _sort_key(field: str, descending: bool) -> Callable[[StockResult], Tuple[bool, float]]:
    """
    Sort key with None-last semantics in BOTH directions: rows missing the
    sort field always sink to the bottom; non-None values sort asc/desc.
    """
    def key(result: StockResult) -> Tuple[bool, float]:
        value = getattr(result, field)
        if value is None:
            return (True, 0.0)
        return (False, -float(value) if descending else float(value))

    return key


def run_screen_detailed(
    request: ScreenerRequest,
    progress_callback: Optional[ProgressCallback] = None,
) -> Tuple[ScreenerResponse, List[StockResult]]:
    """
    Screen all candidate stocks. Returns (response, all_matches): the
    response's `stocks` is the sorted, offset/limit-paged subset, while
    all_matches is EVERY match, sorted but unpaged (screen_runner persists
    it to run history for diffing). run_id is left None here.

    Candidates come from request.symbols (watchlist mode, works without a
    universe cache) when provided, otherwise from the cached universe for
    request.market_cap_categories (StockUniverseUnavailableError propagates).

    progress_callback, when given, is called as
    progress_callback(completed, total) after each symbol is resolved.
    """
    start = time.monotonic()

    if request.symbols:
        candidates = get_stock_info_for_symbols(request.symbols)
    else:
        candidates = get_symbols_by_categories(request.market_cap_categories)

    total_scanned = len(candidates)

    repair = get_flag("repair_bars")
    compute_signals = (
        get_flag("entry_signals")
        or request.min_drawdown_pct is not None
        or request.max_rsi is not None
    )

    # Calendar-aware fetch span and completed-session cutoff, computed once
    # per run so every symbol is judged against the same session.
    period = f"{market_calendar.calendar_days_needed(request.lookback_days)}d"
    now = _now(settings.exchange_timezone)
    latest_session = market_calendar.latest_completed_session(now)
    today = now.date()
    calendar_mode = market_calendar.is_available() and get_flag("market_calendar")

    if get_flag("bulk_fetch"):
        matched, failed_symbols, stale_symbols = _run_bulk(
            candidates, request, period, repair, latest_session, today,
            calendar_mode, compute_signals, progress_callback,
        )
        # The bulk path defers the P/E filter until after evaluation so it
        # only pays for ticker.info on matches, not every candidate.
        if request.max_pe_ratio is not None and matched:
            matched = _filter_matches_by_pe(matched, request.max_pe_ratio)
    else:
        matched, failed_symbols, stale_symbols = _run_per_ticker(
            candidates, request, period, repair, latest_session, today,
            calendar_mode, compute_signals, progress_callback,
        )

    total_matched = len(matched)

    matched.sort(key=_sort_key(request.sort_by.value, request.sort_order == SortOrder.desc))
    all_matches = matched

    if request.limit is not None:
        page = all_matches[request.offset:request.offset + request.limit]
    else:
        page = all_matches[request.offset:]

    # Display-only pass: fetch P/E for the returned page only, when no P/E
    # filter was applied during screening.
    if request.max_pe_ratio is None and page:
        _backfill_pe_ratios(page)

    if not request.include_daily_detail:
        # Copies, so all_matches (run history) keep their daily detail.
        page = [result.model_copy(update={"daily_volatility": []}) for result in page]

    duration = time.monotonic() - start
    logger.info(
        "Screen complete: scanned=%d matched=%d errors=%d stale=%d duration=%.1fs",
        total_scanned,
        total_matched,
        len(failed_symbols),
        len(stale_symbols),
        duration,
    )

    response = ScreenerResponse(
        total_scanned=total_scanned,
        total_matched=total_matched,
        returned_count=len(page),
        total_errors=len(failed_symbols),
        failed_symbols=failed_symbols,
        stale_data_symbols=stale_symbols,
        universe_last_updated=get_universe_last_updated(),
        parameters=request,
        stocks=page,
    )
    return response, all_matches


def run_screen(
    request: ScreenerRequest,
    progress_callback: Optional[ProgressCallback] = None,
) -> ScreenerResponse:
    """Thin wrapper over run_screen_detailed for callers that only need the response."""
    response, _ = run_screen_detailed(request, progress_callback)
    return response
