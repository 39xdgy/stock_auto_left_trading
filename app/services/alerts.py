"""
Outbound webhook alerts (Discord-compatible {"content": ...} payload) for
scheduled screens that find new entrants.

Fully optional and fail-safe: nothing is sent unless the "alerts" feature
flag is on AND settings.alert_webhook_url is configured, and delivery
failures are logged as warnings — this module never raises.
"""

import logging
from typing import Any, Dict, List

import httpx

from app.core.config import settings
from app.services.feature_flags import get_flag

logger = logging.getLogger(__name__)

# Discord hard-caps message content at 2000 characters; 15 entrant lines
# plus a context line stays comfortably under it.
_MAX_ENTRANTS_SHOWN = 15
_MAX_CONTENT_CHARS = 2000
_WEBHOOK_TIMEOUT_S = 10


def _format_entrant(row: Dict[str, Any]) -> str:
    """One human-readable line per entrant: symbol plus key trade stats."""
    parts = [str(row.get("symbol", "?"))]
    last_close = row.get("last_close")
    if last_close is not None:
        parts.append(f"close {last_close:.2f}")
    atr_pct = row.get("atr_pct")
    if atr_pct is not None:
        parts.append(f"ATR {atr_pct:.2f}%")
    avg_dollar_volume = row.get("avg_dollar_volume")
    if avg_dollar_volume is not None:
        parts.append(f"${avg_dollar_volume:,.0f}/day")
    return "- " + " | ".join(parts)


def notify_new_entrants(entered: List[Dict[str, Any]], context: str) -> bool:
    """
    POST a new-entrants alert to the configured webhook. Returns True only
    when the webhook accepted the message. Returns False without any I/O
    when alerting is disabled or unconfigured. Never raises.
    """
    if not get_flag("alerts") or not settings.alert_webhook_url:
        return False

    lines = [context]
    lines.extend(_format_entrant(row) for row in entered[:_MAX_ENTRANTS_SHOWN])
    if len(entered) > _MAX_ENTRANTS_SHOWN:
        lines.append(f"... and {len(entered) - _MAX_ENTRANTS_SHOWN} more")
    content = "\n".join(lines)[:_MAX_CONTENT_CHARS]

    try:
        response = httpx.post(
            settings.alert_webhook_url,
            json={"content": content},
            timeout=_WEBHOOK_TIMEOUT_S,
        )
        response.raise_for_status()
        logger.info("Alert sent: %d new entrant(s) (%s)", len(entered), context)
        return True
    except Exception as e:
        logger.warning("Alert webhook delivery failed: %s", e)
        return False
