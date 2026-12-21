from fastapi import APIRouter

from app.api.v1.endpoints import features, runs, schedules, screener, universe

api_router = APIRouter()

api_router.include_router(
    screener.router,
    prefix="/screener",
    tags=["screener"],
)

api_router.include_router(
    universe.router,
    prefix="/universe",
    tags=["universe"],
)

api_router.include_router(
    runs.router,
    prefix="/runs",
    tags=["runs"],
)

api_router.include_router(
    schedules.router,
    prefix="/schedules",
    tags=["schedules"],
)

api_router.include_router(
    features.router,
    prefix="/features",
    tags=["features"],
)
