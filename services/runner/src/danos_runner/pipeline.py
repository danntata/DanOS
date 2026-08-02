"""One tick, end to end. This is the thing that was missing.

Every service below was already built, tested, and callable - and nothing
called them. The parts composed in tests and nowhere else. This module is the
caller.

    tick
     │
     ├─ 1. data.run_cycle()          fetch bars, WRITE, then publish snapshots
     │        │
     │        └─ nothing fetched? stop. There is nothing to forecast, and
     │           forecasting a stale window would produce a confident number
     │           about yesterday.
     │
     ├─ 2. for each snapshot: forecaster.forecast(snapshot_id)
     │        │
     │        └─ over HTTP to the container that owns torch. A symbol that
     │           fails is STALE, not absent: it keeps its place in the cycle
     │           and the desk hears about it.
     │
     ├─ 3. decision.run_cycle(forecasts)
     │        │
     │        └─ ranker -> governor -> council -> consensus. Produces a score
     │           for EVERY forecast, including the ones that never earned a
     │           debate.
     │
     └─ 4. for each consensus: desk.handle(...)
              │
              └─ L3 mandate, then broker, or a RECORDED refusal.

ORDER IS THE POINT, AND IT IS SEQUENTIAL ON PURPOSE. Running stages
concurrently would let a consensus reach the desk built on a forecast whose
snapshot write had not landed. The whole system's audit story depends on each
stage's evidence existing before the next stage acts on it, and a tick that
takes two seconds longer costs nothing against a 15-minute cadence.

A STAGE THAT FAILS ENDS THE TICK, IT DOES NOT SKIP AHEAD. If forecasting is
broken, the correct behaviour is no decisions - not decisions made without
forecasts. Every abandonment is reported, because a tick that quietly did
one-quarter of its work looks exactly like a quiet market.
"""

from __future__ import annotations

import logging
from collections.abc import Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime
from decimal import Decimal
from typing import Any

from danos_contracts import ConsensusOutcome, Envelope
from danos_contracts.events import (
    ConsensusScore,
    DebateVerdict,
    KronosForecast,
    MarketContext,
)
from danos_data.ports import SnapshotBus
from danos_data.providers import ProviderError, infer_asset_class
from danos_data.service import DataService
from danos_decision import RankingPolicy, TokenGovernor, run_cycle
from danos_decision.council import Council
from danos_desk import DeskService

from danos_runner.forecast_client import ForecastClient, ForecastUnavailable

log = logging.getLogger("danos.runner.pipeline")

PRODUCER = "runner@0.1.0"


@dataclass(frozen=True, slots=True)
class PipelineConfig:
    max_dispersion: float
    ranking: RankingPolicy
    horizon_bars: int = 12
    sample_count: int = 30

    def __post_init__(self) -> None:
        if self.max_dispersion <= 0:
            msg = "max_dispersion must be positive"
            raise ValueError(msg)


@dataclass(slots=True)
class TickResult:
    started_at: datetime
    snapshots: int = 0
    forecasts: int = 0
    consensus: int = 0
    traded: int = 0
    refused: int = 0
    stale_symbols: list[str] = field(default_factory=list)
    notes: list[str] = field(default_factory=list)
    abandoned_at: str | None = None

    @property
    def completed(self) -> bool:
        return self.abandoned_at is None

    def summary(self) -> str:
        if self.abandoned_at is not None:
            return f"tick ABANDONED at {self.abandoned_at}: {'; '.join(self.notes) or 'no detail'}"
        return (
            f"tick ok: {self.snapshots} snapshots -> {self.forecasts} forecasts -> "
            f"{self.consensus} consensus -> {self.traded} traded, {self.refused} refused"
        )


class Pipeline:
    """Stages wired together. Owns no schedule - see scheduler.py."""

    def __init__(
        self,
        *,
        data: DataService,
        forecaster: ForecastClient,
        desk: DeskService,
        broker: object,
        governor: TokenGovernor,
        council: Council | None,
        config: PipelineConfig,
        bus: SnapshotBus,
        debates: Any = None,
        context_source: Any = None,
    ) -> None:
        self._data = data
        self._forecaster = forecaster
        self._desk = desk
        # The object that knows how long the venue has been silent. Passed in
        # rather than read off the desk: DeskService keeps its broker private,
        # and the runner builds the broker first anyway.
        self._broker = broker
        self._governor = governor
        self._council = council
        self._config = config
        # The decision stage publishes its own event. Not optional: see
        # _publish_scores for what its absence cost.
        self._bus = bus
        # Optional: the replay harness and the tests have no database. The
        # RUNNER always supplies one - a debate that is not written is a trace
        # screen that cannot explain the decision.
        self._debates = debates
        # The council's SECOND epistemology. Optional here because the replay
        # harness and the tests have none - and when it is absent the desk
        # still trades on bars, it just cannot veto on a divergence it has no
        # basis for. See consensus.classify.
        self._context_source = context_source

    async def tick(self, now: datetime | None = None) -> TickResult:
        ts = now or datetime.now(UTC)
        result = TickResult(started_at=ts)

        # ── 1. data ──────────────────────────────────────────────────────────
        data_cycle = await self._data.run_cycle(ts)
        result.snapshots = data_cycle.published
        result.stale_symbols.extend(data_cycle.stale_symbols)
        result.notes.extend(data_cycle.errors)

        if data_cycle.market_closed:
            result.abandoned_at = "data"
            result.notes.append("market closed")
            return result

        if data_cycle.shed:
            # Backpressure already decided this cycle should not run. Forecasting
            # anyway would deepen the exact backlog the shed exists to relieve.
            result.abandoned_at = "data"
            result.notes.append("cycle shed for consumer lag")
            return result

        if result.snapshots == 0:
            result.abandoned_at = "data"
            result.notes.append("no snapshots published; nothing to forecast")
            return result

        # ── 2. forecast ──────────────────────────────────────────────────────
        # WALL CLOCK, not `ts`. `ts` is the tick's NOMINAL time and may be
        # historical (a replay, a test, a backtest). Measuring forecast age
        # against a nominal timestamp makes every order in a replay look weeks
        # stale and get refused, while in production the two agree closely
        # enough that the mistake never shows up. Age is a real-time question.
        forecast_started = datetime.now(UTC)
        # snapshot_id -> trace, from the stage that minted it. Keyed by symbol
        # below so the decision stage can find it again after ranking has
        # reordered and dropped candidates.
        traces = data_cycle.traces
        trace_by_symbol = {s.symbol: traces[s.snapshot_id] for s in data_cycle.snapshots}
        forecasts: list[KronosForecast] = []
        for snap in data_cycle.snapshots:
            try:
                forecast = await self._forecaster.forecast(
                    snapshot_id=snap.snapshot_id,
                    symbol=snap.symbol,
                    timeframe=snap.timeframe,
                    horizon_bars=self._config.horizon_bars,
                    sample_count=self._config.sample_count,
                    # The snapshot's own trace, carried forward. Every stage
                    # used to mint its own, so one decision produced three
                    # unrelated ids and no chain could be reconstructed.
                    trace_id=traces[snap.snapshot_id],
                )
            except ForecastUnavailable as exc:
                # One symbol failing is staleness, not a dead tick. The forecast
                # service has already published the stale event; we record it so
                # the tick summary cannot look clean.
                result.stale_symbols.append(snap.symbol)
                result.notes.append(f"{snap.symbol}: {exc}")
                log.warning("forecast unavailable for %s: %s", snap.symbol, exc)
                continue
            forecasts.append(forecast)

        result.forecasts = len(forecasts)
        if not forecasts:
            # EVERY symbol failed. That is a broken forecaster, not a quiet
            # market, and running the decision stage on an empty list would
            # produce a serene "0 decisions" that looks identical to calm.
            result.abandoned_at = "forecast"
            result.notes.append("no symbol produced a forecast this tick")
            return result

        # ── 3. decision ──────────────────────────────────────────────────────
        contexts = await self._contexts([f.symbol for f in forecasts], result)
        decision = await run_cycle(
            forecasts,
            policy=self._config.ranking,
            governor=self._governor,
            council=self._council,
            max_dispersion=self._config.max_dispersion,
            contexts=contexts,
        )
        result.consensus = len(decision.scores)
        result.notes.extend(decision.notes)
        # The debate BEFORE the decision it produced, so a trace reads in the
        # order things happened.
        await self._publish_verdicts(decision.verdicts, trace_by_symbol)
        await self._publish_scores(decision.scores, trace_by_symbol)

        # ── 4. desk ──────────────────────────────────────────────────────────
        by_symbol = {f.symbol: f for f in forecasts}
        for score in decision.scores:
            # Every score came from a forecast we just made, so the lookup
            # cannot miss. Indexing rather than .get() keeps it that way: a
            # silent `continue` here would drop a decision without a trace.
            await self._submit(
                score,
                by_symbol[score.symbol],
                forecast_started,
                result,
                trace_by_symbol[score.symbol],
            )

        return result

    async def _contexts(
        self, symbols: Sequence[str], result: TickResult
    ) -> dict[str, MarketContext]:
        """News and macro per symbol, or nothing.

        FETCHED PER TICK, NOT CACHED. A headline that mattered an hour ago is
        the thing a council most confidently misreads, and the whole point of
        the context is that it is a view of NOW that Kronos does not have.

        A failure here degrades the tick, it does not end it: the quantitative
        half is untouched, so the desk keeps trading on bars. What it loses is
        the ability to veto on divergence, and the note says so rather than
        leaving an operator to infer it from a quieter-than-usual day.
        """
        if self._context_source is None:
            return {}

        out: dict[str, MarketContext] = {}
        for symbol in symbols:
            try:
                out[symbol] = await self._context_source.context(symbol)
            except Exception as exc:  # noqa: BLE001 - a news outage is not a dead tick
                result.notes.append(
                    f"{symbol}: no market context ({type(exc).__name__}); the council "
                    f"cannot veto on divergence this cycle"
                )
                log.warning("context unavailable for %s: %s", symbol, type(exc).__name__)
        return out

    async def _publish_verdicts(
        self, verdicts: dict[str, DebateVerdict], trace_by_symbol: dict[str, str]
    ) -> None:
        """Record what the council actually argued.

        The verdict carries the per-agent votes and the council's reasoning,
        and it was built on every debate and dropped one line later -
        `consensus.build()` consumed it and nothing else ever saw it. The
        `debates` table has had readers since migration 001 and no writer.

        What that cost: the trace screen cannot show a debate stage, the
        council MCP surface returns "no transcript" for every id, and the one
        artefact explaining WHY a decision went the way it did existed for a
        microsecond and was discarded. The forecast and the consensus were both
        recorded; the argument between them was not.
        """
        for symbol, verdict in verdicts.items():
            trace = trace_by_symbol.get(symbol)
            if trace is None:  # pragma: no cover - a verdict implies a forecast
                continue
            await self._bus.publish(
                DebateVerdict.EVENT,
                Envelope.wrap(verdict, trace_id=trace, producer=PRODUCER),
            )
            if self._debates is None:
                continue
            try:
                await self._debates.record(
                    trace_id=trace,
                    symbol=symbol,
                    transcript={
                        "agent_votes": verdict.agent_votes,
                        "reasoning": verdict.transcript_ref,
                        "model": verdict.model,
                        "tokens_in": verdict.tokens_in,
                        "tokens_out": verdict.tokens_out,
                    },
                    verdict=verdict.stance.value if verdict.stance else None,
                    confidence=verdict.confidence,
                    cost_usd=verdict.cost_usd_actual,
                )
            except Exception:  # noqa: BLE001 - never break a tick over a record
                log.exception("failed to record the debate for %s (%s)", symbol, trace)

    async def _publish_scores(
        self, scores: Sequence[ConsensusScore], trace_by_symbol: dict[str, str]
    ) -> None:
        """Record every consensus, INCLUDING the vetoed ones.

        consensus.score.v1 was defined in contracts, read by the shadow
        promotion gate, read by the dashboard's decisions panel, and named in
        the desk's own header diagram - and written by nothing at all. Three
        consumers of an event no producer produced.

        What that cost, in order of how long it would have taken to notice:

          SHADOW COULD NEVER PROMOTE. Its gate is 100 signals, signals are
          counted as consensus.score.v1 rows, and the count was structurally
          zero. The desk would have sat in shadow forever with a page politely
          explaining it needed 100 more signals.

          THE DASHBOARD'S DECISIONS PANEL WAS PERMANENTLY EMPTY, which reads
          as "the system decided nothing" rather than "nobody wrote it down".

          THE AUDIT TRAIL HAD A HOLE EXACTLY WHERE THE DECISION LIVES. Bars in,
          forecast recorded, fill recorded - and the reasoning that connects
          them absent.

        Published HERE rather than in the desk because a DIVERGENCE veto never
        reaches the desk. That is the decision most worth having a record of,
        and _submit's own comment claimed it was "already recorded".
        """
        for score in scores:
            await self._bus.publish(
                ConsensusScore.EVENT,
                Envelope.wrap(
                    score,
                    # The trace this symbol's snapshot was minted under, so the
                    # decision joins the bars it was made from.
                    trace_id=trace_by_symbol[score.symbol],
                    producer=PRODUCER,
                ),
            )

    async def _submit(
        self,
        score: ConsensusScore,
        forecast: KronosForecast,
        forecast_started: datetime,
        result: TickResult,
        trace_id: str,
    ) -> None:
        # A vetoed consensus never reaches the desk. The divergence rule already
        # decided, and that decision is already recorded; re-submitting would
        # ask the mandate to re-refuse something settled one stage earlier.
        if score.outcome is ConsensusOutcome.DIVERGENCE:
            result.refused += 1
            return

        try:
            asset_class = infer_asset_class(score.symbol)
        except ProviderError as exc:
            # This is where a crypto pair or an unclassifiable instrument is
            # refused, and it is refused loudly rather than defaulted into an
            # asset class that happens to have permissive rules.
            result.notes.append(f"{score.symbol}: {exc}")
            result.refused += 1
            log.error("refusing %s: %s", score.symbol, exc)
            return

        outcome = await self._desk.handle(
            score,
            entry_price=Decimal(forecast.p50),
            dispersion=forecast.dispersion,
            asset_class=asset_class,
            forecast_age_seconds=(datetime.now(UTC) - forecast_started).total_seconds(),
            # Passed EXPLICITLY, not left to the default. The default is 0.0,
            # which reads as "the venue answered just now" - so a bridge that
            # had been silent for an hour still looked fresh, and
            # BRIDGE_STALENESS could never fire.
            bridge_staleness_seconds=_bridge_staleness(self._broker),
            # The same trace the bars, the forecast and the decision carry.
            # DeskService falls back to new_trace() when this is omitted, so
            # leaving it off did not fail - it just quietly started a fresh
            # chain at the last stage, where the fill is.
            trace_id=trace_id,
        )
        if outcome.traded:
            result.traded += 1
        else:
            result.refused += 1


def _bridge_staleness(source: object) -> float:
    """How long the venue has been silent, or 0.0 if it cannot say.

    ABSENT MUST READ AS FRESH. ReplayBroker has no staleness concept, and
    treating "cannot say" as "very stale" would demote the desk on every
    replay tick - turning a safety mechanism into a reason to distrust it.

    `inf` is likewise reported as 0.0. A bridge that has never answered is
    refused by connect(), which is a hard failure with a message; leaking inf
    into the demotion arithmetic would express the same fact as a number the
    thresholds cannot compare against sensibly.
    """
    value = getattr(source, "seconds_since_last_success", 0.0)
    try:
        seconds = float(value)
    except (TypeError, ValueError):
        return 0.0
    return 0.0 if seconds == float("inf") else seconds
