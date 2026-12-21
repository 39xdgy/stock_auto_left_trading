"""
Decision boundaries of the core screening filters, driven end-to-end
through run_screen on the deterministic per-ticker/heuristic paths.
"""

import datetime

import pytest

from app.services.volatility_screener import run_screen
from tests.conftest import make_hourly_df, make_request


def _screen_one(env, df, **request_kwargs):
    env.yf.frames["AAA"] = df
    return run_screen(make_request(**request_kwargs))


class TestLookbackWindow:
    def test_slice_is_exactly_the_last_n_sessions(self, screen_env):
        # Oldest two days fail the threshold; the last three qualify.
        df = make_hourly_df(5, range_pcts=[0.5, 0.5, 3.0, 3.0, 3.0])
        response = _screen_one(screen_env, df, lookback_days=3)

        assert response.total_matched == 1
        details = response.stocks[0].daily_volatility
        assert [d.date for d in details] == ["2024-03-06", "2024-03-07", "2024-03-08"]

    def test_widening_the_window_pulls_in_the_failing_day(self, screen_env):
        df = make_hourly_df(5, range_pcts=[0.5, 0.5, 3.0, 3.0, 3.0])
        response = _screen_one(screen_env, df, lookback_days=4)

        assert response.total_matched == 0
        assert response.total_errors == 0

    def test_insufficient_days_is_a_clean_non_match(self, screen_env):
        df = make_hourly_df(2)
        response = _screen_one(screen_env, df, lookback_days=3)

        assert response.total_matched == 0
        assert response.total_errors == 0


class TestSanitization:
    def test_bad_bars_dropped_but_nan_open_survives(self, screen_env):
        df = make_hourly_df(3)
        middle_day = sorted(set(df.index.date))[1]
        bars = df.index[df.index.date == middle_day]

        df.loc[bars[0], "Low"] = 0.0            # Low <= 0 -> dropped
        df.loc[bars[1], "High"] = 50.0          # High < Low (100) -> dropped
        df.loc[bars[2], "Close"] = float("nan")  # NaN core column -> dropped
        df.loc[bars[3], "Open"] = float("nan")   # Open NOT in dropna subset -> kept

        response = _screen_one(screen_env, df, lookback_days=3)

        assert response.total_matched == 1
        detail = next(
            d for d in response.stocks[0].daily_volatility
            if d.date == str(middle_day)
        )
        # 7 bars minus the 3 sanitized ones; the NaN-Open bar still counts.
        assert detail.qualifying_hours == 4


class TestVolumeGate:
    @pytest.mark.parametrize(
        "volumes,min_volume,should_match",
        [
            # avg == min passes: the gate is >=, not >.
            ([1_000_000, 1_000_000, 1_000_000], 1_000_000, True),
            ([1_000_000, 1_000_000, 1_000_000], 1_000_001, False),
            # The gate is on the AVERAGE daily volume, not each day.
            ([900_000, 1_000_000, 1_100_000], 1_000_000, True),
        ],
    )
    def test_average_daily_volume_boundary(
        self, screen_env, volumes, min_volume, should_match
    ):
        df = make_hourly_df(3, volumes=volumes)
        response = _screen_one(
            screen_env, df, lookback_days=3, min_avg_daily_volume=min_volume
        )
        assert response.total_matched == (1 if should_match else 0)


class TestMinPrice:
    @pytest.mark.parametrize(
        "min_price,should_match",
        [
            (None, True),
            (50.0, True),    # last_close == min_price passes (rejects only <)
            (50.01, False),
        ],
    )
    def test_min_price_boundary(self, screen_env, min_price, should_match):
        df = make_hourly_df(3, closes=50.0)
        response = _screen_one(screen_env, df, min_price=min_price)
        assert response.total_matched == (1 if should_match else 0)
        if should_match:
            assert response.stocks[0].last_close == 50.0


class TestMaxAtrPct:
    def test_uncomputable_atr_rejected_only_when_filter_active(self, screen_env):
        # 1 lookback day = 7 bars < the 14 needed by the ATR window.
        df = make_hourly_df(1)

        response = _screen_one(screen_env, df, lookback_days=1)
        assert response.total_matched == 1
        assert response.stocks[0].atr_pct is None

        response = _screen_one(screen_env, df, lookback_days=1, max_atr_pct=50.0)
        assert response.total_matched == 0


class TestPerDayQualifyingHour:
    def test_every_day_in_window_must_qualify(self, screen_env):
        df = make_hourly_df(3, range_pcts=[3.0, 0.5, 3.0])
        response = _screen_one(screen_env, df, lookback_days=3)
        assert response.total_matched == 0

        df = make_hourly_df(3, range_pcts=[3.0, 3.0, 3.0])
        response = _screen_one(screen_env, df, lookback_days=3)
        assert response.total_matched == 1


class TestInProgressDayCutoff:
    def _frame(self):
        # Six weekdays ending Fri 2024-03-08; distinct closes on the last
        # two days reveal which window was screened.
        return make_hourly_df(6, closes=[100, 100, 100, 100, 110, 120])

    def test_before_close_excludes_todays_session(self, screen_env):
        screen_env.set_now("2024-03-08 15:59")
        response = _screen_one(screen_env, self._frame(), lookback_days=5)

        assert response.total_matched == 1
        result = response.stocks[0]
        assert result.last_close == 110.0
        assert result.data_as_of.startswith("2024-03-07")

    def test_after_close_includes_todays_session(self, screen_env):
        screen_env.set_now("2024-03-08 16:01")
        response = _screen_one(screen_env, self._frame(), lookback_days=5)

        assert response.total_matched == 1
        result = response.stocks[0]
        assert result.last_close == 120.0
        assert result.data_as_of.startswith("2024-03-08")


class TestStaleDataCheck:
    def _old_frame(self):
        # Data ends Fri 2024-03-01, a week before the frozen now.
        return make_hourly_df(3, end_date=datetime.date(2024, 3, 1))

    def test_flag_on_classifies_as_stale_not_match_not_error(self, screen_env):
        screen_env.flags(stale_data_check=True)
        response = _screen_one(screen_env, self._old_frame())

        assert response.stale_data_symbols == ["AAA"]
        assert response.total_matched == 0
        assert response.total_errors == 0
        assert response.failed_symbols == []

    def test_flag_off_screens_old_data_normally(self, screen_env):
        screen_env.flags(stale_data_check=False)
        response = _screen_one(screen_env, self._old_frame())

        assert response.stale_data_symbols == []
        assert response.total_matched == 1
        assert response.stocks[0].data_as_of.startswith("2024-03-01")
