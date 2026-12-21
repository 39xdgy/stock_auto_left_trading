"""
NASDAQ trading-calendar helpers (holidays, half-day closes, session math).

Backed by pandas_market_calendars when it is installed AND the
"market_calendar" feature flag is on. In every other case all public
functions degrade silently to a cheap weekday/16:00-close heuristic —
they never raise because the calendar is unavailable.

The exchange schedule is fetched once over a generous date range,
cached under a lock, and extended on demand.
"""

import datetime
import logging
import math
import threading
from typing import Optional

import pandas as pd

from app.core.config import settings
from app.services.feature_flags import get_flag

logger = logging.getLogger(__name__)

try:
    import pandas_market_calendars as mcal
    _MCAL_AVAILABLE = True
except ImportError:  # pragma: no cover - exercised via the fallback paths
    mcal = None
    _MCAL_AVAILABLE = False

# Regular-session close used by the heuristic fallback.
_FALLBACK_CLOSE = datetime.time(16, 0)

# Padding applied when (re)building the cached schedule so that repeated
# nearby queries never trigger another calendar build.
_PAST_PAD = datetime.timedelta(days=400)
_FUTURE_PAD = datetime.timedelta(days=60)

_lock = threading.Lock()
_calendar = None
_schedule: Optional[pd.DataFrame] = None
_schedule_start: Optional[datetime.date] = None
_schedule_end: Optional[datetime.date] = None


def is_available() -> bool:
    """Whether pandas_market_calendars could be imported."""
    return _MCAL_AVAILABLE


def _calendar_active() -> bool:
    """Calendar logic is used only when the lib exists and the flag is on."""
    return _MCAL_AVAILABLE and get_flag("market_calendar")


def _get_schedule(start: datetime.date, end: datetime.date) -> pd.DataFrame:
    """
    Return the cached NASDAQ schedule covering [start, end], building or
    extending the cache (with generous padding) when needed. The schedule
    is indexed by session date and includes the actual `market_close`
    timestamp per session, so half days are handled for free.
    """
    global _calendar, _schedule, _schedule_start, _schedule_end

    with _lock:
        if (
            _schedule is not None
            and _schedule_start is not None
            and _schedule_end is not None
            and _schedule_start <= start
            and end <= _schedule_end
        ):
            return _schedule

        new_start = start - _PAST_PAD
        new_end = end + _FUTURE_PAD
        if _schedule_start is not None:
            new_start = min(new_start, _schedule_start)
        if _schedule_end is not None:
            new_end = max(new_end, _schedule_end)

        if _calendar is None:
            _calendar = mcal.get_calendar("NASDAQ")

        _schedule = _calendar.schedule(
            start_date=new_start.isoformat(), end_date=new_end.isoformat()
        )
        _schedule_start = new_start
        _schedule_end = new_end
        logger.debug(
            "Built NASDAQ schedule cache: %s -> %s (%d sessions)",
            new_start, new_end, len(_schedule),
        )
        return _schedule


def _normalize_now(now: Optional[pd.Timestamp]) -> pd.Timestamp:
    """Coerce `now` to a tz-aware Timestamp in the exchange timezone."""
    if now is None:
        return pd.Timestamp.now(tz=settings.exchange_timezone)
    ts = pd.Timestamp(now)
    if ts.tzinfo is None:
        return ts.tz_localize(settings.exchange_timezone)
    return ts.tz_convert(settings.exchange_timezone)


def _previous_weekday(d: datetime.date) -> datetime.date:
    d -= datetime.timedelta(days=1)
    while d.weekday() >= 5:
        d -= datetime.timedelta(days=1)
    return d


def latest_completed_session(
    now: Optional[pd.Timestamp] = None,
) -> datetime.date:
    """
    The most recent NASDAQ session whose actual close time is <= `now`
    (half-day aware in calendar mode). Fallback: today if `now` is a
    weekday at or past 16:00 exchange time, else the previous weekday.
    """
    ts = _normalize_now(now)

    if _calendar_active():
        try:
            # 30 calendar days always contain at least one session; widen
            # once just in case before giving up to the heuristic.
            for window in (30, 90):
                sched = _get_schedule(
                    ts.date() - datetime.timedelta(days=window),
                    ts.date() + datetime.timedelta(days=5),
                )
                completed = sched[sched["market_close"] <= ts]
                if not completed.empty:
                    return completed.index[-1].date()
        except Exception as e:
            logger.warning(
                "Market calendar lookup failed (%s); using weekday fallback", e
            )

    if ts.weekday() < 5 and ts.time() >= _FALLBACK_CLOSE:
        return ts.date()
    return _previous_weekday(ts.date())


def calendar_days_needed(lookback_days: int) -> int:
    """
    Calendar days that a history fetch must span so it covers
    `lookback_days` trading sessions plus slack. The calendar-derived path
    adds an exact 5-session buffer; the fallback assumes 5 trading days
    per 7 calendar days and adds 5 calendar days (~3-4 sessions) of slack:
    ceil(lookback_days * 7 / 5) + 5.
    """
    sessions_needed = lookback_days + 5

    if _calendar_active():
        try:
            today = pd.Timestamp.now(tz=settings.exchange_timezone).date()
            # 3 calendar days per session is generous even across the
            # year-end holiday cluster.
            sched = _get_schedule(
                today - datetime.timedelta(days=sessions_needed * 3 + 10),
                today,
            )
            sessions = sched.index[sched.index <= pd.Timestamp(today)]
            if len(sessions) >= sessions_needed:
                first = sessions[-sessions_needed].date()
                return max((today - first).days + 1, 1)
        except Exception as e:
            logger.warning(
                "Market calendar lookup failed (%s); using weekday fallback", e
            )

    return math.ceil(lookback_days * 7 / 5) + 5


def is_trading_day(d: datetime.date) -> bool:
    """
    Whether `d` is a NASDAQ trading session (holidays excluded in
    calendar mode). Fallback: any weekday.
    """
    if _calendar_active():
        try:
            sched = _get_schedule(d, d)
            return pd.Timestamp(d) in sched.index
        except Exception as e:
            logger.warning(
                "Market calendar lookup failed (%s); using weekday fallback", e
            )

    return d.weekday() < 5
