"""
Sorting (None-last in both directions), offset/limit paging,
returned_count, include_daily_detail=False copies, and _sanitize_pe.
"""

import math

import pytest

from app.services.volatility_screener import _sanitize_pe, run_screen_detailed
from tests.conftest import make_hourly_df, make_request


@pytest.fixture
def four_symbols(screen_env):
    """
    AAA/BBB/CCC with constant per-bar range (so atr_pct ~= the range pct)
    and DDD with only 13 window bars, so its ATR (and RSI/Bollinger) are
    None and it must sort last regardless of direction.
    """
    screen_env.yf.frames["AAA"] = make_hourly_df(3, range_pcts=4.0)
    screen_env.yf.frames["BBB"] = make_hourly_df(3, range_pcts=2.5)
    screen_env.yf.frames["CCC"] = make_hourly_df(3, range_pcts=3.0)

    df = make_hourly_df(3, range_pcts=3.0)
    # Keep day 1 whole and only 3 bars of days 2-3: 13 bars < the 14-bar ATR window.
    screen_env.yf.frames["DDD"] = df.iloc[list(range(7)) + [7, 8, 9] + [14, 15, 16]]
    return screen_env


SYMBOLS = ["AAA", "BBB", "CCC", "DDD"]


def test_sort_asc_none_last_paging_and_detail_stripping(four_symbols):
    request = make_request(
        symbols=SYMBOLS,
        sort_by="atr_pct",
        sort_order="asc",
        limit=2,
        offset=1,
        include_daily_detail=False,
    )
    response, all_matches = run_screen_detailed(request)

    # all_matches: every match, sorted, UNPAGED, detail intact.
    assert [r.symbol for r in all_matches] == ["BBB", "CCC", "AAA", "DDD"]
    assert all_matches[0].atr_pct == pytest.approx(2.5, abs=1e-3)
    assert all_matches[2].atr_pct == pytest.approx(4.0, abs=1e-3)
    assert all_matches[3].atr_pct is None
    assert len(all_matches[0].daily_volatility) == 3

    # response.stocks: the offset/limit page of the same ordering.
    assert response.total_matched == 4
    assert response.returned_count == 2
    assert [r.symbol for r in response.stocks] == ["CCC", "AAA"]

    # include_daily_detail=False strips the page COPIES only.
    assert all(r.daily_volatility == [] for r in response.stocks)
    assert all(len(r.daily_volatility) == 3 for r in all_matches)


def test_sort_desc_keeps_none_last(four_symbols):
    request = make_request(symbols=SYMBOLS, sort_by="atr_pct", sort_order="desc")
    response, all_matches = run_screen_detailed(request)

    assert [r.symbol for r in all_matches] == ["AAA", "CCC", "BBB", "DDD"]
    assert response.returned_count == 4  # no limit -> full list returned


def test_offset_beyond_matches_returns_empty_page(four_symbols):
    request = make_request(symbols=SYMBOLS, offset=10)
    response, all_matches = run_screen_detailed(request)

    assert response.total_matched == 4
    assert response.returned_count == 0
    assert response.stocks == []
    assert len(all_matches) == 4


@pytest.mark.parametrize(
    "raw,expected",
    [
        (12.345, 12.35),          # finite -> rounded to 2 decimals
        (10, 10.0),               # ints accepted
        (float("inf"), None),
        (float("-inf"), None),
        (float("nan"), None),
        ("20", None),             # non-numeric types rejected
        (None, None),
        (True, 1.0),              # bool is an int; finite -> kept
    ],
)
def test_sanitize_pe(raw, expected):
    result = _sanitize_pe(raw)
    if expected is None:
        assert result is None
    else:
        assert result == pytest.approx(expected)
        assert math.isfinite(result)
