"""
Background scheduler (APScheduler) for saved screen schedules and the
weekly stock-universe refresh.

The scheduler is started unconditionally from the app lifespan whenever
APScheduler is importable; the "scheduler" feature flag gates job
EXECUTION (checked inside every job function), so panel toggles take
effect immediately without a restart.
"""

import json
import logging
import threading
from typing import Any, Optional

import pandas as pd

from app.core.config import settings
from app.schemas.requests import ScreenerRequest
from app.services import market_calendar, run_store, screen_runner, stock_fetcher
from app.services.feature_flags import get_flag

logger = logging.getLogger(__name__)

try:
    from apscheduler.schedulers.background import BackgroundScheduler
    from apscheduler.triggers.cron import CronTrigger
    _APSCHEDULER_AVAILABLE = True
except ImportError:  # pragma: no cover - depends on environment
    BackgroundScheduler = None
    CronTrigger = None
    _APSCHEDULER_AVAILABLE = False

# Default cron for new schedules created without one: 16:35 ET on weekdays,
# shortly after the regular-session close.
DEFAULT_CRON = "35 16 * * mon-fri"

SCHEDULE_JOB_PREFIX = "screen-schedule-"
UNIVERSE_REFRESH_JOB_ID = "universe-refresh"

_lock = threading.Lock()
_scheduler: Optional[Any] = None


def is_available() -> bool:
    """True when APScheduler is importable in this environment."""
    return _APSCHEDULER_AVAILABLE


def _run_scheduled_screen(schedule_id: int) -> None:
    """Job function for one saved screen schedule."""
    if not get_flag("scheduler"):
        logger.debug("Scheduler flag is off; skipping schedule %s", schedule_id)
        return

    today = pd.Timestamp.now(tz=settings.exchange_timezone).date()
    if not market_calendar.is_trading_day(today):
        logger.info("%s is not a trading day; skipping schedule %s",
                    today, schedule_id)
        return

    row = run_store.get_schedule(schedule_id)
    if row is None:
        logger.warning("Schedule %s no longer exists; skipping", schedule_id)
        return
    if not row.get("enabled", False):
        logger.debug("Schedule %s is disabled; skipping", schedule_id)
        return

    try:
        request = ScreenerRequest.model_validate(json.loads(row["request_json"]))
    except Exception as e:
        logger.error("Schedule %s (%r) has an invalid stored request: %s",
                     schedule_id, row.get("name"), e)
        return

    logger.info("Running schedule %s (%r)", schedule_id, row.get("name"))
    try:
        screen_runner.execute_screen(request, source="schedule", schedule=row)
    except Exception as e:
        logger.error("Scheduled screen %s (%r) failed: %s",
                     schedule_id, row.get("name"), e)


def _run_universe_refresh() -> None:
    """Job function for the weekly stock-universe refresh."""
    if not get_flag("scheduler"):
        logger.debug("Scheduler flag is off; skipping universe refresh")
        return

    try:
        if not stock_fetcher.try_claim_refresh():
            logger.info("Universe refresh already in progress; "
                        "skipping scheduled refresh")
            return
        logger.info("Starting scheduled universe refresh")
        stock_fetcher.update_stocks_database(force=True)
    except Exception as e:
        logger.error("Scheduled universe refresh failed: %s", e)


def _register_screen_jobs(sched: Any) -> int:
    """Register one cron job per enabled saved schedule. Returns the count."""
    try:
        rows = run_store.list_schedules()
    except Exception as e:
        logger.error("Failed to load schedules from the run store: %s", e)
        return 0

    count = 0
    for row in rows:
        if not row.get("enabled", False):
            continue
        cron = row.get("cron") or DEFAULT_CRON
        try:
            trigger = CronTrigger.from_crontab(
                cron, timezone=settings.exchange_timezone)
        except Exception as e:
            logger.error("Schedule %s (%r) has an invalid cron %r: %s",
                         row.get("id"), row.get("name"), cron, e)
            continue
        sched.add_job(
            _run_scheduled_screen,
            trigger=trigger,
            args=[row["id"]],
            id=f"{SCHEDULE_JOB_PREFIX}{row['id']}",
            name=f"screen schedule: {row.get('name')}",
            max_instances=1,
            coalesce=True,
            misfire_grace_time=3600,
            replace_existing=True,
        )
        count += 1
    return count


def _register_universe_refresh_job(sched: Any) -> None:
    """Register the weekly universe-refresh cron job."""
    try:
        hour_str, minute_str = settings.universe_refresh_time.split(":")
        hour, minute = int(hour_str), int(minute_str)
    except (ValueError, AttributeError):
        logger.error("Invalid universe_refresh_time %r; defaulting to 08:00",
                     settings.universe_refresh_time)
        hour, minute = 8, 0

    sched.add_job(
        _run_universe_refresh,
        trigger=CronTrigger(
            day_of_week=settings.universe_refresh_day_of_week,
            hour=hour,
            minute=minute,
            timezone=settings.exchange_timezone,
        ),
        id=UNIVERSE_REFRESH_JOB_ID,
        name="weekly universe refresh",
        max_instances=1,
        coalesce=True,
        misfire_grace_time=3600,
        replace_existing=True,
    )


def start() -> None:
    """
    Create and start the background scheduler, registering the weekly
    universe refresh plus one cron job per enabled saved schedule.
    No-op (with a warning) when APScheduler is missing; idempotent.
    """
    global _scheduler
    if not _APSCHEDULER_AVAILABLE:
        logger.warning(
            "APScheduler is not installed; background schedules are disabled")
        return

    with _lock:
        if _scheduler is not None:
            return
        sched = BackgroundScheduler(timezone=settings.exchange_timezone)
        _scheduler = sched

    _register_universe_refresh_job(sched)
    count = _register_screen_jobs(sched)
    sched.start()
    logger.info("Background scheduler started (%d screen schedule(s) registered, "
                "universe refresh %s at %s %s)",
                count, settings.universe_refresh_day_of_week,
                settings.universe_refresh_time, settings.exchange_timezone)


def reload_schedules() -> None:
    """
    Drop and re-register the saved-schedule cron jobs from the run store.
    Called after schedule CRUD. No-op when the scheduler is not running.
    """
    with _lock:
        sched = _scheduler
    if sched is None:
        return

    for job in sched.get_jobs():
        if job.id.startswith(SCHEDULE_JOB_PREFIX):
            sched.remove_job(job.id)
    count = _register_screen_jobs(sched)
    logger.info("Reloaded schedules: %d screen job(s) registered", count)


def next_run_time(schedule_id: int) -> Optional[str]:
    """ISO timestamp of the next fire time for a schedule's job, if any."""
    with _lock:
        sched = _scheduler
    if sched is None or not sched.running:
        return None

    job = sched.get_job(f"{SCHEDULE_JOB_PREFIX}{schedule_id}")
    if job is None or job.next_run_time is None:
        return None
    return job.next_run_time.isoformat()


def shutdown() -> None:
    """Stop the scheduler without waiting for running jobs."""
    global _scheduler
    with _lock:
        sched = _scheduler
        _scheduler = None
    if sched is not None and sched.running:
        sched.shutdown(wait=False)
        logger.info("Background scheduler stopped")
