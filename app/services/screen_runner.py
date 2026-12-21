"""
The single entry point for executing a screen, used by every endpoint, the
job manager and the scheduler.

Wraps volatility_screener.run_screen_detailed with the cross-cutting
concerns: persisting the run to history (run_history flag), diffing it
against the previous run with the same parameters, and firing a webhook
alert when a scheduled screen finds new entrants. Persistence, diff and
alert failures are logged and NEVER break the screen response itself.
"""

import datetime
import logging
import time
from typing import Any, Callable, Dict, Optional

from app.schemas.requests import ScreenerRequest
from app.schemas.responses import ScreenerResponse
from app.services import alerts, run_store
from app.services.feature_flags import get_flag
from app.services.volatility_screener import run_screen_detailed

logger = logging.getLogger(__name__)


def _utc_now_iso() -> str:
    return datetime.datetime.now(datetime.timezone.utc).isoformat()


def _schedule_context(schedule: Dict[str, Any], request: ScreenerRequest) -> str:
    """Alert header: which schedule fired and the screen it ran."""
    if request.symbols:
        universe = f"{len(request.symbols)} symbols"
    else:
        universe = ", ".join(c.value for c in request.market_cap_categories)
    return (
        f"New entrants for schedule '{schedule.get('name', '?')}' "
        f"(vol>={request.volatility_threshold}%, lookback={request.lookback_days}d, "
        f"min_vol={request.min_avg_daily_volume:,}, universe: {universe})"
    )


def execute_screen(
    request: ScreenerRequest,
    source: str = "api",
    schedule: Optional[Dict[str, Any]] = None,
    progress_callback: Optional[Callable[[int, int], None]] = None,
) -> ScreenerResponse:
    """
    Run a screen and apply history/diff/alert side effects.

    StockUniverseUnavailableError and other screen failures propagate to
    the caller; only the post-screen side effects are swallowed.
    """
    t0 = time.monotonic()
    started_at = _utc_now_iso()

    response, all_matches = run_screen_detailed(request, progress_callback=progress_callback)

    diff: Optional[Dict[str, Any]] = None
    if get_flag("run_history"):
        try:
            run_id = run_store.save_run(
                request=request,
                all_matches=all_matches,
                response=response,
                source=source,
                schedule_id=schedule["id"] if schedule else None,
                started_at=started_at,
                duration_s=round(time.monotonic() - t0, 3),
            )
            response.run_id = run_id
            diff = run_store.diff_run(run_id)
            if schedule:
                run_store.set_schedule_last_run(schedule["id"], run_id)
        except Exception:
            logger.error(
                "Failed to persist run history (screen response unaffected)", exc_info=True
            )

    if (
        source == "schedule"
        and schedule
        and schedule.get("alert")
        and diff
        and diff["compared_to_run_id"] is not None
        and diff["entered"]
    ):
        try:
            alerts.notify_new_entrants(diff["entered"], _schedule_context(schedule, request))
        except Exception:
            # notify_new_entrants never raises today; this belt-and-braces
            # catch logs at WARNING, the level alert failures surface at.
            logger.warning("Failed to send new-entrant alert", exc_info=True)

    return response
