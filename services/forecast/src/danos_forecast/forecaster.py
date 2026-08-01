"""Forecaster Protocol, and what a forecast is actually FOR.

Kronos GATES and SIZES. It never triggers a trade.

    500 bars ──► sample N price paths ──► a DISTRIBUTION, not a number
                                              │
                    ┌─────────────────────────┼─────────────────────────┐
                    ▼                         ▼                         ▼
             edge_score               stop / target              size multiplier
             (ranking: who              (percentiles of         (tight distribution
              earns a debate)            sampled extremes,       -> larger; wide
                                         not a fixed ATR)        -> smaller or none)

THE DISPERSION IS THE PRODUCT. A median path is the least interesting thing a
sampler produces. This is why `sample_count` must never be the first dial cut
for latency: dropping it does not give a cheaper forecast, it gives a different
and worse one - a point estimate wearing a probabilistic costume.

PyTorch is imported lazily inside the Kronos adapter, so this module, the
service, the benchmark and every test run without a 2.5GB dependency present.
"""

from __future__ import annotations

from dataclasses import dataclass
from decimal import Decimal
from typing import Protocol, runtime_checkable

from danos_contracts.events import KronosForecast
from danos_data.providers import Candle


class ForecastError(RuntimeError):
    """The model could not produce a forecast. Never swallowed - a missing
    forecast must surface as staleness, not as a silent zero."""


@dataclass(frozen=True, slots=True)
class Forecast:
    """One sampled distribution, reduced to what the pipeline needs."""

    symbol: str
    model: str
    horizon_bars: int
    sample_count: int

    p10: Decimal
    p50: Decimal
    p90: Decimal
    low_p05: Decimal
    high_p95: Decimal

    direction_prob_up: float
    expected_move_pct: float
    dispersion: float
    latency_ms: int
    regime: str | None = None

    @property
    def direction_confidence(self) -> float:
        """0.0 at a coin flip, 1.0 at certainty.

        Kept separate from direction_prob_up because 0.55 and 0.45 are equally
        weak signals in opposite directions, and a ranking key must treat them
        the same.
        """
        return abs(self.direction_prob_up - 0.5) * 2.0

    @property
    def edge_score(self) -> float:
        """The ranking key. ONLY the top N by this earn an LLM debate.

            |expected move| x direction confidence / (1 + dispersion)

        Bigger expected move is better; agreement across sampled paths is
        better; spread is worse.

        THIS IS A RANKING HEURISTIC, NOT A CALIBRATED PROBABILITY. It orders
        candidates against each other on one cycle. It does not claim that 0.6
        is twice as good as 0.3, and nothing downstream may treat it that way.
        A calibrated version needs realized outcomes, which is what the replay
        harness is for.
        """
        return abs(self.expected_move_pct) * self.direction_confidence / (1.0 + self.dispersion)

    def suggested_stop(self, *, long: bool) -> Decimal:
        """A percentile of the sampled extreme, not a fixed ATR multiple.

        A stop placed where the model rarely went is a stop the model's own
        uncertainty justifies - which is the entire argument for sampling.
        """
        return self.low_p05 if long else self.high_p95

    def suggested_target(self, *, long: bool) -> Decimal:
        return self.high_p95 if long else self.low_p05

    def to_event(self, *, snapshot_id: str) -> KronosForecast:
        """The bus form of this forecast.

        `edge_score` is COMPUTED here rather than carried as a field, so the
        published event and the local object can never disagree about which
        candidate ranks highest. `snapshot_id` is supplied by the caller because
        a forecast is always of a specific stored window - the pointer, not the
        bars, is what travels.
        """
        return KronosForecast(
            snapshot_id=snapshot_id,
            symbol=self.symbol,
            model=self.model,
            horizon_bars=self.horizon_bars,
            sample_count=self.sample_count,
            p10=self.p10,
            p50=self.p50,
            p90=self.p90,
            low_p05=self.low_p05,
            high_p95=self.high_p95,
            direction_prob_up=self.direction_prob_up,
            expected_move_pct=self.expected_move_pct,
            dispersion=self.dispersion,
            regime=self.regime,
            edge_score=self.edge_score,
            latency_ms=self.latency_ms,
        )

    def size_multiplier(self, *, max_dispersion: float) -> float:
        """Scale size by how predictable the market currently is. Never above 1.0.

        `max_dispersion` is supplied by the caller rather than baked in: what
        counts as "wide" differs between XAUUSD and EURUSD, and a constant here
        would be a fabricated universal.
        """
        if max_dispersion <= 0:
            msg = "max_dispersion must be positive"
            raise ValueError(msg)
        if self.dispersion >= max_dispersion:
            return 0.0
        return round(1.0 - (self.dispersion / max_dispersion), 4)


@runtime_checkable
class Forecaster(Protocol):
    name: str

    async def forecast(
        self, symbol: str, candles: list[Candle], *, horizon_bars: int, sample_count: int
    ) -> Forecast: ...  # pragma: no cover - protocol

    async def ready(self) -> bool: ...  # pragma: no cover - protocol

    async def warm(self) -> None:  # pragma: no cover - protocol
        """Load whatever `ready()` reports on, and return when it is loaded.

        ON THE PROTOCOL, not just the Kronos adapter, because the composition
        root must not have to ask which implementation it is holding. Without
        it, readiness was reachable only by serving a request - and compose
        will not route a request until readiness reports 200, so the container
        could never start at all.
        """
        ...
