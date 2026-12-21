from typing import List

from fastapi import APIRouter, HTTPException, Query

from app.schemas.responses import RunDetail, RunDiff, RunSummary
from app.services import run_store

router = APIRouter()


@router.get("", response_model=List[RunSummary])
def list_runs(
    limit: int = Query(default=50, ge=1, le=200, description="Maximum runs to return"),
    offset: int = Query(default=0, ge=0, description="Skip this many runs"),
):
    """
    Recent screen runs from the history database, newest first.

    Runs are only recorded while the run_history feature flag is on; with
    the flag off (or before any screen has run) this list is empty.
    """
    return run_store.get_runs(limit=limit, offset=offset)


@router.get("/{run_id}", response_model=RunDetail)
def get_run(run_id: int):
    """One run with its full request parameters and per-symbol result rows."""
    run = run_store.get_run(run_id)
    if run is None:
        raise HTTPException(status_code=404, detail=f"Run {run_id} not found")
    return run


@router.get("/{run_id}/diff", response_model=RunDiff)
def diff_run(run_id: int):
    """
    Diff a run against the most recent earlier run with the same screen
    parameters (presentation fields excluded): which symbols entered,
    left, or stayed. With no comparable previous run, every result counts
    as entered and `compared_to_run_id` is null.
    """
    diff = run_store.diff_run(run_id)
    if diff is None:
        raise HTTPException(status_code=404, detail=f"Run {run_id} not found")
    return diff
