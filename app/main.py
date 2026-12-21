import logging
import os
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any, Optional

from fastapi import Depends, FastAPI, HTTPException, Request
from fastapi.encoders import jsonable_encoder
from fastapi.exceptions import RequestValidationError
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse, JSONResponse
from fastapi.staticfiles import StaticFiles
from starlette.exceptions import HTTPException as StarletteHTTPException

from app.core.config import settings
from app.core.exceptions import StockUniverseUnavailableError
from app.core.executor import shutdown_shared_executor
from app.core.logging_setup import configure_logging
from app.core.middleware import REQUEST_ID_HEADER, RequestIDMiddleware, get_request_id
from app.core.security import require_api_key

configure_logging()

from app.api.v1.router import api_router  # noqa: E402
from app.services import scheduler  # noqa: E402
from app.services.stock_fetcher import get_universe_status  # noqa: E402

logger = logging.getLogger(__name__)

STATIC_DIR = Path(__file__).resolve().parent / "static"
STATIC_DIR.mkdir(parents=True, exist_ok=True)
PANEL_FILE = STATIC_DIR / "panel.html"


@asynccontextmanager
async def lifespan(app: FastAPI):
    if scheduler.is_available():
        scheduler.start()
    yield
    scheduler.shutdown()
    shutdown_shared_executor()


app = FastAPI(
    title=settings.project_name,
    description="Screen stocks for left-side trading: large-cap, high-volume, with consistent hourly volatility",
    version="1.0.0",
    openapi_url=f"{settings.api_v1_str}/openapi.json",
    lifespan=lifespan,
)

# Credentials are deliberately disallowed: wildcard origins combined with
# allow_credentials=True would echo any Origin back with credentials enabled,
# granting every website credentialed access to the API.
app.add_middleware(
    CORSMiddleware,
    allow_origins=settings.cors_origins,
    allow_credentials=False,
    allow_methods=["*"],
    allow_headers=["*"],
)

app.add_middleware(RequestIDMiddleware)

app.mount("/static", StaticFiles(directory=str(STATIC_DIR)), name="static")

app.include_router(
    api_router,
    prefix=settings.api_v1_str,
    dependencies=[Depends(require_api_key)],
)


def _error_response(
    status_code: int,
    message: str,
    detail: Any = None,
    headers: Optional[dict] = None,
) -> JSONResponse:
    """
    Uniform error envelope. "detail" keeps the legacy FastAPI shape so
    existing clients don't break; "error" carries the structured form.
    """
    return JSONResponse(
        status_code=status_code,
        content={
            "detail": detail if detail is not None else message,
            "error": {
                "code": status_code,
                "message": message,
                "request_id": get_request_id(),
            },
        },
        headers=headers,
    )


@app.exception_handler(StockUniverseUnavailableError)
async def stock_universe_unavailable_handler(request: Request, exc: StockUniverseUnavailableError):
    return _error_response(503, exc.message)


@app.exception_handler(RequestValidationError)
async def request_validation_handler(request: Request, exc: RequestValidationError):
    return _error_response(
        422, "Request validation failed", detail=jsonable_encoder(exc.errors()))


@app.exception_handler(StarletteHTTPException)
async def http_exception_handler(request: Request, exc: StarletteHTTPException):
    message = exc.detail if isinstance(exc.detail, str) else str(exc.detail)
    return _error_response(
        exc.status_code, message, detail=exc.detail,
        headers=getattr(exc, "headers", None))


@app.exception_handler(Exception)
async def unhandled_exception_handler(request: Request, exc: Exception):
    logger.exception("Unhandled error on %s %s: %s", request.method, request.url.path, exc)
    # Starlette routes the Exception catch-all to its outermost
    # ServerErrorMiddleware, which sends the response with the raw ASGI
    # send — bypassing RequestIDMiddleware — so the X-Request-ID header
    # must be attached here. Every other handler runs inside
    # ExceptionMiddleware and gets the header from the middleware.
    return _error_response(
        500, "Internal server error",
        headers={REQUEST_ID_HEADER: get_request_id()})


def _scheduler_running() -> bool:
    """True when the background scheduler exists and is running."""
    sched = getattr(scheduler, "_scheduler", None)
    try:
        return bool(sched is not None and sched.running)
    except Exception:
        return False


@app.get("/panel", include_in_schema=False)
async def panel():
    if not PANEL_FILE.is_file():
        raise HTTPException(status_code=404, detail="Control panel not available")
    return FileResponse(str(PANEL_FILE), media_type="text/html")


@app.get("/")
async def root():
    return {
        "message": "Stock Left Trading Screener API",
        "version": "1.0.0",
        "docs": "/docs",
        "panel": "/panel",
        "health": "/health",
        "endpoints": {
            "screen": f"{settings.api_v1_str}/screener/screen",
            "screen_jobs": f"{settings.api_v1_str}/screener/jobs",
            "runs": f"{settings.api_v1_str}/runs",
            "schedules": f"{settings.api_v1_str}/schedules",
            "features": f"{settings.api_v1_str}/features",
            "universe_status": f"{settings.api_v1_str}/universe",
            "universe_refresh": f"{settings.api_v1_str}/universe/refresh",
        },
    }


@app.get("/health")
def health_check():
    universe = get_universe_status()
    degraded = not universe["available"] or (
        universe["staleness_days"] is not None
        and universe["staleness_days"] > settings.universe_stale_after_days
    )
    return {
        "status": "degraded" if degraded else "healthy",
        "universe": universe,
        "scheduler_running": _scheduler_running(),
    }


if __name__ == "__main__":
    import uvicorn

    uvicorn.run(
        "app.main:app",
        host=settings.host,
        port=settings.port,
        reload=bool(os.getenv("DEV_RELOAD")),
        log_level="info",
    )
