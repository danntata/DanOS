"""Startup self-benchmark.

WHY THIS EXISTS: the operator has no way to benchmark Kronos by hand. Rather
than shipping a guessed cadence and discovering the mismatch as a growing
consumer backlog three weeks later, the service measures ITSELF on every boot,
on the actual box, with the actual configuration.

    boot ──► time one batch across the configured universe
              │
              ├── projected scan time <= cadence  ──► OK, proceed
              │
              └── projected > cadence ──► DEGRADED + name the dial to turn

THE DIAL ORDER IS NOT NEGOTIABLE:

    1. narrow the universe      fewest symbols that actually matter
    2. lengthen the cadence     15m -> 30m. This is not an HFT system.
    3. tier the universe        core every cycle, tail every 4th
    4. smaller model            kronos-mini is already the floor

    NEVER FIRST: reduce sample_count.

Dispersion sets stop placement, target placement and position size. Collapsing
sample_count to make the numbers fit does not buy a cheaper forecast, it buys a
different and worse one. It is the tempting first move and it is the wrong one,
so the recommender will not suggest it while any other dial remains.
"""

from __future__ import annotations

import logging
import time
import tracemalloc
from dataclasses import dataclass
from enum import StrEnum

from danos_data.providers import Candle

from danos_forecast.forecaster import Forecaster

log = logging.getLogger("danos.forecast.benchmark")


class Dial(StrEnum):
    NARROW_UNIVERSE = "narrow_universe"
    LENGTHEN_CADENCE = "lengthen_cadence"
    TIER_UNIVERSE = "tier_universe"
    SMALLER_MODEL = "smaller_model"
    REDUCE_SAMPLE_COUNT = "reduce_sample_count"


# Ordered by preference. sample_count is LAST and only reachable when every
# other dial has been exhausted.
DIAL_ORDER: tuple[Dial, ...] = (
    Dial.NARROW_UNIVERSE,
    Dial.LENGTHEN_CADENCE,
    Dial.TIER_UNIVERSE,
    Dial.SMALLER_MODEL,
    Dial.REDUCE_SAMPLE_COUNT,
)

DIAL_ADVICE: dict[Dial, str] = {
    Dial.NARROW_UNIVERSE: "Drop symbols you do not actually trade. Fewest that matter.",
    Dial.LENGTHEN_CADENCE: "Raise DANOS_CADENCE_SECONDS. 15m -> 30m. This is not HFT.",
    Dial.TIER_UNIVERSE: "Scan core symbols every cycle, the tail every 4th.",
    Dial.SMALLER_MODEL: "kronos-mini is already the smallest open model.",
    Dial.REDUCE_SAMPLE_COUNT: (
        "LAST RESORT. Dispersion drives stop, target and size - cutting it "
        "gives a point estimate wearing a probabilistic costume."
    ),
}


@dataclass(frozen=True, slots=True)
class BenchmarkResult:
    model: str
    universe_size: int
    sample_count: int
    cadence_seconds: int

    batch_latency_ms: int
    per_symbol_ms: float
    projected_scan_seconds: float
    peak_rss_mb: int

    fits_cadence: bool
    headroom_pct: float
    recommended_dial: Dial | None
    advice: str | None

    def summary(self) -> str:
        verdict = "fits" if self.fits_cadence else "DOES NOT FIT"
        line = (
            f"{self.model}: {self.per_symbol_ms:.0f}ms/symbol x {self.universe_size} symbols "
            f"= {self.projected_scan_seconds:.1f}s per scan vs {self.cadence_seconds}s "
            f"cadence -> {verdict} ({self.headroom_pct:.0f}% headroom), "
            f"peak RSS {self.peak_rss_mb}MB"
        )
        if self.recommended_dial:
            line += f"\n  TURN THIS DIAL FIRST: {self.recommended_dial.value} - {self.advice}"
        return line


def recommend_dial(
    *, fits: bool, universe_size: int, cadence_seconds: int, already_tried: set[Dial] | None = None
) -> Dial | None:
    """Pick the first dial that has not been tried and could still help."""
    if fits:
        return None
    tried = already_tried or set()

    for dial in DIAL_ORDER:
        if dial in tried:
            continue
        # A one-symbol universe cannot be narrowed or tiered any further.
        if dial in (Dial.NARROW_UNIVERSE, Dial.TIER_UNIVERSE) and universe_size <= 1:
            continue
        # Beyond an hour, lengthening the cadence stops being a trading system.
        if dial is Dial.LENGTHEN_CADENCE and cadence_seconds >= 3600:
            continue
        return dial
    return Dial.REDUCE_SAMPLE_COUNT


async def run_benchmark(
    forecaster: Forecaster,
    *,
    sample_candles: list[Candle],
    universe_size: int,
    cadence_seconds: int,
    sample_count: int,
    horizon_bars: int = 12,
    probe_symbol: str = "BENCHMARK",
) -> BenchmarkResult:
    """Time ONE forecast, then project the full scan from it.

    One probe rather than the whole universe, on purpose: the benchmark runs on
    every boot and must not itself become a slow startup. Per-symbol cost is
    near-linear for a batched autoregressive model, so one measurement projects
    honestly - and the projection is checked against reality by the consumer-lag
    signal anyway.
    """
    if cadence_seconds <= 0:
        msg = "cadence_seconds must be positive"
        raise ValueError(msg)
    if universe_size <= 0:
        msg = "universe_size must be positive"
        raise ValueError(msg)

    tracemalloc.start()
    started = time.perf_counter()
    await forecaster.forecast(
        probe_symbol, sample_candles, horizon_bars=horizon_bars, sample_count=sample_count
    )
    elapsed_ms = (time.perf_counter() - started) * 1000.0
    _, peak_bytes = tracemalloc.get_traced_memory()
    tracemalloc.stop()

    projected = (elapsed_ms * universe_size) / 1000.0
    fits = projected <= cadence_seconds
    headroom = (1.0 - (projected / cadence_seconds)) * 100.0

    dial = recommend_dial(fits=fits, universe_size=universe_size, cadence_seconds=cadence_seconds)

    result = BenchmarkResult(
        model=forecaster.name,
        universe_size=universe_size,
        sample_count=sample_count,
        cadence_seconds=cadence_seconds,
        batch_latency_ms=int(elapsed_ms),
        per_symbol_ms=elapsed_ms,
        projected_scan_seconds=projected,
        peak_rss_mb=int(peak_bytes / 1_048_576),
        fits_cadence=fits,
        headroom_pct=headroom,
        recommended_dial=dial,
        advice=DIAL_ADVICE.get(dial) if dial else None,
    )

    log.info("startup benchmark: %s", result.summary())
    if not fits:
        log.warning(
            "forecast cannot keep up with the configured cadence; "
            "consumer lag will grow until a dial is turned"
        )
    return result
