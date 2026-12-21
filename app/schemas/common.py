from enum import Enum


class MarketCapCategory(str, Enum):
    mega_cap = "mega_cap"
    large_cap = "large_cap"
    mid_cap = "mid_cap"
    small_cap = "small_cap"
    micro_cap = "micro_cap"
