"""
Async screen jobs: submit a ScreenerRequest, poll for progress/result.

Each job runs screen_runner.execute_screen on its OWN daemon thread —
deliberately NOT on the shared executor, where a job occupying a pool
slot would starve the screen's own symbol fan-out. Overall concurrency
is capped at 2 via a semaphore; queued jobs wait in their thread.

Identical in-flight requests are deduplicated (single-flight) on a hash
of the full request JSON, so double-clicks in the panel don't trigger
two screens.
"""

import hashlib
import json
import logging
import threading
import uuid
from datetime import datetime, timezone
from typing import Any, Dict, List, Optional

from app.schemas.requests import ScreenerRequest
from app.services import screen_runner

logger = logging.getLogger(__name__)

_MAX_CONCURRENT_JOBS = 2
_MAX_FINISHED_JOBS = 50
_ACTIVE_STATUSES = ("queued", "running")
_FINISHED_STATUSES = ("done", "error")

_lock = threading.Lock()
_jobs: Dict[str, Dict[str, Any]] = {}
_order: List[str] = []  # job_ids in submission order (oldest first)
_semaphore = threading.Semaphore(_MAX_CONCURRENT_JOBS)


def _request_hash(request: ScreenerRequest) -> str:
    """Single-flight key: sha256 of the FULL request JSON."""
    payload = json.dumps(request.model_dump(mode="json"), sort_keys=True)
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


def _snapshot_locked(record: Dict[str, Any]) -> Dict[str, Any]:
    """ScreenJob-shaped copy of a registry record. Caller holds _lock."""
    return {
        "job_id": record["job_id"],
        "status": record["status"],
        "created_at": record["created_at"],
        "deduped": record["deduped"],
        "progress_completed": record["progress_completed"],
        "progress_total": record["progress_total"],
        "error": record["error"],
        "result": record["result"],
    }


def _prune_locked() -> None:
    """Drop the oldest finished jobs beyond the last 50. Caller holds _lock."""
    finished = [jid for jid in _order
                if _jobs[jid]["status"] in _FINISHED_STATUSES]
    excess = len(finished) - _MAX_FINISHED_JOBS
    for jid in finished[:max(excess, 0)]:
        _order.remove(jid)
        del _jobs[jid]


def _run_job(job_id: str, request: ScreenerRequest) -> None:
    """Job thread body: wait for a slot, run the screen, record the outcome."""
    with _semaphore:
        with _lock:
            record = _jobs.get(job_id)
            if record is None:
                return
            record["status"] = "running"

        def progress_callback(completed: int, total: int) -> None:
            with _lock:
                rec = _jobs.get(job_id)
                if rec is not None:
                    rec["progress_completed"] = completed
                    rec["progress_total"] = total

        try:
            response = screen_runner.execute_screen(
                request, source="job", progress_callback=progress_callback)
        except Exception as e:
            logger.error("Screen job %s failed: %s", job_id, e)
            with _lock:
                rec = _jobs.get(job_id)
                if rec is not None:
                    rec["status"] = "error"
                    rec["error"] = str(e)
                _prune_locked()
            return

        with _lock:
            rec = _jobs.get(job_id)
            if rec is not None:
                rec["status"] = "done"
                rec["result"] = response
            _prune_locked()


def submit(request: ScreenerRequest) -> Dict[str, Any]:
    """
    Queue a screen job for the request and return its ScreenJob-shaped
    dict. An existing queued/running job for an identical request is
    returned instead, with deduped=True.
    """
    request_hash = _request_hash(request)

    with _lock:
        for jid in reversed(_order):
            record = _jobs[jid]
            if (record["hash"] == request_hash
                    and record["status"] in _ACTIVE_STATUSES):
                snapshot = _snapshot_locked(record)
                snapshot["deduped"] = True
                logger.info("Screen job %s deduped onto in-flight job %s",
                            request_hash[:12], jid)
                return snapshot

        job_id = uuid.uuid4().hex[:12]
        record = {
            "job_id": job_id,
            "status": "queued",
            "created_at": datetime.now(timezone.utc).isoformat(),
            "deduped": False,
            "progress_completed": 0,
            "progress_total": 0,
            "error": None,
            "result": None,
            "hash": request_hash,
        }
        _jobs[job_id] = record
        _order.append(job_id)
        _prune_locked()
        snapshot = _snapshot_locked(record)

    thread = threading.Thread(
        target=_run_job,
        args=(job_id, request),
        name=f"screen-job-{job_id}",
        daemon=True,
    )
    thread.start()
    logger.info("Screen job %s queued", job_id)
    return snapshot


def get_job(job_id: str) -> Optional[Dict[str, Any]]:
    """ScreenJob-shaped dict for a job, or None when unknown/pruned."""
    with _lock:
        record = _jobs.get(job_id)
        if record is None:
            return None
        return _snapshot_locked(record)


def list_jobs() -> List[Dict[str, Any]]:
    """All known jobs, newest first."""
    with _lock:
        return [_snapshot_locked(_jobs[jid]) for jid in reversed(_order)]
