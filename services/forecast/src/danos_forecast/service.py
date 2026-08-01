"""The forecast loop.

    for each snapshot the data service published:

      snapshot bars unreadable? ──────► emit stale, continue. Never forecast
             │ ok                       from bars we could not load.
             ▼
      sample N paths (SEQUENTIAL calls - see kronos.py)
             │
             ├─ ForecastError ────────► emit stale, count it. Three in a row on
             │                          one symbol is FORECAST_STALENESS, which
             │                          is a DEMOTION trigger, not a log line.
             ▼
      publish forecast.kronos.v1 (snapshot_id + scalars; the paths stay here)

WHY THE PATHS DO NOT TRAVEL: a 30-path x 12-bar sample is 360 floats per symbol
per cycle. The bus carries the REDUCTION - percentiles, dispersion, direction
probability - because that is everything downstream actually consumes. Anything
that genuinely needs the paths can recompute them from the snapshot_id, which is
also the only way to get them reproducibly.

A FORECAST IS NEVER PARTIALLY PUBLISHED. If sampling fails halfway through the
universe, the symbols that succeeded are published and the ones that failed are
reported stale. A cycle that silently forecast 8 of 20 symbols and said nothing
would look identical to a quiet market.
"""

from __future__ import annotations

import logging
from collections.abc import Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime

from danos_contracts import Envelope, HealthState, new_trace
from danos_contracts.events import KronosForecast, MarketStale, SystemHealth
from danos_data.ports import SnapshotBus, SnapshotStore

from danos_forecast.forecaster import Forecaster, ForecastError

log = logging.getLogger("danos.forecast")

FORECAST_STREAM = "forecast.kronos.v1"
STALE_STREAM = "market.stale.v1"
HEALTH_STREAM = "system.health.v1"

PRODUCER = "forecast@0.1.0"

# Three consecutive failures on one symbol is the FORECAST_STALENESS demotion
# trigger. Same threshold as the data service, for the same reason: one failure
# is noise, three is a pattern the desk must act on.
STALENESS_THRESHOLD = 3


@dataclass(slots=True)
class ForecastSpec:
    """One symbol's forecasting parameters.

    `sample_count` is per-symbol rather than global because the cost of a
    forecast scales with it linearly (one model call per path) and not every
    instrument deserves the same spend.
    """

    symbol: str
    snapshot_id: str
    timeframe: str = "5m"
    horizon_bars: int = 12
    sample_count: int = 30
    # Inherited from whoever asked. None means nobody upstream had one - a
    # direct curl, a backfill - not "start a fresh chain here".
    trace_id: str | None = None

    def __post_init__(self) -> None:
        if self.horizon_bars <= 0:
            msg = f"{self.symbol}: horizon_bars must be positive"
            raise ValueError(msg)
        if self.sample_count < 2:
            # One path is not a distribution. Dispersion would be 0.0 and the
            # direction probability exactly 1.0 or 0.0 - a point estimate that
            # every downstream consumer would size as certainty.
            msg = f"{self.symbol}: sample_count must be at least 2 to have a distribution"
            raise ValueError(msg)


@dataclass(slots=True)
class CycleResult:
    forecast: int = 0
    published: int = 0
    stale: list[str] = field(default_factory=list)
    errors: list[str] = field(default_factory=list)

    @property
    def health(self) -> HealthState:
        if self.errors or self.stale:
            return HealthState.DEGRADED
        return HealthState.OK


class ForecastService:
    def __init__(
        self,
        *,
        forecaster: Forecaster,
        store: SnapshotStore,
        bus: SnapshotBus,
    ) -> None:
        self._forecaster = forecaster
        self._store = store
        self._bus = bus
        self._consecutive_failures: dict[str, int] = {}
        # When this symbol last produced a real forecast. Reported on staleness
        # so "broken for 20 seconds" and "broken since Tuesday" are
        # distinguishable at a glance.
        self._last_good: dict[str, datetime] = {}

    async def warm(self) -> None:
        """Load the model, so `forecaster_ready()` can become true.

        Delegated rather than reached into: the service owns the forecaster and
        the HTTP layer should not know which implementation it holds.
        """
        await self._forecaster.warm()

    async def forecaster_ready(self) -> bool:
        """Whether the model is loaded and a forecast would actually run.

        Distinct from "the process is up". Conflating them lets a container
        accept work it cannot do.
        """
        return await self._forecaster.ready()

    async def run_cycle(
        self, specs: Sequence[ForecastSpec], now: datetime | None = None
    ) -> CycleResult:
        ts = now or datetime.now(UTC)
        result = CycleResult()

        for spec in specs:
            await self._run_symbol(spec, ts, result)

        await self._emit_health(result.health, f"cycle: {result.published} forecast")
        return result

    async def forecast_one(
        self, spec: ForecastSpec, now: datetime | None = None
    ) -> KronosForecast | None:
        """One symbol. Returns the published event, or None if it went stale.

        The HTTP surface and the batch cycle go through the SAME path, so a
        forecast requested over HTTP is audited, counted toward the staleness
        streak, and published to the bus exactly like a scheduled one. A second
        code path here would be a second set of rules about when a forecast is
        trustworthy.
        """
        return await self._run_symbol(spec, now or datetime.now(UTC), CycleResult())

    async def _run_symbol(
        self, spec: ForecastSpec, ts: datetime, result: CycleResult
    ) -> KronosForecast | None:
        # INHERIT, never mint, when the caller supplied one. Minting here gave
        # the forecast a different trace id from the snapshot it was computed
        # from, so the two halves of one decision could not be joined - and
        # `danos trace` would show a forecast that came from nowhere.
        trace_id = spec.trace_id or new_trace()

        try:
            candles = await self._store.fetch_snapshot(spec.snapshot_id)
        except Exception as exc:  # noqa: BLE001 - a read failure must not forecast
            await self._handle_stale(
                spec, trace_id, f"snapshot {spec.snapshot_id} unreadable: {exc}", ts, result
            )
            return None

        if not candles:
            await self._handle_stale(
                spec, trace_id, f"snapshot {spec.snapshot_id} held no bars", ts, result
            )
            return None

        try:
            forecast = await self._forecaster.forecast(
                spec.symbol,
                candles,
                horizon_bars=spec.horizon_bars,
                sample_count=spec.sample_count,
            )
        except ForecastError as exc:
            # NOT swallowed into a neutral forecast. A missing forecast has to
            # surface as staleness, because a fabricated one would be sized and
            # traded exactly like a real one.
            await self._handle_stale(spec, trace_id, str(exc), ts, result)
            return None

        result.forecast += 1
        self._consecutive_failures.pop(spec.symbol, None)
        self._last_good[spec.symbol] = ts

        event = forecast.to_event(snapshot_id=spec.snapshot_id)
        await self._bus.publish(
            FORECAST_STREAM,
            Envelope.wrap(event, trace_id=trace_id, producer=PRODUCER),
        )
        result.published += 1
        return event

    async def _handle_stale(
        self,
        spec: ForecastSpec,
        trace_id: str,
        detail: str,
        ts: datetime,
        result: CycleResult,
    ) -> None:
        count = self._consecutive_failures.get(spec.symbol, 0) + 1
        self._consecutive_failures[spec.symbol] = count

        result.stale.append(spec.symbol)
        log.warning("%s: forecast failed (%s consecutive): %s", spec.symbol, count, detail)

        await self._bus.publish(
            STALE_STREAM,
            Envelope.wrap(
                MarketStale(
                    symbol=spec.symbol,
                    timeframe=spec.timeframe,
                    last_good_ts=self._last_good.get(spec.symbol, ts),
                    consecutive_failures=count,
                    reason=detail,
                ),
                trace_id=trace_id,
                producer=PRODUCER,
            ),
        )

        if count >= STALENESS_THRESHOLD:
            # The desk demotes on this. Logging it at warning alongside the
            # others would bury the one line that changes execution mode.
            log.error(
                "%s has failed %s consecutive forecasts - FORECAST_STALENESS demotion trigger",
                spec.symbol,
                count,
            )

    async def _emit_health(self, state: HealthState, detail: str) -> None:
        await self._bus.publish(
            HEALTH_STREAM,
            Envelope.wrap(
                SystemHealth(
                    service="forecast",
                    state=state,
                    detail=detail,
                    checked_at=datetime.now(UTC),
                ),
                trace_id=new_trace(),
                producer=PRODUCER,
            ),
        )
