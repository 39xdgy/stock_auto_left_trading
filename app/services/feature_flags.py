"""
Runtime feature flags, persisted to a JSON file and editable from the
control panel (GET/PUT /api/v1/features). Reads are served from memory;
writes go through the file so flags survive restarts.
"""

import json
import logging
import threading
from typing import Dict, Optional

from app.core.config import settings

logger = logging.getLogger(__name__)

DEFAULT_FLAGS: Dict[str, bool] = {
    "market_calendar": True,
    "bulk_fetch": True,
    "repair_bars": True,
    "stale_data_check": True,
    "entry_signals": True,
    "run_history": True,
    "alerts": False,
    "scheduler": False,
    "auth": False,
}

FLAG_DESCRIPTIONS: Dict[str, str] = {
    "market_calendar": (
        "Use the real NASDAQ trading calendar (holidays, 13:00 half-day closes) "
        "for session logic. Off: assume a 16:00 close and a weekday heuristic."
    ),
    "bulk_fetch": (
        "Fetch price history in chunked batch requests — much faster, far fewer "
        "rate limits. Off: one request per symbol."
    ),
    "repair_bars": (
        "Let yfinance repair known Yahoo data glitches (e.g. 100x price spikes) "
        "before screening."
    ),
    "stale_data_check": (
        "Reject matches whose price data does not extend to the latest completed "
        "session and report them in stale_data_symbols."
    ),
    "entry_signals": (
        "Compute left-side entry signals (drawdown from high, hourly RSI, gap %) "
        "on every match."
    ),
    "run_history": (
        "Persist every screen run to the local SQLite history database "
        "(enables run diffs, schedules and alerts)."
    ),
    "alerts": (
        "Send a webhook (e.g. Discord) alert when a scheduled screen finds new "
        "entrants. Requires ALERT_WEBHOOK_URL."
    ),
    "scheduler": (
        "Run saved screen schedules and the weekly universe refresh in the "
        "background."
    ),
    "auth": (
        "Require the X-API-Key header on all /api/v1 endpoints. Requires API_KEY "
        "to be set."
    ),
}

_lock = threading.Lock()
_flags: Optional[Dict[str, bool]] = None


def _load_locked() -> Dict[str, bool]:
    """Load flags from disk, merged over defaults. Caller holds _lock."""
    global _flags
    if _flags is not None:
        return _flags

    flags = dict(DEFAULT_FLAGS)
    try:
        with open(settings.feature_flags_file, "r") as f:
            stored = json.load(f)
        if isinstance(stored, dict):
            for name, value in stored.items():
                if name in flags and isinstance(value, bool):
                    flags[name] = value
                else:
                    logger.warning("Ignoring unknown/invalid feature flag %r in %s",
                                   name, settings.feature_flags_file)
    except FileNotFoundError:
        pass
    except Exception as e:
        logger.warning("Failed to read feature flags file %s (%s); using defaults",
                       settings.feature_flags_file, e)

    _flags = flags
    return _flags


def get_flag(name: str) -> bool:
    with _lock:
        return _load_locked().get(name, False)


def get_all_flags() -> Dict[str, bool]:
    with _lock:
        return dict(_load_locked())


def set_flags(updates: Dict[str, bool]) -> Dict[str, bool]:
    """
    Apply partial updates and persist. Raises ValueError on unknown flag
    names or non-boolean values.
    """
    for name, value in updates.items():
        if name not in DEFAULT_FLAGS:
            raise ValueError(f"Unknown feature flag: {name}")
        if not isinstance(value, bool):
            raise ValueError(f"Feature flag {name} must be a boolean")

    with _lock:
        flags = dict(_load_locked())
        flags.update(updates)
        try:
            with open(settings.feature_flags_file, "w") as f:
                json.dump(flags, f, indent=2)
        except Exception as e:
            logger.error("Failed to persist feature flags to %s: %s",
                         settings.feature_flags_file, e)
            raise
        global _flags
        _flags = flags
        logger.info("Feature flags updated: %s", updates)
        return dict(flags)
