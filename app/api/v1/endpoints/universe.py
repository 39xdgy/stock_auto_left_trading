import threading

from fastapi import APIRouter

from app.schemas.responses import UniverseRefreshResponse, UniverseStatus
from app.services.stock_fetcher import (
    get_universe_status,
    try_claim_refresh,
    update_stocks_database,
)

router = APIRouter()


@router.get("", response_model=UniverseStatus)
def universe_status():
    """
    Report the state of the cached market-cap stock universe:
    availability, last update time, staleness, per-category counts,
    and whether a refresh is currently running.
    """
    return UniverseStatus(**get_universe_status())


@router.post("/refresh", response_model=UniverseRefreshResponse)
def refresh_universe():
    """
    Kick off a background rebuild of the stock universe cache.

    The rebuild takes a long time (it walks every listed symbol via
    yfinance), so it runs in a daemon thread. The in-progress flag is
    claimed atomically BEFORE the thread starts, so two rapid POSTs cannot
    both launch a rebuild — and the thread is started here, not deferred to
    a Starlette BackgroundTask, because a background task only runs after
    the response is sent successfully: a failed send (or shutdown in
    between) would leak the claim for the life of the process. The started
    thread always reaches update_stocks_database, whose finally block
    releases the claim.
    """
    if not try_claim_refresh():
        return UniverseRefreshResponse(
            status="already_running",
            detail="A universe refresh is already in progress. Poll GET /api/v1/universe for status.",
        )

    threading.Thread(
        target=update_stocks_database,
        args=(True,),
        name="universe-refresh",
        daemon=True,
    ).start()
    return UniverseRefreshResponse(
        status="started",
        detail="Universe refresh started in the background. Watch progress via GET /api/v1/universe.",
    )
