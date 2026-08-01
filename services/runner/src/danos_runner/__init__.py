"""DanOS runner.

The caller that was missing. Every service below was built, tested and
composable; nothing drove them. This owns the tick.
"""

from __future__ import annotations

from danos_runner.backtest import (
    BacktestConfig,
    BacktestError,
    WindowedProvider,
    run_backtest,
)
from danos_runner.forecast_client import (
    ForecastClient,
    ForecastUnavailable,
    HttpForecastClient,
)
from danos_runner.metrics import BacktestReport, analyse
from danos_runner.pipeline import Pipeline, PipelineConfig, TickResult
from danos_runner.scheduler import Scheduler, SchedulerStats

__version__ = "0.1.0"

__all__ = [
    "BacktestConfig",
    "BacktestError",
    "BacktestReport",
    "ForecastClient",
    "ForecastUnavailable",
    "HttpForecastClient",
    "Pipeline",
    "PipelineConfig",
    "Scheduler",
    "SchedulerStats",
    "TickResult",
    "WindowedProvider",
    "analyse",
    "run_backtest",
]
