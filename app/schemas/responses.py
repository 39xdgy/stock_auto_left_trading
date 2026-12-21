from typing import Any, Dict, List, Optional
from pydantic import BaseModel

from app.schemas.requests import ScreenerRequest


class DailyVolatilityDetail(BaseModel):
    date: str
    max_hourly_range_pct: float
    qualifying_hours: int


class StockResult(BaseModel):
    symbol: str
    name: str
    sector: str
    market_cap: float
    pe_ratio: Optional[float] = None
    avg_daily_volume: float
    last_close: Optional[float] = None
    atr_pct: Optional[float] = None
    bollinger_width_pct: Optional[float] = None
    avg_dollar_volume: Optional[float] = None
    drawdown_from_high_pct: Optional[float] = None
    rsi_14: Optional[float] = None
    last_gap_pct: Optional[float] = None
    data_as_of: Optional[str] = None
    daily_volatility: List[DailyVolatilityDetail]


class ScreenerResponse(BaseModel):
    total_scanned: int
    total_matched: int
    returned_count: int = 0
    total_errors: int
    failed_symbols: List[str]
    stale_data_symbols: List[str] = []
    universe_last_updated: Optional[str] = None
    run_id: Optional[int] = None
    parameters: ScreenerRequest
    stocks: List[StockResult]


class UniverseStatus(BaseModel):
    available: bool
    last_updated: Optional[str] = None
    staleness_days: Optional[int] = None
    refresh_in_progress: bool
    category_counts: Dict[str, int]
    total_stocks: int


class UniverseRefreshResponse(BaseModel):
    status: str
    detail: str


class RunSummary(BaseModel):
    id: int
    started_at: str
    duration_s: float
    source: str
    schedule_id: Optional[int] = None
    params_hash: str
    total_scanned: int
    total_matched: int
    total_errors: int


class RunDetail(RunSummary):
    parameters: Dict[str, Any]
    results: List[Dict[str, Any]]


class RunDiff(BaseModel):
    run_id: int
    compared_to_run_id: Optional[int] = None
    entered: List[Dict[str, Any]]
    left: List[str]
    stayed: List[str]


class ScheduleCreate(BaseModel):
    name: str
    request: ScreenerRequest
    cron: Optional[str] = None
    enabled: bool = True
    alert: bool = True


class ScheduleUpdate(BaseModel):
    name: Optional[str] = None
    request: Optional[ScreenerRequest] = None
    cron: Optional[str] = None
    enabled: Optional[bool] = None
    alert: Optional[bool] = None


class Schedule(BaseModel):
    id: int
    name: str
    request: ScreenerRequest
    cron: str
    enabled: bool
    alert: bool
    created_at: str
    last_run_id: Optional[int] = None
    next_run_time: Optional[str] = None


class ScreenJob(BaseModel):
    job_id: str
    status: str
    created_at: str
    deduped: bool = False
    progress_completed: int = 0
    progress_total: int = 0
    error: Optional[str] = None
    result: Optional[ScreenerResponse] = None


class FeatureFlags(BaseModel):
    flags: Dict[str, bool]
    descriptions: Dict[str, str]
    api_key_configured: bool
    alert_webhook_configured: bool
    scheduler_available: bool
    market_calendar_available: bool


class FeatureFlagsUpdate(BaseModel):
    flags: Dict[str, bool]
