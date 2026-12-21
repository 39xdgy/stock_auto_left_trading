"""
API-key auth dependency for the /api/v1 router, gated by the "auth"
feature flag so it can be toggled live from the control panel.
"""

import logging
import secrets
from typing import Optional

from fastapi import HTTPException, Security
from fastapi.security import APIKeyHeader

from app.core.config import settings
from app.services.feature_flags import get_flag

logger = logging.getLogger(__name__)

_api_key_header = APIKeyHeader(name="X-API-Key", auto_error=False)

# Log the "auth on but no key configured" misconfiguration once per process,
# not once per request.
_missing_key_logged = False


def require_api_key(api_key: Optional[str] = Security(_api_key_header)) -> None:
    """
    Dependency wired once onto the /api/v1 router in main.py.

    - "auth" flag off: allow everything.
    - Flag on but API_KEY unset: allow (a flag toggle must never lock the
      owner out), but log an error once per process.
    - Otherwise: constant-time compare of the X-API-Key header; 401 on
      missing/mismatched key.
    """
    global _missing_key_logged

    if not get_flag("auth"):
        return

    if not settings.api_key:
        if not _missing_key_logged:
            logger.error(
                "The 'auth' feature flag is enabled but API_KEY is not "
                "configured; allowing all requests so the owner is not "
                "locked out. Set API_KEY in .env to enforce auth.")
            _missing_key_logged = True
        return

    if api_key is None or not secrets.compare_digest(
            api_key.encode("utf-8"), settings.api_key.encode("utf-8")):
        raise HTTPException(status_code=401, detail="Invalid or missing API key")
