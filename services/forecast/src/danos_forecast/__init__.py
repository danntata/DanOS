"""DanOS forecast service.

Kronos gates and sizes; it never triggers a trade. Dispersion across sampled
paths sets stop placement, target placement and position size - which is why
sample_count is the last dial to cut, never the first.
"""

from __future__ import annotations

from danos_forecast.benchmark import BenchmarkResult, Dial, recommend_dial, run_benchmark
from danos_forecast.forecaster import Forecast, Forecaster, ForecastError
from danos_forecast.kronos import FakeForecaster, KronosForecaster
from danos_forecast.service import (
    CycleResult,
    ForecastService,
    ForecastSpec,
)

__version__ = "0.1.0"

__all__ = [
    "BenchmarkResult",
    "CycleResult",
    "Dial",
    "FakeForecaster",
    "Forecast",
    "ForecastError",
    "ForecastService",
    "ForecastSpec",
    "Forecaster",
    "KronosForecaster",
    "recommend_dial",
    "run_benchmark",
]
