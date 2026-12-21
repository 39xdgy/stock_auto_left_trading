"""
Bulk-fetch path: a faked yf.download returning a (ticker, field)
MultiIndex frame, split per symbol; missing/all-NaN symbols count as
fetch errors.
"""

import pandas as pd

from app.services.volatility_screener import run_screen
from tests.conftest import make_hourly_df, make_request


def test_bulk_download_multiindex_split_and_missing_symbol_fails(
    fake_yf, freeze_now, flags
):
    flags(bulk_fetch=True, market_calendar=False)

    df_aaa = make_hourly_df(3)
    df_bbb = df_aaa.copy()
    df_bbb[:] = float("nan")  # all-NaN frame -> dropna(how="all") -> empty

    chunk = pd.concat({"AAA": df_aaa, "BBB": df_bbb}, axis=1)
    assert isinstance(chunk.columns, pd.MultiIndex)

    calls = []

    def fake_download(**kwargs):
        calls.append(kwargs)
        return chunk

    fake_yf.download = fake_download

    response = run_screen(make_request(symbols=["AAA", "BBB"]))

    # One chunked download with the exact history kwargs.
    assert len(calls) == 1
    call = calls[0]
    assert call["tickers"] == ["AAA", "BBB"]
    assert call["interval"] == "1h"
    assert call["group_by"] == "ticker"
    assert call["auto_adjust"] is True
    assert call["prepost"] is False
    assert call["threads"] is False
    assert call["progress"] is False
    assert call["repair"] is True  # repair_bars flag default
    assert call["period"].endswith("d")

    # AAA evaluated from its slice of the MultiIndex frame; BBB's empty
    # frame is a fetch error, not a silent non-match.
    assert response.total_scanned == 2
    assert response.total_matched == 1
    assert [s.symbol for s in response.stocks] == ["AAA"]
    assert response.failed_symbols == ["BBB"]
    assert response.total_errors == 1
    assert response.stale_data_symbols == []
