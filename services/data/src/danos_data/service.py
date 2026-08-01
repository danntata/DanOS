"""The fetch loop.

    for each symbol in the universe:

      market closed? ──────────────────► skip, sleep until open
             │ open
             ▼
      consumer lag >= max? ────────────► SHED the cycle, emit DEGRADED
             │ ok
             ▼
      fetch bars ── provider error ────► emit MarketStale, continue to next symbol
             │ ok                        (3 consecutive -> FORECAST_STALENESS)
             ▼
      write to Timescale ── error ─────► do NOT publish. A pointer to bars that
             │ ok                        were never stored is worse than no event.
             ▼
      publish market.snapshot.v1 (POINTER: snapshot_id + scalars, not the bars)

ORDER MATTERS. Write before publish, always. The bus carries an id; if the write
failed and we published anyway, every consumer would fetch a snapshot_id that
does not exist, and the failure would surface three services downstream instead
of here.
"""

from __future__ import annotations

import logging
from collections.abc import Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime

from danos_contracts import Envelope, HealthState, new_trace
from danos_contracts.events import MarketSnapshot, MarketStale, SystemHealth

from danos_data.backpressure import BackpressurePolicy, Decision
from danos_data.ports import SnapshotBus, SnapshotStore
from danos_data.providers import MarketData, ProviderError, infer_asset_class
from danos_data.sessions import current_session, is_market_open, seconds_until_open

log = logging.getLogger("danos.data")

SNAPSHOT_STREAM = "market.snapshot.v1"
STALE_STREAM = "market.stale.v1"
HEALTH_STREAM = "system.health.v1"

PRODUCER = "data@0.1.0"

# Three consecutive failures on a symbol is the FORECAST_STALENESS demotion
# trigger. Matches the PRD; not tuned, just the documented threshold.
STALENESS_THRESHOLD = 3


@dataclass(slots=True)
class SymbolSpec:
    symbol: str
    timeframe: str
    venue: str
    bar_count: int = 500


@dataclass(slots=True)
class CycleResult:
    fetched: int = 0
    published: int = 0
    stale: int = 0
    shed: bool = False
    market_closed: bool = False
    errors: list[str] = field(default_factory=list)

    # The snapshots this cycle actually published. Carried, not just counted,
    # because the next stage needs the POINTERS - and re-reading them off the
    # bus to learn what we just wrote would be a second source of truth about
    # our own cycle.
    snapshots: list[MarketSnapshot] = field(default_factory=list)

    # snapshot_id -> the trace this symbol's cycle was minted under.
    #
    # HANDED BACK RATHER THAN RE-DERIVED. The trace lives in the envelope, not
    # in MarketSnapshot, so without this the next stage cannot know it and mints
    # its own - which is exactly what every stage did. One decision produced
    # three unrelated trace ids and `danos trace` could never show a chain.
    traces: dict[str, str] = field(default_factory=dict)

    # Which symbols went stale, not just how many. A count tells the operator
    # something is wrong; the names tell them what.
    stale_symbols: list[str] = field(default_factory=list)

    @property
    def health(self) -> HealthState:
        if self.market_closed:
            return HealthState.OK  # a closed market is not a fault
        if self.shed or self.stale:
            return HealthState.DEGRADED
        return HealthState.OK


class DataService:
    def __init__(
        self,
        *,
        provider: MarketData,
        store: SnapshotStore,
        bus: SnapshotBus,
        universe: Sequence[SymbolSpec],
        policy: BackpressurePolicy | None = None,
        respect_sessions: bool = True,
    ) -> None:
        self._provider = provider
        self._store = store
        self._bus = bus
        self._universe = list(universe)
        self._policy = policy or BackpressurePolicy()
        self._consecutive_failures: dict[str, int] = {}
        # ITS OWN CHECK, not the scheduler's. The scheduler skips the tick when
        # the market is closed and this refuses again one layer down - which is
        # defence in depth on a normal day, and on a Saturday means turning off
        # the scheduler's check alone gets you a cycle that is abandoned here
        # instead. Both have to be off to dry-run the pipeline.
        self._respect_sessions = respect_sessions

    async def run_cycle(self, now: datetime | None = None) -> CycleResult:
        ts = now or datetime.now(UTC)
        result = CycleResult()

        if self._respect_sessions and not is_market_open(ts):
            result.market_closed = True
            log.info(
                "market closed (%s); next open in %ss",
                current_session(ts).value,
                seconds_until_open(ts),
            )
            return result

        lag = self._policy.evaluate(SNAPSHOT_STREAM, await self._bus.group_lags(SNAPSHOT_STREAM))
        if lag.decision is Decision.SKIP:
            result.shed = True
            log.warning(
                "shedding cycle: consumer %r is %s events behind on %s",
                lag.worst_group,
                lag.max_lag,
                lag.stream,
            )
            await self._emit_health(
                HealthState.DEGRADED,
                f"cycle shed; {lag.worst_group} lag={lag.max_lag}",
                consumer_lag=lag.max_lag,
            )
            return result

        if lag.decision is Decision.PUBLISH_DEGRADED:
            log.warning("consumer %r lag=%s (degraded)", lag.worst_group, lag.max_lag)

        for spec in self._universe:
            await self._run_symbol(spec, ts, result)

        await self._emit_health(result.health, f"cycle: {result.published} published")
        return result

    async def _run_symbol(self, spec: SymbolSpec, ts: datetime, result: CycleResult) -> None:
        # THE ONE PLACE A DECISION'S TRACE IS BORN. Every stage downstream
        # inherits it; none of them mint their own.
        trace_id = new_trace()

        try:
            asset_class = infer_asset_class(spec.symbol)
        except ProviderError as exc:
            # An unclassifiable instrument never enters the pipeline. This is
            # where crypto is refused, and it is refused loudly.
            result.errors.append(str(exc))
            log.error("refusing %s: %s", spec.symbol, exc)
            return

        try:
            candles = await self._provider.fetch_bars(spec.symbol, spec.timeframe, spec.bar_count)
        except ProviderError as exc:
            await self._handle_stale(spec, trace_id, str(exc), result)
            return

        if not candles:
            await self._handle_stale(spec, trace_id, "provider returned no bars", result)
            return

        result.fetched += 1
        self._consecutive_failures.pop(spec.symbol, None)

        try:
            snapshot_id = await self._store.write_candles(
                symbol=spec.symbol,
                venue=spec.venue,
                timeframe=spec.timeframe,
                candles=candles,
            )
        except Exception as exc:  # noqa: BLE001 - a write failure must not publish
            # Publishing a pointer to bars that were never stored would surface
            # the failure three services downstream instead of here.
            result.errors.append(f"{spec.symbol}: store write failed: {exc}")
            log.exception("store write failed for %s; NOT publishing", spec.symbol)
            return

        snapshot = MarketSnapshot(
            snapshot_id=snapshot_id,
            symbol=spec.symbol,
            asset_class=asset_class,
            venue=spec.venue,
            timeframe=spec.timeframe,
            bar_count=len(candles),
            first_bar_ts=candles[0].ts,
            last_bar_ts=candles[-1].ts,
            last_close=candles[-1].close,
            session_open=True,
        )
        await self._bus.publish(
            SNAPSHOT_STREAM,
            Envelope.wrap(snapshot, trace_id=trace_id, producer=PRODUCER),
        )
        result.published += 1
        result.snapshots.append(snapshot)
        result.traces[snapshot.snapshot_id] = trace_id

    async def _handle_stale(
        self, spec: SymbolSpec, trace_id: str, reason: str, result: CycleResult
    ) -> None:
        count = self._consecutive_failures.get(spec.symbol, 0) + 1
        self._consecutive_failures[spec.symbol] = count
        result.stale += 1
        result.stale_symbols.append(spec.symbol)
        result.errors.append(f"{spec.symbol}: {reason}")

        log.warning(
            "%s stale (%s consecutive): %s%s",
            spec.symbol,
            count,
            reason,
            "  <- FORECAST_STALENESS threshold" if count >= STALENESS_THRESHOLD else "",
        )

        stale = MarketStale(
            symbol=spec.symbol,
            timeframe=spec.timeframe,
            last_good_ts=datetime.now(UTC),
            consecutive_failures=count,
            reason=reason,
        )
        await self._bus.publish(
            STALE_STREAM, Envelope.wrap(stale, trace_id=trace_id, producer=PRODUCER)
        )

    async def _emit_health(
        self, state: HealthState, detail: str, consumer_lag: int | None = None
    ) -> None:
        health = SystemHealth(
            service="data",
            state=state,
            detail=detail,
            consumer_lag=consumer_lag,
            checked_at=datetime.now(UTC),
        )
        await self._bus.publish(
            HEALTH_STREAM, Envelope.wrap(health, trace_id=new_trace(), producer=PRODUCER)
        )

    def consecutive_failures(self, symbol: str) -> int:
        return self._consecutive_failures.get(symbol, 0)
