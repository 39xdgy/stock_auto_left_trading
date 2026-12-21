from pathlib import Path
from typing import List, Optional

from pydantic_settings import BaseSettings

REPO_ROOT = Path(__file__).resolve().parents[2]


class Settings(BaseSettings):
    api_v1_str: str = "/api/v1"
    project_name: str = "Stock Left Trading Screener"

    host: str = "0.0.0.0"
    port: int = 8002

    # CORS. Credentials are never allowed; restrict origins via .env if needed.
    cors_origins: List[str] = ["*"]

    # Concurrency / timeouts for yfinance calls
    max_workers: int = 20
    screen_timeout_seconds: int = 600
    pe_fetch_workers: int = 8
    bulk_fetch_chunk_size: int = 100

    # Market-cap universe cache
    stocks_cache_file: str = str(REPO_ROOT / "stocks_by_market_cap.json")
    universe_stale_after_days: int = 30

    # Universe refresh throttling. Yahoo rate-limits aggressive scraping
    # (429 Too Many Requests), so per-symbol info fetches share one pacing
    # gate capped at this many requests/second, and a 429 pauses all
    # workers for the cooldown (doubled each retry) before giving up.
    universe_fetch_rps: float = 2.0
    universe_fetch_retries: int = 3
    universe_fetch_cooldown_seconds: float = 30.0

    # Security: required as X-API-Key on /api/v1 when the "auth" feature flag is on
    api_key: Optional[str] = None

    # Alerts: webhook (e.g. Discord) hit when a scheduled screen finds new entrants
    alert_webhook_url: Optional[str] = None

    # Persistence
    history_db_file: str = str(REPO_ROOT / "screener_history.db")
    feature_flags_file: str = str(REPO_ROOT / "feature_flags.json")

    # Scheduler
    exchange_timezone: str = "America/New_York"
    universe_refresh_day_of_week: str = "sun"
    universe_refresh_time: str = "08:00"

    # Logging
    log_json: bool = False
    log_file: Optional[str] = None

    class Config:
        env_file = ".env"
        extra = "ignore"


settings = Settings()
