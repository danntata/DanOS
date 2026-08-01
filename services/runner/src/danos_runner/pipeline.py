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
from dataclasses import dataclass, field
from datetime import UTC, datetime
from decimal import Decimal

from danos_contracts import ConsensusOutcome
from danos_contracts.events import ConsensusScore, KronosForecast
from danos_data.providers import ProviderError, infer_asset_class
from danos_data.service import DataService
from danos_decision import RankingPolicy, TokenGovernor, run_cycle
from danos_decision.council import Council
from danos_desk import DeskService

from danos_runner.forecast_client import ForecastClient, ForecastUnavailable

log = logging.getLogger("danos.runner.pipeline")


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
        forecasts: list[KronosForecast] = []
        for snap in data_cycle.snapshots:
            try:
                forecast = await self._forecaster.forecast(
                    snapshot_id=snap.snapshot_id,
                    symbol=snap.symbol,
                    timeframe=snap.timeframe,
                    horizon_bars=self._config.horizon_bars,
                    sample_count=self._config.sample_count,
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
        decision = await run_cycle(
            forecasts,
            policy=self._config.ranking,
            governor=self._governor,
            council=self._council,
            max_dispersion=self._config.max_dispersion,
        )
        result.consensus = len(decision.scores)
        result.notes.extend(decision.notes)

        # ── 4. desk ──────────────────────────────────────────────────────────
        by_symbol = {f.symbol: f for f in forecasts}
        for score in decision.scores:
            # Every score came from a forecast we just made, so the lookup
            # cannot miss. Indexing rather than .get() keeps it that way: a
            # silent `continue` here would drop a decision without a trace.
            await self._submit(score, by_symbol[score.symbol], forecast_started, result)

        return result

    async def _submit(
        self,
        score: ConsensusScore,
        forecast: KronosForecast,
        forecast_started: datetime,
        result: TickResult,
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
