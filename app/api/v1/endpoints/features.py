from fastapi import APIRouter, HTTPException

from app.core.config import settings
from app.schemas.responses import FeatureFlags, FeatureFlagsUpdate
from app.services import market_calendar, scheduler
from app.services.feature_flags import FLAG_DESCRIPTIONS, get_all_flags, set_flags

router = APIRouter()


def _current_features() -> FeatureFlags:
    """Current flag values plus the environment facts the panel warns about."""
    return FeatureFlags(
        flags=get_all_flags(),
        descriptions=FLAG_DESCRIPTIONS,
        api_key_configured=bool(settings.api_key),
        alert_webhook_configured=bool(settings.alert_webhook_url),
        scheduler_available=scheduler.is_available(),
        market_calendar_available=market_calendar.is_available(),
    )


@router.get("", response_model=FeatureFlags)
def get_features():
    """
    All feature flags with their descriptions, plus whether the optional
    dependencies each flag relies on (API key, webhook URL, APScheduler,
    pandas_market_calendars) are actually configured/installed.
    """
    return _current_features()


@router.put("", response_model=FeatureFlags)
def update_features(payload: FeatureFlagsUpdate):
    """
    Apply partial feature-flag updates and persist them to disk. Unknown
    flag names or non-boolean values are rejected with a 400. Toggles
    take effect immediately — no restart required.
    """
    try:
        set_flags(payload.flags)
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))
    return _current_features()
