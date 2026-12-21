"""
Left-side entry signals (drawdown from high, Wilder RSI, gap %) on a
hand-constructed frame, plus the min_drawdown_pct/max_rsi filters.
"""

import pytest

from app.services.volatility_screener import run_screen
from tests.conftest import make_hourly_df, make_request


def _signal_frame():
    """
    4 weekdays ending Fri 2024-03-08.

    Day 0 (outside any 3-day window): flat at 200 with zero range, so the
    full-frame window high is exactly 200. Days 1-3: 21 bars rising
    100..120, so within the 3-day target window every diff is a gain.

    Known values for lookback_days=3:
      drawdown = (200 - 120) / 200 * 100 = 40.0   (window high BEFORE slice)
      rsi_14   = 100.0                            (no losses in the window)
      gap      = (114 - 113) / 113 * 100          (first bar of day 3 vs
                                                   last close of day 2)
    """
    closes = [200.0] * 7 + [float(100 + i) for i in range(21)]
    return make_hourly_df(4, range_pcts=[0.0, 3.0, 3.0, 3.0], closes=closes)


EXPECTED_GAP = round((114.0 - 113.0) / 113.0 * 100, 4)


def _screen(env, df, **kwargs):
    env.yf.frames["AAA"] = df
    return run_screen(make_request(**kwargs))


class TestSignalValues:
    def test_drawdown_rsi_and_gap_on_constructed_frame(self, screen_env):
        response = _screen(screen_env, _signal_frame(), lookback_days=3)

        assert response.total_matched == 1
        result = response.stocks[0]
        assert result.drawdown_from_high_pct == pytest.approx(40.0)
        assert result.rsi_14 == pytest.approx(100.0)
        assert result.last_gap_pct == pytest.approx(EXPECTED_GAP)

    def test_rsi_none_with_fewer_than_15_window_bars(self, screen_env):
        # lookback 2 -> 14 bars in the target window -> RSI undefined.
        response = _screen(screen_env, _signal_frame(), lookback_days=2)

        assert response.total_matched == 1
        result = response.stocks[0]
        assert result.rsi_14 is None
        # Drawdown still uses the FULL fetched frame's high (200).
        assert result.drawdown_from_high_pct == pytest.approx(40.0)

    def test_gap_none_without_open_column(self, screen_env):
        df = make_hourly_df(3, with_open=False)
        response = _screen(screen_env, df, lookback_days=3)

        assert response.total_matched == 1
        assert response.stocks[0].last_gap_pct is None

    def test_signals_none_when_entry_signals_flag_off(self, screen_env):
        screen_env.flags(entry_signals=False)
        response = _screen(screen_env, _signal_frame(), lookback_days=3)

        assert response.total_matched == 1
        result = response.stocks[0]
        assert result.drawdown_from_high_pct is None
        assert result.rsi_14 is None
        assert result.last_gap_pct is None

    def test_signal_filter_forces_computation_even_with_flag_off(self, screen_env):
        screen_env.flags(entry_signals=False)
        response = _screen(
            screen_env, _signal_frame(), lookback_days=3, min_drawdown_pct=40.0
        )

        assert response.total_matched == 1
        assert response.stocks[0].drawdown_from_high_pct == pytest.approx(40.0)


class TestSignalFilters:
    @pytest.mark.parametrize(
        "kwargs,should_match",
        [
            # drawdown is exactly 40.0; the filter rejects when < threshold.
            ({"min_drawdown_pct": 40.0}, True),
            ({"min_drawdown_pct": 40.5}, False),
            # rsi is exactly 100.0; the filter rejects when > threshold.
            ({"max_rsi": 100.0}, True),
            ({"max_rsi": 99.9}, False),
        ],
    )
    def test_boundaries(self, screen_env, kwargs, should_match):
        response = _screen(screen_env, _signal_frame(), lookback_days=3, **kwargs)
        assert response.total_matched == (1 if should_match else 0)

    def test_none_rsi_rejects_when_max_rsi_active(self, screen_env):
        # 14-bar window -> rsi None -> an active max_rsi must reject.
        response = _screen(
            screen_env, _signal_frame(), lookback_days=2, max_rsi=50.0
        )
        assert response.total_matched == 0
