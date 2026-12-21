from typing import List, Optional

from fastapi import APIRouter, HTTPException, Query

from app.schemas.requests import ScreenerRequest, SortBy
from app.schemas.responses import ScreenerResponse, ScreenJob
from app.services import job_manager
from app.services.screen_runner import execute_screen

router = APIRouter()


@router.post("/screen", response_model=ScreenerResponse)
def screen_stocks(request: ScreenerRequest):
    """
    Screen stocks for left-side trading candidates.

    Universe selection:
    - Watchlist mode: when `symbols` is provided, only those tickers are
      screened and `market_cap_categories` is ignored.
    - Otherwise the cached universe is scanned for the requested
      market cap categories (large/mega by default).

    Filters:
    - Average daily volume above threshold
    - Each of the past N trading days must have at least one hour
      where (high - low) / low >= volatility_threshold %
    - Optional `max_pe_ratio`: exclude stocks with trailing P/E above the limit
    - Optional `min_price`: exclude low-priced stocks whose bid-ask spread
      noise masquerades as volatility
    - Optional `max_atr_pct`: exclude stocks whose 14-period hourly ATR
      exceeds this percent of last close
    - Optional `min_drawdown_pct` / `max_rsi`: left-side entry gates on
      drawdown from the recent high and hourly Wilder RSI

    Runs through screen_runner.execute_screen, which also persists the run
    to history (when the run_history flag is on) and sets `run_id`.

    Declared as a plain (non-async) endpoint so FastAPI runs it on its
    threadpool; the synchronous multi-minute screen would otherwise block
    the event loop and hang every other request (including /health).
    """
    return execute_screen(request, source="api")


@router.get("/screen", response_model=ScreenerResponse)
def quick_screen(
    symbols: str = Query(
        ...,
        description="Comma-separated ticker symbols to screen (watchlist mode)",
    ),
    volatility_threshold: Optional[float] = Query(
        default=None,
        ge=0.1,
        le=20.0,
        description="Minimum hourly price range (high-low)/low in percent",
    ),
    lookback_days: Optional[int] = Query(
        default=None,
        ge=1,
        le=30,
        description="Number of recent completed trading days to require",
    ),
    min_avg_daily_volume: Optional[int] = Query(
        default=None,
        ge=0,
        description="Minimum average daily trading volume over the lookback period",
    ),
    limit: Optional[int] = Query(
        default=None,
        ge=1,
        le=500,
        description="Return at most this many results (after sorting)",
    ),
    sort_by: Optional[SortBy] = Query(
        default=None,
        description="Result ordering field. Stocks missing the field sort last.",
    ),
):
    """
    Quick watchlist screen via query parameters — a curl/browser-friendly
    variant of POST /screen for a handful of explicit symbols.

    Unspecified parameters use the ScreenerRequest defaults; the screen
    runs through the same execute path (history, run_id) as POST /screen.
    """
    symbol_list = [s.strip().upper() for s in symbols.split(",") if s.strip()]
    if not symbol_list:
        raise HTTPException(
            status_code=422,
            detail="symbols must contain at least one ticker symbol",
        )

    params = {"symbols": symbol_list}
    if volatility_threshold is not None:
        params["volatility_threshold"] = volatility_threshold
    if lookback_days is not None:
        params["lookback_days"] = lookback_days
    if min_avg_daily_volume is not None:
        params["min_avg_daily_volume"] = min_avg_daily_volume
    if limit is not None:
        params["limit"] = limit
    if sort_by is not None:
        params["sort_by"] = sort_by

    return execute_screen(ScreenerRequest(**params), source="api")


@router.post("/jobs", response_model=ScreenJob, status_code=202)
def submit_screen_job(request: ScreenerRequest):
    """
    Queue a screen to run asynchronously and return immediately with a
    job id to poll. An identical request already queued or running is
    returned instead, with `deduped` set (single-flight), so double
    submissions never trigger two screens.
    """
    return job_manager.submit(request)


@router.get("/jobs", response_model=List[ScreenJob])
def list_screen_jobs():
    """All known screen jobs, newest first (finished jobs are pruned to the last 50)."""
    return job_manager.list_jobs()


@router.get("/jobs/{job_id}", response_model=ScreenJob)
def get_screen_job(job_id: str):
    """
    One screen job by id: status, progress counters, and — once done —
    the full ScreenerResponse in `result`.
    """
    job = job_manager.get_job(job_id)
    if job is None:
        raise HTTPException(status_code=404, detail=f"Screen job '{job_id}' not found")
    return job
