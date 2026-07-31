"""Kronos forecast events.

Kronos GATES and SIZES. It never triggers a trade (REV3 premise 1).

Dispersion across sampled paths is the product, not the median path:
  confidence   = fraction of paths reaching target before stop
  stop         = a percentile of the sampled low distribution
  target       = a percentile of the sampled high distribution
  size         = scaled by dispersion (tight -> larger, wide -> smaller or none)

Which is why sample_count must never be the first dial cut for latency. A point
estimate is not a cheaper forecast, it is a different and worse one.
"""

from __future__ import annotations

from decimal import Decimal
from typing import ClassVar

from pydantic import BaseModel, ConfigDict, Field


class KronosForecast(BaseModel):
    EVENT: ClassVar[str] = "forecast.kronos.v1"
    model_config = ConfigDict(frozen=True, extra="forbid")

    snapshot_id: str = Field(description="Which market.snapshot.v1 this forecast is of")
    symbol: str
    model: str = Field(description="e.g. 'kronos-mini'")

    horizon_bars: int = Field(gt=0)
    sample_count: int = Field(gt=0, description="Monte Carlo trajectories sampled")

    # Sampled close distribution at the horizon.
    p10: Decimal
    p50: Decimal
    p90: Decimal

    # Sampled extremes, used for stop and target placement.
    low_p05: Decimal
    high_p95: Decimal

    direction_prob_up: float = Field(ge=0.0, le=1.0)
    expected_move_pct: float
    dispersion: float = Field(ge=0.0, description="Normalised spread of sampled paths")
    regime: str | None = None

    edge_score: float = Field(
        ge=0.0,
        description="Ranking key. Combines expected move against dispersion. "
        "Only the top N by this score earn an LLM debate.",
    )

    latency_ms: int = Field(ge=0)


class ForecastBenchmark(BaseModel):
    """Startup self-benchmark.

    The operator has no way to benchmark Kronos by hand, so the service measures
    itself on every boot: one timed batch across the configured universe at the
    configured sample_count. If projected scan time exceeds the cadence it names
    the specific dial to turn, in the documented order.
    """

    EVENT: ClassVar[str] = "forecast.benchmark.v1"
    model_config = ConfigDict(frozen=True, extra="forbid")

    model: str
    universe_size: int = Field(gt=0)
    sample_count: int = Field(gt=0)

    batch_latency_ms: int = Field(ge=0)
    per_symbol_ms: float = Field(ge=0.0)
    projected_scan_seconds: float = Field(ge=0.0)
    cadence_seconds: int = Field(gt=0)

    peak_rss_mb: int = Field(ge=0)
    fits_cadence: bool

    recommended_dial: str | None = Field(
        default=None,
        description=(
            "Set when fits_cadence is False. Ordered: narrow_universe, "
            "lengthen_cadence, tier_universe, smaller_model. "
            "NEVER reduce_sample_count first - dispersion is the product."
        ),
    )
