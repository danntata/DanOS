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

⚠️  INTEGRATION POINT NOT YET VERIFIED AGAINST THE REPO ⚠️
`_predict_raw()` is the ONE place that touches Kronos's own API. I have not run
it against the real package, so its exact call signature must be checked against
github.com/shiyu-coder/Kronos before M1 is called done. Everything else in this
file - percentile reduction, dispersion, direction probability - operates on a
plain list of sampled paths and is already correct and tested.

It raises ForecastError rather than returning a plausible-looking zero if the
API does not match, so a mismatch fails loudly at startup instead of quietly
producing forecasts from nothing.
"""

from __future__ import annotations

import logging
import math
import statistics
import time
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
        """⚠️ THE ONE UNVERIFIED INTEGRATION POINT.

        Must be checked against github.com/shiyu-coder/Kronos before M1 is
        signed off. Everything downstream of it operates on a plain list of
        sampled paths and is already correct.

        Raises rather than returning a plausible zero, so a signature mismatch
        fails at startup instead of quietly producing forecasts from nothing.
        """
        self._ensure_loaded()
        msg = (
            "KronosForecaster._predict_raw is not yet verified against the upstream API. "
            "Wire it to KronosPredictor.predict(...) and confirm the returned shape is "
            "sample_count paths of horizon_bars closes. Until then the service must run "
            "with FakeForecaster or the replay harness."
        )
        raise ForecastError(msg)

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
