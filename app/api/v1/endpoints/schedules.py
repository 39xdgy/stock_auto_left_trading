import json
import logging
import threading
from typing import Any, Dict, List

from fastapi import APIRouter, HTTPException

from app.core.config import settings
from app.schemas.requests import ScreenerRequest
from app.schemas.responses import Schedule, ScheduleCreate, ScheduleUpdate
from app.services import run_store, scheduler
from app.services.screen_runner import execute_screen

logger = logging.getLogger(__name__)

try:
    from apscheduler.triggers.cron import CronTrigger
except ImportError:  # pragma: no cover - depends on environment
    CronTrigger = None

router = APIRouter()


def _validate_cron(cron: str) -> None:
    """Reject malformed cron expressions with a 422 before they are stored."""
    if CronTrigger is None:
        return  # APScheduler missing: nothing will run the cron, accept as-is
    try:
        CronTrigger.from_crontab(cron, timezone=settings.exchange_timezone)
    except Exception as e:
        raise HTTPException(
            status_code=422,
            detail=f"Invalid cron expression {cron!r}: {e}",
        )


def _to_schedule(row: Dict[str, Any]) -> Schedule:
    """Schedule response model from a run_store row dict."""
    return Schedule(
        id=row["id"],
        name=row["name"],
        request=ScreenerRequest.model_validate(json.loads(row["request_json"])),
        cron=row["cron"],
        enabled=row["enabled"],
        alert=row["alert"],
        created_at=row["created_at"],
        last_run_id=row["last_run_id"],
        next_run_time=scheduler.next_run_time(row["id"]),
    )


def _run_schedule_now(row: Dict[str, Any], request: ScreenerRequest) -> None:
    """Daemon-thread body for POST /{id}/run-now: run and log, never raise."""
    try:
        execute_screen(request, source="schedule", schedule=row)
    except Exception as e:
        logger.error("Run-now for schedule %s (%r) failed: %s",
                     row.get("id"), row.get("name"), e)


@router.post("", response_model=Schedule)
def create_schedule(payload: ScheduleCreate):
    """
    Save a screen schedule. With no cron given, the default
    ("35 16 * * mon-fri", shortly after the close) is used. The running
    scheduler picks the new schedule up immediately — no restart needed —
    though jobs only execute while the scheduler feature flag is on.
    """
    cron = payload.cron or scheduler.DEFAULT_CRON
    _validate_cron(cron)

    row = run_store.create_schedule(
        name=payload.name,
        request_json=json.dumps(payload.request.model_dump(mode="json"), sort_keys=True),
        cron=cron,
        enabled=payload.enabled,
        alert=payload.alert,
    )
    scheduler.reload_schedules()
    return _to_schedule(row)


@router.get("", response_model=List[Schedule])
def list_schedules():
    """All saved schedules; next_run_time is filled while the scheduler is running."""
    return [_to_schedule(row) for row in run_store.list_schedules()]


@router.get("/{schedule_id}", response_model=Schedule)
def get_schedule(schedule_id: int):
    """One saved schedule by id."""
    row = run_store.get_schedule(schedule_id)
    if row is None:
        raise HTTPException(status_code=404, detail=f"Schedule {schedule_id} not found")
    return _to_schedule(row)


@router.patch("/{schedule_id}", response_model=Schedule)
def update_schedule(schedule_id: int, payload: ScheduleUpdate):
    """
    Partially update a schedule (name, request, cron, enabled, alert).
    The scheduler reloads its cron jobs afterwards, so enable/disable
    toggles and cron changes take effect immediately.
    """
    fields: Dict[str, Any] = {}
    data = payload.model_dump(exclude_unset=True)
    if data.get("name") is not None:
        fields["name"] = data["name"]
    if payload.request is not None:
        fields["request_json"] = json.dumps(
            payload.request.model_dump(mode="json"), sort_keys=True)
    if data.get("cron") is not None:
        _validate_cron(data["cron"])
        fields["cron"] = data["cron"]
    if data.get("enabled") is not None:
        fields["enabled"] = data["enabled"]
    if data.get("alert") is not None:
        fields["alert"] = data["alert"]

    row = run_store.update_schedule(schedule_id, **fields)
    if row is None:
        raise HTTPException(status_code=404, detail=f"Schedule {schedule_id} not found")
    scheduler.reload_schedules()
    return _to_schedule(row)


@router.delete("/{schedule_id}", status_code=204)
def delete_schedule(schedule_id: int):
    """Delete a schedule and drop its cron job from the running scheduler."""
    if not run_store.delete_schedule(schedule_id):
        raise HTTPException(status_code=404, detail=f"Schedule {schedule_id} not found")
    scheduler.reload_schedules()


@router.post("/{schedule_id}/run-now")
def run_schedule_now(schedule_id: int):
    """
    Trigger a schedule's screen immediately on a background thread,
    regardless of its cron or the scheduler feature flag. The run is
    recorded as source="schedule", so history, diffs and alerts behave
    exactly as if the cron had fired.
    """
    row = run_store.get_schedule(schedule_id)
    if row is None:
        raise HTTPException(status_code=404, detail=f"Schedule {schedule_id} not found")

    try:
        request = ScreenerRequest.model_validate(json.loads(row["request_json"]))
    except Exception as e:
        raise HTTPException(
            status_code=500,
            detail=f"Schedule {schedule_id} has an invalid stored request: {e}",
        )

    thread = threading.Thread(
        target=_run_schedule_now,
        args=(row, request),
        name=f"schedule-run-now-{schedule_id}",
        daemon=True,
    )
    thread.start()
    return {"status": "started", "schedule_id": schedule_id}
