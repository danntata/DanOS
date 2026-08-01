"""Forecast container entrypoint: the startup self-benchmark.

    load the model ──► time ONE real forecast ──► project the full scan
                                                        │
                          fits the cadence? ────────────┤
                                 │ yes                  │ no
                                 ▼                      ▼
                          report headroom      recommend the next DIAL
                          exit 0               exit 1

WHY THIS IS THE ENTRYPOINT AND NOT A SERVER: the forecast service's cycle is
driven by `ForecastService.run_cycle`, which a scheduler calls with the
snapshots the data service published. That wiring is not built yet, and shipping
a CMD that starts a web server which serves nothing would make a container that
reports healthy while doing no work - the exact failure this codebase keeps
refusing to build.

What IS worth running on every container start is the question "can this box
actually forecast the universe inside one cadence?", because the answer depends
on the hardware, and getting it wrong means the desk trades on stale numbers.
A non-zero exit here is a deployment that should not proceed.
"""

from __future__ import annotations

import asyncio
import logging
import os
import sys
from datetime import UTC, datetime, timedelta
from decimal import Decimal

from danos_data.providers import Candle

from danos_forecast.benchmark import recommend_dial, run_benchmark
from danos_forecast.forecaster import ForecastError
from danos_forecast.kronos import FakeForecaster, KronosForecaster

log = logging.getLogger("danos.forecast.main")


def _probe_candles(n: int = 500) -> list[Candle]:
    """A synthetic window of the size the real loop uses.

    Synthetic on purpose: the benchmark measures the MODEL's speed on this
    hardware, and that must not depend on a database being reachable or on
    whatever the market happened to do today.
    """
    base = datetime(2026, 1, 1, tzinfo=UTC)
    px, step = Decimal(3350), Decimal("0.5")
    return [
        Candle(
            ts=base + timedelta(minutes=5 * i),
            open=px + step * (i % 20),
            high=px + step * (i % 20) + 3,
            low=px + step * (i % 20) - 3,
            close=px + step * (i % 20),
            volume=Decimal(100),
        )
        for i in range(n)
    ]


async def main() -> int:
    logging.basicConfig(
        level=os.environ.get("DANOS_LOG_LEVEL", "INFO"),
        format="%(asctime)s %(levelname)s %(name)s: %(message)s",
    )

    universe_size = int(os.environ.get("DANOS_UNIVERSE_SIZE", "20"))
    cadence_seconds = int(os.environ.get("DANOS_CADENCE_SECONDS", "900"))
    sample_count = int(os.environ.get("DANOS_SAMPLE_COUNT", "30"))

    # DANOS_USE_FAKE_FORECASTER exists so the container can be smoke-tested on a
    # box with no model weights. It is NOT a fallback: if it is unset and the
    # model cannot load, we fail rather than quietly benchmarking a stub and
    # reporting excellent numbers.
    use_fake = os.environ.get("DANOS_USE_FAKE_FORECASTER") == "1"
    if use_fake:
        log.warning("DANOS_USE_FAKE_FORECASTER=1 - benchmarking the STUB, not Kronos")
        forecaster: FakeForecaster | KronosForecaster = FakeForecaster()
    else:
        forecaster = KronosForecaster(
            model_id=os.environ.get("DANOS_KRONOS_MODEL", "NeoQuasar/Kronos-mini"),
            device=os.environ.get("DANOS_KRONOS_DEVICE", "cpu"),
        )

    try:
        result = await run_benchmark(
            forecaster,
            sample_candles=_probe_candles(),
            universe_size=universe_size,
            cadence_seconds=cadence_seconds,
            sample_count=sample_count,
        )
    except ForecastError:
        log.exception("the model could not produce a single forecast; refusing to start")
        return 1

    log.info(
        "%s: %sms/symbol, %s symbols projects to %.1fs against a %ss cadence (peak %sMB)",
        result.model,
        round(result.per_symbol_ms),
        result.universe_size,
        result.projected_scan_seconds,
        result.cadence_seconds,
        result.peak_rss_mb,
    )

    if result.fits_cadence:
        log.info("fits the cadence with %.0f%% headroom", result.headroom_pct)
        return 0

    dial = recommend_dial(
        fits=result.fits_cadence,
        universe_size=result.universe_size,
        cadence_seconds=result.cadence_seconds,
    )
    log.error(
        "DOES NOT FIT the cadence: %.1fs of scanning per %ss cycle. Next dial: %s",
        result.projected_scan_seconds,
        result.cadence_seconds,
        dial.value if dial else "none left - the box is too small for this universe",
    )
    return 1


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))
