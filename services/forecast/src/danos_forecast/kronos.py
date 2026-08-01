"""Kronos adapter, and a deterministic fake.

    FakeForecaster    pure Python, deterministic, no torch      <- tests, replay
    KronosForecaster  lazy-loads torch + the model at first use <- production

THE LAZY IMPORT IS STRUCTURAL, NOT AN OPTIMISATION. PyTorch is a ~2.5GB image
layer and roughly a gigabyte resident. Importing it at module scope would make
the Protocol, the benchmark, the service loop and every test require it. Loading
it inside `_ensure_loaded()` means the whole service is testable on a laptop
with no ML stack at all.

MODEL LOADED ONCE, AT STARTUP, NEVER PER REQUEST. Per-request loading is the
single most expensive mistake available here.

WHY WE CALL predict() N TIMES INSTEAD OF ONCE WITH sample_count=N:

Kronos's `predict(..., sample_count=k)` does NOT return k paths. Inside
`auto_regressive_inference` it reshapes to (batch, sample_count, seq, features)
and then does `np.mean(preds, axis=1)` - averaging the sample dimension away
before you ever see it. The call returns a single mean path.

Passing sample_count=30 and reading the result as a distribution would give a
dispersion of exactly zero, a direction probability of 1.0 or 0.0, and stops
placed at a percentile of one point. Every downstream consumer would keep
working and every number would be wrong - sizing would read a mean path as
perfect certainty. That is precisely the failure this codebase exists to make
impossible, so we sample by REPEATED CALLS at sample_count=1 and keep the paths.

The cost is real: N sequential forward passes rather than one batched pass.
That is the price of the dispersion actually existing, and it is why
REDUCE_SAMPLE_COUNT is the LAST dial in the benchmark's degradation order
rather than the first.
"""

from __future__ import annotations

import asyncio
import logging
import math
import statistics
import time
from datetime import datetime, timedelta
from decimal import Decimal
from typing import Any

from danos_data.providers import Candle

from danos_forecast.forecaster import Forecast, ForecastError

log = logging.getLogger("danos.forecast.kronos")

DEFAULT_MODEL = "NeoQuasar/Kronos-mini"
DEFAULT_TOKENIZER = "NeoQuasar/Kronos-Tokenizer-base"
# kronos-mini is 4.1M params with a 2048 context - smaller than -small AND four
# times the context window, which on 5-minute bars is ~7 days of history.
DEFAULT_MAX_CONTEXT = 2048


def _reduce_paths(
    symbol: str,
    model: str,
    paths: list[list[float]],
    *,
    last_close: Decimal,
    horizon_bars: int,
    sample_count: int,
    latency_ms: int,
) -> Forecast:
    """Turn sampled price paths into the distribution the pipeline consumes.

    Pure and fully tested. Whatever produces the paths - the real model, the
    fake, or a future replacement - this reduction is the same.
    """
    if not paths:
        msg = f"{symbol}: sampler returned no paths"
        raise ForecastError(msg)

    terminals = sorted(p[-1] for p in paths)
    lows = sorted(min(p) for p in paths)
    highs = sorted(max(p) for p in paths)

    def pct(values: list[float], q: float) -> float:
        if len(values) == 1:
            return values[0]
        idx = min(len(values) - 1, max(0, int(round(q * (len(values) - 1)))))
        return values[idx]

    p50 = pct(terminals, 0.50)
    base = float(last_close)

    up = sum(1 for t in terminals if t > base)
    direction_prob_up = up / len(terminals)

    expected_move_pct = ((p50 - base) / base) * 100.0 if base else 0.0

    # Dispersion as coefficient of variation: spread relative to level, so it is
    # comparable between XAUUSD at 3350 and EURUSD at 1.08.
    stdev = statistics.pstdev(terminals) if len(terminals) > 1 else 0.0
    mean = statistics.fmean(terminals)
    dispersion = (stdev / abs(mean)) if mean else 0.0
    if math.isnan(dispersion) or math.isinf(dispersion):
        dispersion = 0.0

    return Forecast(
        symbol=symbol,
        model=model,
        horizon_bars=horizon_bars,
        sample_count=sample_count,
        p10=Decimal(str(round(pct(terminals, 0.10), 8))),
        p50=Decimal(str(round(p50, 8))),
        p90=Decimal(str(round(pct(terminals, 0.90), 8))),
        low_p05=Decimal(str(round(pct(lows, 0.05), 8))),
        high_p95=Decimal(str(round(pct(highs, 0.95), 8))),
        direction_prob_up=direction_prob_up,
        expected_move_pct=expected_move_pct,
        dispersion=dispersion,
        latency_ms=latency_ms,
    )


class FakeForecaster:
    """Deterministic sampler. No torch, no network, no randomness.

    Drives every unit test and the replay harness. Paths are a fixed fan around
    the last close, scaled by `drift` and `spread`, so a test can dial in an
    exact dispersion and assert the sizing maths rather than hoping.
    """

    name = "fake"

    def __init__(self, *, drift: float = 0.0, spread: float = 0.002) -> None:
        self.drift = drift
        self.spread = spread
        self.calls: list[tuple[str, int, int]] = []
        self.fail_with: Exception | None = None
        self.is_ready = True

    async def ready(self) -> bool:
        return self.is_ready

    async def warm(self) -> None:
        """Nothing to load. Present so the composition root has ONE code path
        and does not have to ask which forecaster it is holding."""
        return

    async def forecast(
        self, symbol: str, candles: list[Candle], *, horizon_bars: int, sample_count: int
    ) -> Forecast:
        self.calls.append((symbol, horizon_bars, sample_count))
        if self.fail_with is not None:
            raise self.fail_with
        if not candles:
            msg = f"{symbol}: no candles supplied"
            raise ForecastError(msg)

        base = float(candles[-1].close)
        paths: list[list[float]] = []
        for i in range(sample_count):
            # Deterministic fan: evenly spaced offsets, no RNG.
            offset = ((i / max(1, sample_count - 1)) - 0.5) * 2.0  # -1 .. +1
            end = base * (1.0 + self.drift + offset * self.spread)
            step = (end - base) / horizon_bars
            paths.append([base + step * (b + 1) for b in range(horizon_bars)])

        return _reduce_paths(
            symbol,
            self.name,
            paths,
            last_close=candles[-1].close,
            horizon_bars=horizon_bars,
            sample_count=sample_count,
            latency_ms=0,
        )


def _future_timestamps(window: list[Candle], horizon_bars: int) -> list[datetime]:
    """Extend the observed bar cadence forward by `horizon_bars`.

    The cadence is MEASURED from the last two bars rather than passed in,
    because a timeframe argument that disagrees with the actual data would
    label the forecast with a horizon it does not have.
    """
    if len(window) < 2:
        msg = "need at least two bars to infer the bar interval"
        raise ForecastError(msg)

    step = window[-1].ts - window[-2].ts
    if step <= timedelta(0):
        msg = f"bars are not in ascending time order (step {step})"
        raise ForecastError(msg)

    last = window[-1].ts
    return [last + step * (i + 1) for i in range(horizon_bars)]


def _assert_paths_differ(paths: list[list[float]]) -> None:
    """Refuse a 'distribution' whose paths are all identical.

    If upstream ever makes predict() deterministic - or someone 'optimises'
    this into one call with sample_count=N - every path collapses to the same
    numbers. Dispersion becomes 0.0, direction probability becomes exactly 1.0
    or 0.0, and the sizing logic reads a mean path as perfect certainty. Every
    downstream component keeps working and every number is wrong.

    This is the cheapest possible check for the most expensive possible bug.
    """
    if len(paths) < 2:
        return
    first = paths[0]
    if all(p == first for p in paths[1:]):
        msg = (
            f"Kronos returned {len(paths)} IDENTICAL paths. That is a point estimate "
            f"wearing a distribution's clothes: dispersion would be 0.0 and direction "
            f"probability exactly 1.0 or 0.0, so sizing would read a mean path as "
            f"certainty. Check that predict() is being called per-sample and that "
            f"sampling (T/top_p) is still enabled upstream."
        )
        raise ForecastError(msg)


class KronosForecaster:
    """The real thing. Loads torch and the model once, lazily."""

    name = "kronos-mini"

    def __init__(
        self,
        *,
        model_id: str = DEFAULT_MODEL,
        tokenizer_id: str = DEFAULT_TOKENIZER,
        device: str = "cpu",
        max_context: int = DEFAULT_MAX_CONTEXT,
    ) -> None:
        self._model_id = model_id
        self._tokenizer_id = tokenizer_id
        self._device = device
        self._max_context = max_context
        self._predictor: Any = None

    async def ready(self) -> bool:
        return self._predictor is not None

    async def warm(self) -> None:
        """Load the model NOW, off the event loop.

        THIS EXISTS TO BREAK A DEADLOCK. `ready()` is true only once
        `_ensure_loaded` has run, `_ensure_loaded` only ran on a forecast
        request, and compose will not route a request until /ready answers
        200. The container could therefore never become ready, and the log
        line below claimed "once, at startup" while nothing called it at
        startup - the comment described the intent and the code did not.

        `to_thread` because the load is a synchronous download plus a CPU-bound
        deserialise. Running it inline would block the event loop for minutes,
        so /health would time out too and the container would look dead rather
        than warming.
        """
        await asyncio.to_thread(self._ensure_loaded)

    def _ensure_loaded(self) -> None:
        """Load once. Never per request."""
        if self._predictor is not None:
            return
        try:
            # Imported HERE, not at module scope: everything above this line
            # must remain usable on a machine with no ML stack.
            from model import (  # type: ignore[import-not-found]
                Kronos,
                KronosPredictor,
                KronosTokenizer,
            )
        except ImportError as exc:  # pragma: no cover - needs the real package
            msg = (
                "Kronos package not importable. The forecast container installs it from "
                "github.com/shiyu-coder/Kronos with the CPU-only torch wheel. "
                f"Underlying error: {exc}"
            )
            raise ForecastError(msg) from exc

        log.info("loading %s on %s (once, at startup)", self._model_id, self._device)
        tokenizer = KronosTokenizer.from_pretrained(self._tokenizer_id)
        model = Kronos.from_pretrained(self._model_id)
        self._predictor = KronosPredictor(
            model, tokenizer, device=self._device, max_context=self._max_context
        )

    def _predict_raw(
        self, candles: list[Candle], horizon_bars: int, sample_count: int
    ) -> list[list[float]]:
        """Sample `sample_count` INDEPENDENT paths of `horizon_bars` closes.

        One predict() call per path, at sample_count=1. See the module docstring:
        upstream averages its own sample dimension away, so asking it for N
        samples returns one mean path wearing a distribution's clothes.

        Each call is stochastic (temperature + nucleus sampling), so repeated
        calls on identical input genuinely differ. That is the property the
        whole dispersion story rests on, and `_assert_paths_differ` checks it
        rather than assuming it.
        """
        self._ensure_loaded()

        try:
            import pandas as pd
        except ImportError as exc:  # pragma: no cover - needs the real package
            msg = "pandas is required by the Kronos adapter"
            raise ForecastError(msg) from exc

        window = candles[-self._max_context :]
        x_df = pd.DataFrame(
            {
                "open": [float(c.open) for c in window],
                "high": [float(c.high) for c in window],
                "low": [float(c.low) for c in window],
                "close": [float(c.close) for c in window],
                "volume": [float(c.volume) for c in window],
                # Upstream's own example carries an `amount` column. We do not
                # receive it, and turnover is close*volume by definition.
                "amount": [float(c.close) * float(c.volume) for c in window],
            }
        )
        x_timestamp = pd.Series([c.ts for c in window])
        y_timestamp = pd.Series(_future_timestamps(window, horizon_bars))

        paths: list[list[float]] = []
        for _ in range(sample_count):
            pred = self._predictor.predict(
                df=x_df,
                x_timestamp=x_timestamp,
                y_timestamp=y_timestamp,
                pred_len=horizon_bars,
                T=1.0,
                top_p=0.9,
                sample_count=1,
                verbose=False,
            )
            closes = [float(v) for v in pred["close"].tolist()]
            if len(closes) != horizon_bars:
                msg = (
                    f"Kronos returned {len(closes)} closes for a {horizon_bars}-bar "
                    f"horizon. The upstream API has changed shape; refusing to "
                    f"reduce a distribution we cannot read."
                )
                raise ForecastError(msg)
            paths.append(closes)

        _assert_paths_differ(paths)
        return paths

    async def forecast(
        self, symbol: str, candles: list[Candle], *, horizon_bars: int, sample_count: int
    ) -> Forecast:
        if not candles:
            msg = f"{symbol}: no candles supplied"
            raise ForecastError(msg)

        window = candles[-self._max_context :]
        started = time.perf_counter()
        paths = self._predict_raw(window, horizon_bars, sample_count)
        latency_ms = int((time.perf_counter() - started) * 1000)

        return _reduce_paths(
            symbol,
            self.name,
            paths,
            last_close=window[-1].close,
            horizon_bars=horizon_bars,
            sample_count=sample_count,
            latency_ms=latency_ms,
        )
