"""
Offline test fixtures for the screener.

Everything network-shaped (yfinance) is replaced with in-process fakes,
the clock is frozen via the volatility_screener._now seam, and all
persisted state (history db, feature flags file, universe cache) is
redirected to per-test tmp paths so the suite is hermetic and fast.
"""

import datetime
import types
from typing import Any, Callable, Dict, List, Optional, Union

import pandas as pd
import pytest

from app.core import security
from app.core.config import settings
from app.schemas.requests import ScreenerRequest
from app.schemas.responses import StockResult
from app.services import (
    feature_flags,
    market_calendar,
    screen_runner,
    volatility_screener,
)

TZ = "America/New_York"

# A KNOWN past weekday (Friday) that every constructed frame ends on by
# default. March 8, 2024 is a regular NASDAQ session and predates the
# 2024 DST switch, so timestamps are stable EST.
KNOWN_LAST_DAY = datetime.date(2024, 3, 8)

# 7 hourly bars per regular session: 9:30 .. 15:30.
BAR_TIMES = [datetime.time(h, 30) for h in range(9, 16)]
BARS_PER_DAY = len(BAR_TIMES)

# Default frozen "now": just after the 16:00 close of KNOWN_LAST_DAY, so
# the fallback session logic treats that day as completed.
DEFAULT_NOW = pd.Timestamp(
    datetime.datetime.combine(KNOWN_LAST_DAY, datetime.time(16, 30)), tz=TZ
)


# ---------------------------------------------------------------------------
# State isolation
# ---------------------------------------------------------------------------

@pytest.fixture(scope="session", autouse=True)
def _isolated_settings(tmp_path_factory):
    """
    Session-wide baseline: point every persisted-state path at tmp files so
    the suite can never touch the repo's real db/flags/universe cache, and
    reset the feature-flag memory cache.
    """
    mp = pytest.MonkeyPatch()
    base = tmp_path_factory.mktemp("screener-state")
    mp.setattr(settings, "history_db_file", str(base / "history.db"))
    mp.setattr(settings, "feature_flags_file", str(base / "feature_flags.json"))
    mp.setattr(settings, "stocks_cache_file", str(base / "stocks_by_market_cap.json"))
    feature_flags._flags = None
    yield
    feature_flags._flags = None
    mp.undo()


@pytest.fixture(autouse=True)
def _fresh_state(tmp_path, monkeypatch):
    """
    Per-test isolation on top of the session baseline: a fresh history db
    and flags file for every test, and a clean in-memory flag cache.
    """
    monkeypatch.setattr(settings, "history_db_file", str(tmp_path / "history.db"))
    monkeypatch.setattr(settings, "feature_flags_file", str(tmp_path / "flags.json"))
    feature_flags._flags = None
    yield
    feature_flags._flags = None


# ---------------------------------------------------------------------------
# Frame construction
# ---------------------------------------------------------------------------

def _weekdays_ending(end_date: datetime.date, count: int) -> List[datetime.date]:
    """`count` consecutive weekdays ending on (and including) end_date."""
    days: List[datetime.date] = []
    d = end_date
    while len(days) < count:
        if d.weekday() < 5:
            days.append(d)
        d -= datetime.timedelta(days=1)
    return list(reversed(days))


def _per_day(value: Union[float, List[float]], days: int) -> List[float]:
    if isinstance(value, (list, tuple)):
        assert len(value) == days, f"expected {days} per-day values, got {len(value)}"
        return list(value)
    return [value] * days


def make_hourly_df(
    days: int,
    range_pcts: Union[float, List[float]] = 3.0,
    volumes: Union[int, List[int]] = 2_000_000,
    end_date: datetime.date = KNOWN_LAST_DAY,
    closes: Union[float, List[float]] = 100.0,
    with_open: bool = True,
) -> pd.DataFrame:
    """
    Build a tz-aware America/New_York hourly OHLCV frame: 7 bars per day
    (9:30..15:30) over `days` consecutive weekdays ending on `end_date`.

    - range_pcts: per-day (or scalar) hourly range percent; every bar of a
      day gets Low=close and High=Low*(1+range_pct/100), so the bar's
      (high-low)/low*100 equals range_pct.
    - volumes: per-day (or scalar) DAILY total volume, split across the 7
      bars in integers so each day's sum is exact.
    - closes: scalar, per-day list, or per-bar list (len == days*7).
    """
    day_list = _weekdays_ending(end_date, days)
    range_list = _per_day(range_pcts, days)
    volume_list = _per_day(volumes, days)

    if isinstance(closes, (list, tuple)) and len(closes) == days * BARS_PER_DAY:
        bar_closes = [float(c) for c in closes]
    else:
        per_day_closes = _per_day(closes, days)
        bar_closes = [float(c) for c in per_day_closes for _ in BAR_TIMES]

    index: List[pd.Timestamp] = []
    rows: List[Dict[str, float]] = []
    i = 0
    for day_i, day in enumerate(day_list):
        day_volume = int(volume_list[day_i])
        per_bar = day_volume // BARS_PER_DAY
        for bar_i, bar_time in enumerate(BAR_TIMES):
            close = bar_closes[i]
            i += 1
            low = close
            high = low * (1 + range_list[day_i] / 100.0)
            volume = (
                day_volume - per_bar * (BARS_PER_DAY - 1)
                if bar_i == BARS_PER_DAY - 1
                else per_bar
            )
            row = {"High": high, "Low": low, "Close": close, "Volume": float(volume)}
            if with_open:
                row["Open"] = close
            rows.append(row)
            index.append(
                pd.Timestamp(datetime.datetime.combine(day, bar_time), tz=TZ)
            )

    return pd.DataFrame(rows, index=pd.DatetimeIndex(index))


def make_request(**kwargs: Any) -> ScreenerRequest:
    """ScreenerRequest with watchlist-test defaults."""
    kwargs.setdefault("symbols", ["AAA"])
    kwargs.setdefault("volatility_threshold", 2.0)
    kwargs.setdefault("min_avg_daily_volume", 0)
    kwargs.setdefault("lookback_days", 3)
    return ScreenerRequest(**kwargs)


def make_stock(symbol: str, **overrides: Any) -> StockResult:
    """A fully-populated StockResult for run_store tests."""
    data: Dict[str, Any] = dict(
        symbol=symbol,
        name=symbol,
        sector="Technology",
        market_cap=1e9,
        avg_daily_volume=1_000_000.0,
        last_close=100.0,
        atr_pct=2.5,
        bollinger_width_pct=5.0,
        avg_dollar_volume=1e8,
        daily_volatility=[],
    )
    data.update(overrides)
    return StockResult(**data)


# ---------------------------------------------------------------------------
# yfinance fake
# ---------------------------------------------------------------------------

class FakeTicker:
    """
    Stand-in for yf.Ticker: serves pre-registered frames/info dicts from
    class-level registries (reset by the fake_yf fixture). An unregistered
    symbol raises from history(), mirroring raise_errors=True behaviour.
    """

    frames: Dict[str, pd.DataFrame] = {}
    infos: Dict[str, Dict[str, Any]] = {}
    history_calls: List = []

    def __init__(self, symbol: str):
        self.symbol = symbol

    @property
    def info(self) -> Dict[str, Any]:
        return type(self).infos.get(self.symbol, {})

    def history(self, **kwargs: Any) -> pd.DataFrame:
        type(self).history_calls.append((self.symbol, dict(kwargs)))
        frame = type(self).frames.get(self.symbol)
        if frame is None:
            raise ValueError(f"FakeTicker: no frame registered for {self.symbol}")
        return frame.copy()


def _download_not_faked(**kwargs: Any) -> None:
    raise AssertionError(
        "yf.download called but no fake was installed (set fake_yf.download)"
    )


@pytest.fixture
def fake_yf(monkeypatch):
    """
    Replace the yf module inside app.services.volatility_screener with a
    namespace exposing FakeTicker and a settable download(). Tests register
    data via fake_yf.frames / fake_yf.infos / fake_yf.download.
    """
    FakeTicker.frames = {}
    FakeTicker.infos = {}
    FakeTicker.history_calls = []
    fake = types.SimpleNamespace(
        Ticker=FakeTicker,
        download=_download_not_faked,
        frames=FakeTicker.frames,
        infos=FakeTicker.infos,
        history_calls=FakeTicker.history_calls,
    )
    monkeypatch.setattr(volatility_screener, "yf", fake)
    return fake


# ---------------------------------------------------------------------------
# Clock + flags
# ---------------------------------------------------------------------------

@pytest.fixture
def freeze_now(monkeypatch) -> Callable[..., pd.Timestamp]:
    """
    Freeze volatility_screener._now at DEFAULT_NOW. Returns a setter:
    freeze_now("2024-03-08 15:59") or freeze_now(pd.Timestamp(...)).
    """
    state = {"now": DEFAULT_NOW}

    def _frozen_now(tz: Any) -> pd.Timestamp:
        return state["now"].tz_convert(tz)

    monkeypatch.setattr(volatility_screener, "_now", _frozen_now)

    def set_now(value: Union[str, pd.Timestamp]) -> pd.Timestamp:
        ts = pd.Timestamp(value)
        if ts.tzinfo is None:
            ts = ts.tz_localize(TZ)
        state["now"] = ts
        return ts

    return set_now


@pytest.fixture
def flags(monkeypatch) -> Callable[..., None]:
    """
    Force specific feature flags by monkeypatching feature_flags.get_flag
    (and every module that imported it by name). Non-overridden flags fall
    through to the real implementation. Usage: flags(bulk_fetch=False).
    """
    overrides: Dict[str, bool] = {}
    real_get_flag = feature_flags.get_flag

    def fake_get_flag(name: str) -> bool:
        if name in overrides:
            return overrides[name]
        return real_get_flag(name)

    for module in (
        feature_flags,
        volatility_screener,
        market_calendar,
        screen_runner,
        security,
    ):
        monkeypatch.setattr(module, "get_flag", fake_get_flag)

    def force(**kwargs: bool) -> None:
        overrides.update(kwargs)

    return force


@pytest.fixture
def screen_env(fake_yf, freeze_now, flags):
    """
    The standard deterministic unit-test environment: faked yfinance,
    frozen clock, and the heuristic (non-calendar, per-ticker) code paths.
    """
    flags(bulk_fetch=False, market_calendar=False)
    return types.SimpleNamespace(yf=fake_yf, set_now=freeze_now, flags=flags)


# ---------------------------------------------------------------------------
# API client
# ---------------------------------------------------------------------------

@pytest.fixture
def client():
    """
    TestClient WITHOUT the lifespan context, so the background scheduler is
    never started during tests.
    """
    from fastapi.testclient import TestClient

    from app.main import app

    return TestClient(app)
