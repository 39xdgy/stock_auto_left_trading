from enum import Enum
from typing import List, Optional
from pydantic import BaseModel, Field

from app.schemas.common import MarketCapCategory


class SortBy(str, Enum):
    avg_daily_volume = "avg_daily_volume"
    avg_dollar_volume = "avg_dollar_volume"
    atr_pct = "atr_pct"
    bollinger_width_pct = "bollinger_width_pct"
    market_cap = "market_cap"
    last_close = "last_close"
    drawdown_from_high_pct = "drawdown_from_high_pct"
    rsi_14 = "rsi_14"


class SortOrder(str, Enum):
    asc = "asc"
    desc = "desc"


class ScreenerRequest(BaseModel):
    symbols: Optional[List[str]] = Field(
        default=None,
        min_length=1,
        description=(
            "Watchlist mode: explicit ticker symbols to screen. "
            "When provided, market_cap_categories is ignored."
        ),
    )
    market_cap_categories: List[MarketCapCategory] = Field(
        default=[MarketCapCategory.mega_cap, MarketCapCategory.large_cap],
        min_length=1,
        description="Market-cap categories to scan when no symbols are given",
    )
    volatility_threshold: float = Field(
        default=2.0,
        ge=0.1,
        le=20.0,
        description="Minimum hourly price range (high-low)/low in percent to qualify as volatile",
    )
    min_avg_daily_volume: int = Field(
        default=1_000_000,
        ge=0,
        description="Minimum average daily trading volume over the lookback period",
    )
    lookback_days: int = Field(
        default=5,
        ge=1,
        le=30,
        description="Number of recent completed trading days that must each contain a qualifying volatile hour",
    )
    max_pe_ratio: Optional[float] = Field(
        default=None,
        ge=0,
        description="Maximum trailing P/E ratio. Stocks with P/E above this value are excluded. None means no P/E filter.",
    )
    min_price: Optional[float] = Field(
        default=None,
        gt=0,
        description=(
            "Minimum last close price. Filters out low-priced stocks where "
            "bid-ask spread noise masquerades as volatility. None means no price filter."
        ),
    )
    max_atr_pct: Optional[float] = Field(
        default=None,
        gt=0,
        description="Maximum 14-period hourly ATR as a percent of last close. None means no ATR filter.",
    )
    min_drawdown_pct: Optional[float] = Field(
        default=None,
        ge=0,
        le=100,
        description=(
            "Minimum drawdown from the fetched-window high, in percent of that high. "
            "Only stocks trading at least this far below their recent high pass — the "
            "left-side 'is it actually weak' gate. Requires the entry_signals feature."
        ),
    )
    max_rsi: Optional[float] = Field(
        default=None,
        ge=0,
        le=100,
        description=(
            "Maximum 14-period hourly RSI (Wilder). Oversold gate for left-side entries. "
            "Requires the entry_signals feature."
        ),
    )
    sort_by: SortBy = Field(
        default=SortBy.avg_daily_volume,
        description="Result ordering field. Stocks missing the field sort last.",
    )
    sort_order: SortOrder = Field(default=SortOrder.desc)
    limit: Optional[int] = Field(
        default=None,
        ge=1,
        le=500,
        description="Return at most this many results (after sorting). None returns all matches.",
    )
    offset: int = Field(default=0, ge=0, description="Skip this many results (after sorting).")
    include_daily_detail: bool = Field(
        default=True,
        description="When false, per-day volatility detail lists are omitted (smaller payloads).",
    )
