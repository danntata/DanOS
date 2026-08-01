"""Forecast: distribution reduction, sizing, ranking, and the self-benchmark."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from decimal import Decimal

import pytest
from danos_data.providers import Candle
from danos_forecast import (
    Dial,
    FakeForecaster,
    Forecast,
    Forecaster,
    ForecastError,
    KronosForecaster,
    recommend_dial,
    run_benchmark,
)
from danos_forecast.kronos import _reduce_paths


def candles(n: int = 20, last: str = "3350") -> list[Candle]:
    base = datetime(2026, 7, 15, tzinfo=UTC)
    close = Decimal(last)
    return [
        Candle(
            ts=base + timedelta(minutes=5 * i),
            open=close,
            high=close + 5,
            low=close - 5,
            close=close,
        )
        for i in range(n)
    ]


class TestProtocol:
    def test_fake_satisfies_the_protocol(self) -> None:
        assert isinstance(FakeForecaster(), Forecaster)

    def test_kronos_satisfies_the_protocol(self) -> None:
        assert isinstance(KronosForecaster(), Forecaster)

    def test_importing_the_service_needs_no_torch(self) -> None:
        """The lazy import is structural: everything except the model call must
        run on a machine with no ML stack."""
        import sys

        assert "torch" not in sys.modules


class TestReduction:
    def test_symmetric_paths_give_a_coin_flip(self) -> None:
        base = 100.0
        paths = [[base * (1 + o)] for o in (-0.02, -0.01, 0.0, 0.01, 0.02)]
        f = _reduce_paths(
            "X", "m", paths, last_close=Decimal(100), horizon_bars=1, sample_count=5, latency_ms=1
        )
        assert f.direction_prob_up == pytest.approx(0.4, abs=0.21)
        assert abs(f.expected_move_pct) < 0.001

    def test_all_paths_up_gives_certainty(self) -> None:
        paths = [[100.0 * (1 + 0.01 * (i + 1))] for i in range(10)]
        f = _reduce_paths(
            "X", "m", paths, last_close=Decimal(100), horizon_bars=1, sample_count=10, latency_ms=1
        )
        assert f.direction_prob_up == 1.0
        assert f.direction_confidence == 1.0
        assert f.expected_move_pct > 0

    def test_tight_paths_have_low_dispersion(self) -> None:
        tight = [[100.0 + i * 0.001] for i in range(20)]
        wide = [[100.0 + i * 1.0] for i in range(20)]
        ft = _reduce_paths(
            "X", "m", tight, last_close=Decimal(100), horizon_bars=1, sample_count=20, latency_ms=1
        )
        fw = _reduce_paths(
            "X", "m", wide, last_close=Decimal(100), horizon_bars=1, sample_count=20, latency_ms=1
        )
        assert ft.dispersion < fw.dispersion

    def test_no_paths_raises_rather_than_returning_zero(self) -> None:
        """A missing forecast must surface as an error, never as a confident zero."""
        with pytest.raises(ForecastError, match="no paths"):
            _reduce_paths(
                "X", "m", [], last_close=Decimal(100), horizon_bars=1, sample_count=0, latency_ms=0
            )

    def test_percentiles_are_ordered(self) -> None:
        paths = [[100.0 + i] for i in range(50)]
        f = _reduce_paths(
            "X", "m", paths, last_close=Decimal(100), horizon_bars=1, sample_count=50, latency_ms=1
        )
        assert f.p10 <= f.p50 <= f.p90
        assert f.low_p05 <= f.high_p95


class TestDirectionConfidence:
    @pytest.mark.parametrize(
        ("prob_up", "expected"),
        [(0.5, 0.0), (1.0, 1.0), (0.0, 1.0), (0.75, 0.5), (0.25, 0.5)],
    )
    def test_symmetric_around_a_coin_flip(self, prob_up: float, expected: float) -> None:
        """0.55 and 0.45 are equally weak signals in opposite directions, and a
        ranking key must treat them the same."""
        f = Forecast(
            symbol="X",
            model="m",
            horizon_bars=1,
            sample_count=1,
            p10=Decimal(1),
            p50=Decimal(1),
            p90=Decimal(1),
            low_p05=Decimal(1),
            high_p95=Decimal(1),
            direction_prob_up=prob_up,
            expected_move_pct=1.0,
            dispersion=0.0,
            latency_ms=0,
        )
        assert f.direction_confidence == pytest.approx(expected)


class TestEdgeScore:
    def _f(self, move: float, conf_prob: float, disp: float) -> Forecast:
        return Forecast(
            symbol="X",
            model="m",
            horizon_bars=1,
            sample_count=1,
            p10=Decimal(1),
            p50=Decimal(1),
            p90=Decimal(1),
            low_p05=Decimal(1),
            high_p95=Decimal(1),
            direction_prob_up=conf_prob,
            expected_move_pct=move,
            dispersion=disp,
            latency_ms=0,
        )

    def test_bigger_move_ranks_higher(self) -> None:
        assert self._f(2.0, 0.9, 0.1).edge_score > self._f(0.5, 0.9, 0.1).edge_score

    def test_more_agreement_ranks_higher(self) -> None:
        assert self._f(1.0, 0.95, 0.1).edge_score > self._f(1.0, 0.55, 0.1).edge_score

    def test_more_dispersion_ranks_LOWER(self) -> None:
        assert self._f(1.0, 0.9, 0.1).edge_score > self._f(1.0, 0.9, 2.0).edge_score

    def test_a_coin_flip_scores_zero_however_big_the_move(self) -> None:
        """No directional agreement means no edge, regardless of magnitude."""
        assert self._f(10.0, 0.5, 0.01).edge_score == 0.0

    def test_direction_does_not_change_the_score(self) -> None:
        """Ranking asks 'how strong', not 'which way'. Side is decided later."""
        assert self._f(1.0, 0.9, 0.1).edge_score == pytest.approx(
            self._f(-1.0, 0.1, 0.1).edge_score
        )


class TestSizingFromDispersion:
    def _f(self, disp: float) -> Forecast:
        return Forecast(
            symbol="X",
            model="m",
            horizon_bars=1,
            sample_count=1,
            p10=Decimal(90),
            p50=Decimal(100),
            p90=Decimal(110),
            low_p05=Decimal(85),
            high_p95=Decimal(115),
            direction_prob_up=0.8,
            expected_move_pct=1.0,
            dispersion=disp,
            latency_ms=0,
        )

    def test_tight_distribution_sizes_up(self) -> None:
        assert self._f(0.01).size_multiplier(max_dispersion=0.10) > 0.85

    def test_wide_distribution_sizes_down(self) -> None:
        assert self._f(0.08).size_multiplier(max_dispersion=0.10) < 0.25

    def test_dispersion_at_the_ceiling_means_NO_trade(self) -> None:
        assert self._f(0.10).size_multiplier(max_dispersion=0.10) == 0.0
        assert self._f(0.50).size_multiplier(max_dispersion=0.10) == 0.0

    def test_never_exceeds_one(self) -> None:
        assert self._f(0.0).size_multiplier(max_dispersion=0.10) == 1.0

    def test_max_dispersion_must_be_supplied_and_positive(self) -> None:
        """No baked-in universal: what counts as 'wide' differs per instrument."""
        with pytest.raises(ValueError, match="max_dispersion"):
            self._f(0.01).size_multiplier(max_dispersion=0.0)

    def test_stop_and_target_come_from_sampled_extremes(self) -> None:
        f = self._f(0.02)
        assert f.suggested_stop(long=True) == Decimal(85)
        assert f.suggested_target(long=True) == Decimal(115)
        # Short flips both.
        assert f.suggested_stop(long=False) == Decimal(115)
        assert f.suggested_target(long=False) == Decimal(85)


class TestFakeForecaster:
    async def test_is_deterministic(self) -> None:
        a = await FakeForecaster().forecast("X", candles(), horizon_bars=12, sample_count=30)
        b = await FakeForecaster().forecast("X", candles(), horizon_bars=12, sample_count=30)
        assert a.p50 == b.p50
        assert a.dispersion == b.dispersion

    async def test_drift_moves_the_median(self) -> None:
        up = await FakeForecaster(drift=0.01).forecast(
            "X", candles(), horizon_bars=12, sample_count=30
        )
        down = await FakeForecaster(drift=-0.01).forecast(
            "X", candles(), horizon_bars=12, sample_count=30
        )
        assert up.expected_move_pct > 0 > down.expected_move_pct

    async def test_spread_controls_dispersion(self) -> None:
        tight = await FakeForecaster(spread=0.0005).forecast(
            "X", candles(), horizon_bars=12, sample_count=30
        )
        wide = await FakeForecaster(spread=0.05).forecast(
            "X", candles(), horizon_bars=12, sample_count=30
        )
        assert tight.dispersion < wide.dispersion

    async def test_no_candles_raises(self) -> None:
        with pytest.raises(ForecastError, match="no candles"):
            await FakeForecaster().forecast("X", [], horizon_bars=12, sample_count=30)


class TestKronosIntegrationPointIsHonest:
    """The Kronos adapter must never produce a number it did not earn.

    Two failure modes exist on the way to a real forecast, and BOTH must raise
    rather than return: the package is not installed, or the call signature has
    not been verified against upstream. Which one you hit depends on the box,
    so the invariant under test is "raises ForecastError, returns nothing".
    """

    async def test_never_returns_a_forecast_it_did_not_compute(self) -> None:
        with pytest.raises(ForecastError) as exc:
            await KronosForecaster().forecast("XAUUSD", candles(), horizon_bars=12, sample_count=30)
        assert "not importable" in str(exc.value), f"unhelpful failure: {exc.value}"

    async def test_missing_package_names_the_install_source(self) -> None:
        """On a box with no ML stack this is the guard that fires."""
        with pytest.raises(ForecastError, match="shiyu-coder/Kronos"):
            await KronosForecaster().forecast("XAUUSD", candles(), horizon_bars=12, sample_count=30)

    async def test_reports_not_ready_before_load(self) -> None:
        assert not await KronosForecaster().ready()


class TestIdenticalPathsAreRefused:
    """The most expensive bug available in this integration, and the cheapest
    check for it.

    Kronos's own predict() averages its sample dimension away before returning
    (`np.mean(preds, axis=1)` inside auto_regressive_inference). Asking it for
    N samples in ONE call yields one mean path. If that path were read as a
    distribution, dispersion would be 0.0 and direction probability exactly
    1.0 or 0.0 - every downstream component would keep working and every
    number would be wrong, with sizing reading a mean path as certainty.

    So the adapter samples by repeated calls, and verifies the result actually
    varies rather than trusting that it does.
    """

    def test_identical_paths_raise(self) -> None:
        from danos_forecast.kronos import _assert_paths_differ

        with pytest.raises(ForecastError, match="IDENTICAL"):
            _assert_paths_differ([[1.0, 2.0], [1.0, 2.0], [1.0, 2.0]])

    def test_the_message_explains_the_consequence_not_just_the_symptom(self) -> None:
        from danos_forecast.kronos import _assert_paths_differ

        with pytest.raises(ForecastError) as exc:
            _assert_paths_differ([[1.0], [1.0]])
        text = str(exc.value)
        assert "dispersion" in text
        assert "sample_count" in text or "predict()" in text

    def test_genuinely_varying_paths_pass(self) -> None:
        from danos_forecast.kronos import _assert_paths_differ

        _assert_paths_differ([[1.0, 2.0], [1.0, 2.1], [0.9, 2.0]])

    def test_a_single_path_is_not_a_contradiction(self) -> None:
        """sample_count=1 is a degenerate but legitimate configuration; it
        cannot be self-inconsistent."""
        from danos_forecast.kronos import _assert_paths_differ

        _assert_paths_differ([[1.0, 2.0]])


class TestFutureTimestamps:
    def test_cadence_is_measured_from_the_bars(self) -> None:
        from danos_forecast.kronos import _future_timestamps

        out = _future_timestamps(candles(n=10), 3)
        assert len(out) == 3
        assert out[1] - out[0] == timedelta(minutes=5)

    def test_the_first_predicted_bar_follows_the_last_observed_one(self) -> None:
        from danos_forecast.kronos import _future_timestamps

        bars = candles(n=10)
        out = _future_timestamps(bars, 2)
        assert out[0] == bars[-1].ts + timedelta(minutes=5)

    def test_out_of_order_bars_are_refused(self) -> None:
        """A negative step would generate timestamps running backwards and
        label the forecast with a horizon it does not have."""
        from danos_forecast.kronos import _future_timestamps

        bars = candles(n=10)
        with pytest.raises(ForecastError, match="ascending"):
            _future_timestamps([bars[5], bars[2]], 3)

    def test_one_bar_cannot_imply_a_cadence(self) -> None:
        from danos_forecast.kronos import _future_timestamps

        with pytest.raises(ForecastError, match="two bars"):
            _future_timestamps(candles(n=1), 3)


class TestBenchmark:
    async def test_fast_model_fits_the_cadence(self) -> None:
        r = await run_benchmark(
            FakeForecaster(),
            sample_candles=candles(),
            universe_size=20,
            cadence_seconds=900,
            sample_count=30,
        )
        assert r.fits_cadence
        assert r.recommended_dial is None
        assert r.headroom_pct > 90

    async def test_slow_model_names_a_dial(self) -> None:
        class Slow(FakeForecaster):
            name = "slow"

            async def forecast(self, symbol, candles, *, horizon_bars, sample_count):  # type: ignore[no-untyped-def]
                import asyncio

                await asyncio.sleep(0.05)
                return await super().forecast(
                    symbol, candles, horizon_bars=horizon_bars, sample_count=sample_count
                )

        r = await run_benchmark(
            Slow(),
            sample_candles=candles(),
            universe_size=200,
            cadence_seconds=1,
            sample_count=30,
        )
        assert not r.fits_cadence
        assert r.recommended_dial is not None
        assert "TURN THIS DIAL FIRST" in r.summary()

    def test_sample_count_is_NEVER_the_first_suggestion(self) -> None:
        """Dispersion drives stop, target and size. Cutting it first gives a
        point estimate wearing a probabilistic costume."""
        dial = recommend_dial(fits=False, universe_size=40, cadence_seconds=900)
        assert dial is not Dial.REDUCE_SAMPLE_COUNT
        assert dial is Dial.NARROW_UNIVERSE

    def test_dials_are_offered_in_order(self) -> None:
        tried: set[Dial] = set()
        seen: list[Dial] = []
        for _ in range(5):
            d = recommend_dial(
                fits=False, universe_size=40, cadence_seconds=900, already_tried=tried
            )
            assert d is not None
            seen.append(d)
            tried.add(d)
        assert seen == [
            Dial.NARROW_UNIVERSE,
            Dial.LENGTHEN_CADENCE,
            Dial.TIER_UNIVERSE,
            Dial.SMALLER_MODEL,
            Dial.REDUCE_SAMPLE_COUNT,
        ]

    def test_a_single_symbol_cannot_be_narrowed_further(self) -> None:
        assert recommend_dial(fits=False, universe_size=1, cadence_seconds=900) is (
            Dial.LENGTHEN_CADENCE
        )

    def test_cadence_is_not_stretched_past_an_hour(self) -> None:
        """Beyond an hour it stops being a trading system."""
        d = recommend_dial(
            fits=False,
            universe_size=1,
            cadence_seconds=3600,
            already_tried={Dial.NARROW_UNIVERSE},
        )
        assert d is not Dial.LENGTHEN_CADENCE

    def test_fitting_needs_no_dial(self) -> None:
        assert recommend_dial(fits=True, universe_size=40, cadence_seconds=900) is None

    async def test_rejects_incoherent_configuration(self) -> None:
        with pytest.raises(ValueError, match="cadence_seconds"):
            await run_benchmark(
                FakeForecaster(),
                sample_candles=candles(),
                universe_size=10,
                cadence_seconds=0,
                sample_count=30,
            )
        with pytest.raises(ValueError, match="universe_size"):
            await run_benchmark(
                FakeForecaster(),
                sample_candles=candles(),
                universe_size=0,
                cadence_seconds=900,
                sample_count=30,
            )
