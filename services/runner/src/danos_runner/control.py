"""The control plane: operator commands, applied by the desk.

A SEPARATE LOOP WITH A SEPARATE CLOCK, DELIBERATELY.

The obvious place to drain commands is inside the tick. It is also wrong twice
over. The scheduler skips `_run_one` entirely when the market is closed, so a
kill issued on a Saturday would sit unapplied until Monday - and even during
the week the tick cadence is 900 seconds, so a kill switch would take up to
fifteen minutes to bite. A kill switch you wait fifteen minutes for is not a
kill switch; it is a request.

So this loop polls on its own short cadence, runs whether or not the market is
open, and shares nothing with the trading loop but the DeskService it acts on.

WHAT IT WILL AND WILL NOT DO:

  Kill and demote are applied on arrival. No gate, no evidence check, no
  freshness requirement. A stale kill is still obeyed - the cost of an
  unnecessary kill is a flat book, and the cost of a refused one is not
  bounded by anything.

  Promote and rearm are RE-VALIDATED HERE, against evidence gathered now. The
  operator clicked a button on a page that was rendered at some earlier moment;
  between then and now the desk may have been demoted, killed, or started
  losing. The command carries the mode it was authorised for, and if the desk
  is no longer in that mode the command is refused rather than reinterpreted.

  Nothing in this module changes a mode directly. Every transition goes through
  DeskService, so the mode WAL and the promotion gate apply to an operator
  exactly as they apply to the system.
"""

from __future__ import annotations

import asyncio
import json
import logging
import math
import statistics
from collections.abc import Awaitable, Callable, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from decimal import Decimal
from typing import Any

from danos_contracts.control import ControlAction, ControlCommand, ControlDrain
from danos_contracts.enums import ExecutionMode
from danos_desk import DeskService
from danos_desk.promotion import (
    PromotionCriteria,
    PromotionEvidence,
    assess,
    confirm_promotion,
)

log = logging.getLogger("danos.runner.control")

# Fast enough that a human pressing KILL sees the book flatten while they are
# still looking at the page. Cheap: one indexed query against a partial index
# on a table that is empty almost all of the time.
DRAIN_SECONDS = 5.0

# The assessment is a rolling multi-day judgement. Recomputing it every five
# seconds would be several aggregate queries a minute to watch a number that
# changes on the scale of days.
ASSESS_SECONDS = 300.0


@dataclass(slots=True)
class ControlStats:
    claimed: int = 0
    applied: int = 0
    refused: int = 0
    assessments: int = 0
    last_error: str | None = None


class ControlLoop:
    """Drains operator commands and publishes the desk's own judgement."""

    def __init__(
        self,
        desk: DeskService,
        drain: ControlDrain,
        *,
        criteria: PromotionCriteria | None = None,
        drain_seconds: float = DRAIN_SECONDS,
        assess_seconds: float = ASSESS_SECONDS,
        sleeper: Callable[[float], Awaitable[None]] | None = None,
        clock: Callable[[], datetime] | None = None,
    ) -> None:
        self._desk = desk
        self._drain = drain
        # None, NOT PromotionCriteria(). `assess` reads None as "use the gate
        # for this transition" and anything else as an override. Defaulting to
        # a flat criteria object here would apply one gate to every step and
        # make the per-transition table in promotion.py dead code - the demo ->
        # micro_live gate would quietly become the paper gate.
        self._criteria = criteria
        self._drain_seconds = drain_seconds
        self._assess_seconds = assess_seconds
        self._sleep = sleeper or asyncio.sleep
        self._now = clock or (lambda: datetime.now(UTC))
        self.stats = ControlStats()
        self._stopping = asyncio.Event()
        self._last_assessed: datetime | None = None

    def request_stop(self) -> None:
        self._stopping.set()

    async def run(self, *, max_passes: int | None = None) -> ControlStats:
        """Loop until stopped. Bounded on PASSES, for the same reason the
        scheduler is: every path through the loop must make progress toward
        termination, including the paths that do no work."""
        passes = 0
        while not self._stopping.is_set():
            if max_passes is not None and passes >= max_passes:
                break
            passes += 1

            try:
                await self.drain_once()
                await self.maybe_assess()
            except Exception as exc:  # noqa: BLE001 - the control plane never dies
                # A control loop that exits on an exception is a kill switch
                # that stops working the first time the database hiccups.
                self.stats.last_error = f"{type(exc).__name__}: {exc}"
                log.exception("control loop pass failed")

            await self._interruptible_sleep(self._drain_seconds)
        return self.stats

    async def drain_once(self) -> None:
        for command in await self._drain.claim():
            self.stats.claimed += 1
            try:
                detail = await self._apply(command)
            except ControlRefusal as refusal:
                self.stats.refused += 1
                log.warning("control command %s REFUSED: %s", command.id, refusal)
                await self._complete(command, applied=False, detail=str(refusal))
            else:
                self.stats.applied += 1
                log.warning(
                    "control command %s applied: %s by %s (%s)",
                    command.id,
                    command.action.value,
                    command.requested_by,
                    command.reason,
                )
                await self._complete(command, applied=True, detail=detail)

    async def _complete(self, command: ControlCommand, *, applied: bool, detail: str) -> None:
        if command.id is None:  # pragma: no cover - the store always sets it
            return
        await self._drain.complete(command.id, applied=applied, detail=detail)

    async def _apply(self, command: ControlCommand) -> str:
        match command.action:
            case ControlAction.KILL:
                # Applied unconditionally, including when already killed. A
                # kill switch that reports "already off" to someone hammering
                # it during an incident is answering the wrong question.
                fills = await self._desk.kill(
                    f"operator {command.requested_by}: {command.reason}"
                )
                return f"flattened {len(fills)} position(s); mode is now shadow"

            case ControlAction.DEMOTE:
                before = self._desk.runtime.mode
                after = before.demote()
                if after is before:
                    return f"already at {before.value}, the floor"
                self._desk.runtime.mode = after
                self._desk._wal.write(after)  # noqa: SLF001 - the WAL is the desk's
                return f"{before.value} -> {after.value}"

            case ControlAction.REARM:
                if not self._desk.runtime.kill_switch_active:
                    raise ControlRefusal("the kill switch is not active; nothing to re-arm")
                self._desk.rearm(command.requested_by)
                return f"re-armed by {command.requested_by}; mode remains " + (
                    self._desk.runtime.mode.value
                )

            case ControlAction.PROMOTE:
                return await self._promote(command)

    async def _promote(self, command: ControlCommand) -> str:
        current = self._desk.runtime.mode

        # THE STALE-PAGE CHECK. The operator authorised a specific step. If the
        # desk moved since the page was rendered, "promote" now means something
        # they did not agree to.
        if command.target_mode is not None and command.target_mode == current:
            raise ControlRefusal(
                f"the desk is already at {current.value}; this request was "
                f"authorised as a promotion TO it, from a page that is now stale"
            )

        if self._desk.runtime.kill_switch_active:
            raise ControlRefusal("the desk is killed; re-arm before promoting")

        evidence = await self._drain.evidence(current)
        assessment = assess(evidence, self._criteria)

        if command.target_mode is not None and assessment.to_mode != command.target_mode:
            raise ControlRefusal(
                f"authorised for {current.value} -> {command.target_mode.value}, but the "
                f"desk is at {current.value} and the next step is "
                f"{assessment.to_mode.value if assessment.to_mode else 'none'}"
            )

        try:
            # confirm_promotion re-checks readiness and requires a named human.
            # Calling it rather than reading assessment.ready keeps ONE gate.
            promoted = confirm_promotion(
                assessment,
                confirmed_by=command.requested_by,
                acknowledged=command.acknowledged,
            )
        except Exception as exc:
            raise ControlRefusal(str(exc)) from exc

        self._desk.runtime.mode = promoted
        self._desk._wal.write(promoted)  # noqa: SLF001 - the WAL is the desk's
        return f"{current.value} -> {promoted.value}, confirmed by {command.requested_by}"

    async def maybe_assess(self) -> bool:
        """Publish the desk's own judgement, on its own slower cadence."""
        now = self._now()
        if (
            self._last_assessed is not None
            and (now - self._last_assessed).total_seconds() < self._assess_seconds
        ):
            return False
        self._last_assessed = now

        mode = self._desk.runtime.mode
        evidence = await self._drain.evidence(mode)
        assessment = assess(evidence, self._criteria)

        # The desk halts on EITHER switch, so the page must report either.
        by_file = self._desk.killfile.engaged()
        killed = self._desk.runtime.kill_switch_active or by_file
        reason = self._desk.killfile.reason() if by_file else None
        await self._drain.publish_assessment(
            mode=mode,
            to_mode=assessment.to_mode,
            # `ready` is derived HERE from the assessment, never passed in
            # separately - the table has a CHECK that ready implies no unmet
            # criteria, and two independently-computed fields is how that
            # constraint gets violated.
            ready=assessment.ready,
            summary=assessment.summary(),
            unmet=list(assessment.unmet),
            acks=list(assessment.acknowledgements),
            evidence=_evidence_json(evidence),
            # EITHER switch counts. A desk halted by the kill FILE that
            # renders "armed" on the admin page is the same lie as a
            # healthcheck reporting green on a dead terminal - and here it
            # would have an operator wondering why a live-looking desk has
            # taken no trades all day.
            killed=killed,
            kill_reason=reason,
        )
        self.stats.assessments += 1
        return True

    async def _interruptible_sleep(self, seconds: float) -> None:
        try:
            await asyncio.wait_for(self._stopping.wait(), timeout=seconds)
        except TimeoutError:
            await self._sleep(0)


class ControlRefusal(RuntimeError):  # noqa: N818 - a refusal, not an error
    """A risk-direction command that did not survive re-validation."""


# Below this many daily returns a standard deviation is not a measurement, it
# is an accident of which two days you happened to look at. The gate treats an
# unmeasured Sharpe as UNMET, so returning None here is strictly safer than
# returning a confident number computed from four days.
MIN_DAYS_FOR_SHARPE = 20

# Trading days per year, for annualising a daily Sharpe. 252 is the convention;
# FX is closer to 260 but the difference is under 2% and using the number
# everyone else uses makes the figure comparable to a published one.
TRADING_DAYS = 252


def _sharpe(daily_returns: Sequence[float] | None) -> float | None:
    """Annualised Sharpe from daily returns, or None if it cannot be computed.

    NONE, NEVER 0.0. A Sharpe of zero is a claim that the strategy has no
    edge; None is the absence of a claim, and the promotion gate treats a
    required-but-unmeasured criterion as unmet. Collapsing the two would let a
    desk with four days of history sail past a criterion meant to need thirty.
    """
    if daily_returns is None:
        return None
    values = [float(r) for r in daily_returns if r is not None]
    if len(values) < MIN_DAYS_FOR_SHARPE:
        return None

    mean = statistics.fmean(values)
    stdev = statistics.stdev(values)
    if stdev == 0:
        # Zero variance over twenty days means nothing moved - a flat account,
        # not an infinite Sharpe. Refusing to divide is the honest answer.
        return None
    return (mean / stdev) * math.sqrt(TRADING_DAYS)


def _evidence_json(evidence: PromotionEvidence) -> dict[str, Any]:
    return {
        "mode": evidence.mode.value,
        "days_observed": evidence.days_observed,
        "clean_days": evidence.clean_days,
        "trades": evidence.trades,
        # The volume shadow is judged on. Without it the operator reads "1
        # clean day of 7" and cannot see the criterion that actually gates the
        # step they are looking at.
        "signals": evidence.signals,
        # null, not 0.0. The gate treats a required-but-unmeasured criterion as
        # UNMET, and the page has to be able to say "not measured" rather than
        # render a confident zero next to a promote button.
        "sharpe": evidence.sharpe,
        "median_slippage_bps": evidence.median_slippage_bps,
        "demotions": evidence.demotions,
        "kill_switches": evidence.kill_switches,
        "staleness_events": evidence.staleness_events,
        # str, not float: this is money and it is going into a record an
        # operator will later compare against the broker statement.
        "net_pnl": str(evidence.net_pnl),
        "max_drawdown_pct": evidence.max_drawdown_pct,
    }


class PostgresControl:
    """Claim, complete, gather evidence, publish. All of it SELECT/UPDATE on
    tables the runner already owns."""

    def __init__(self, pool: Any) -> None:
        self._pool = pool

    async def claim(self) -> list[ControlCommand]:
        """UPDATE ... RETURNING, NOT select-then-update.

        Two runners against one database is a configuration mistake, not an
        impossibility - and the check-then-act version of this hands the same
        kill to both, which is harmless, and the same promotion to both, which
        is not.
        """
        rows = await self._pool.fetch(
            """
            UPDATE control_commands SET status = 'claimed', claimed_at = now()
            WHERE id IN (
                SELECT id FROM control_commands
                WHERE status = 'pending'
                ORDER BY requested_at
                FOR UPDATE SKIP LOCKED
                LIMIT 20
            )
            RETURNING id, action, requested_by, reason, target_mode,
                      acknowledged, requested_at
            """
        )
        out: list[ControlCommand] = []
        for r in rows:
            out.append(
                ControlCommand(
                    id=int(r["id"]),
                    action=ControlAction(r["action"]),
                    requested_by=str(r["requested_by"]),
                    reason=str(r["reason"]),
                    target_mode=ExecutionMode(r["target_mode"]) if r["target_mode"] else None,
                    acknowledged=tuple(r["acknowledged"] or ()),
                    requested_at=r["requested_at"],
                )
            )
        return out

    async def complete(self, command_id: int, *, applied: bool, detail: str) -> None:
        await self._pool.execute(
            "UPDATE control_commands SET status = $2, completed_at = now(), detail = $3 "
            "WHERE id = $1",
            command_id,
            "done" if applied else "refused",
            detail,
        )

    async def evidence(self, mode: ExecutionMode) -> PromotionEvidence:
        """Gather what actually happened AT THIS MODE.

        Every window starts at the moment the desk entered its current mode,
        not "the last 30 days". Counting a clean week that happened before the
        last demotion would let a desk promote on the strength of a period the
        demotion already judged.
        """
        since = await self._pool.fetchval(
            "SELECT max(ts) FROM mode_transitions WHERE to_mode = $1", mode.value
        )
        if since is None:
            # Never transitioned INTO this mode: the desk has been here since
            # it started. Use the earliest thing we know about rather than
            # now(), which would report zero days observed forever.
            since = await self._pool.fetchval("SELECT min(ts) FROM events")
        if since is None:
            since = datetime.now(UTC)

        row = await self._pool.fetchrow(
            """
            SELECT
              GREATEST(0, EXTRACT(EPOCH FROM (now() - $1)) / 86400)::int AS days_observed,
              (SELECT count(*) FROM fills WHERE ts >= $1 AND mode = $2)   AS trades,
              (SELECT count(*) FROM mode_transitions
                 WHERE ts >= $1 AND NOT promoted)                         AS demotions,
              (SELECT count(*) FROM events
                 WHERE ts >= $1 AND event = 'desk.kill.v1')               AS kill_switches,
              (SELECT count(*) FROM events
                 WHERE ts >= $1 AND event = 'market.stale.v1')            AS staleness,
              (SELECT count(DISTINCT date_trunc('day', ts)) FROM events
                 WHERE ts >= $1
                   AND event IN ('desk.kill.v1', 'market.stale.v1'))      AS dirty_days,
              (SELECT count(*) FROM events
                 WHERE ts >= $1 AND event = 'consensus.score.v1')          AS signals,
              COALESCE((SELECT max(drawdown_pct) FROM equity WHERE ts >= $1), 0.0) AS max_dd,
              COALESCE((SELECT last(balance, ts) - first(balance, ts)
                          FROM equity WHERE ts >= $1), 0) AS net_pnl,

              -- Median, NOT mean. One catastrophic fill drags a mean past the
              -- gate and describes a venue nobody actually traded with; the
              -- median says what a typical fill costs. `worst` is on the desk
              -- page for the tail.
              (SELECT percentile_cont(0.5) WITHIN GROUP (ORDER BY slippage_bps)
                 FROM fills WHERE ts >= $1 AND mode = $2)                   AS med_slip,

              -- Daily returns for the Sharpe. NULL when there are too few
              -- days to have a standard deviation at all - which the gate
              -- then reads as "not measured", not as "fine".
              (SELECT array_agg(r ORDER BY d) FROM (
                 SELECT date_trunc('day', ts) AS d,
                        (last(balance, ts) - first(balance, ts))
                          / NULLIF(first(balance, ts), 0) AS r
                 FROM equity WHERE ts >= $1 GROUP BY 1
               ) daily)                                                     AS daily_returns
            """,
            since,
            mode.value,
        )
        days = int(row["days_observed"])
        demotions = int(row["demotions"])
        # A demotion makes its day dirty too. Counted separately from the event
        # types above because a demotion is a mode_transitions row, not an event.
        dirty = int(row["dirty_days"]) + (1 if demotions else 0)
        return PromotionEvidence(
            mode=mode,
            days_observed=days,
            clean_days=max(0, days - dirty),
            trades=int(row["trades"]),
            signals=int(row["signals"]),
            demotions=demotions,
            kill_switches=int(row["kill_switches"]),
            staleness_events=int(row["staleness"]),
            net_pnl=Decimal(str(row["net_pnl"])),
            max_drawdown_pct=float(row["max_dd"]),
            # None all the way through when it could not be computed. The gate
            # treats a required-but-unmeasured criterion as UNMET, so a quiet
            # 0.0 here would be the difference between "we have no evidence"
            # and "the evidence is bad" - and only one of those is safe to
            # render next to a promote button.
            sharpe=_sharpe(row["daily_returns"]),
            median_slippage_bps=(
                None if row["med_slip"] is None else float(row["med_slip"])
            ),
        )

    async def publish_assessment(
        self,
        *,
        mode: ExecutionMode,
        to_mode: ExecutionMode | None,
        ready: bool,
        summary: str,
        unmet: list[str],
        acks: list[str],
        evidence: dict[str, Any],
        killed: bool,
        kill_reason: str | None = None,
    ) -> None:
        await self._pool.execute(
            "INSERT INTO desk_assessment "
            "(mode, to_mode, ready, summary, unmet, acks, evidence, killed, kill_reason) "
            "VALUES ($1, $2, $3, $4, $5::jsonb, $6::jsonb, $7::jsonb, $8, $9)",
            mode.value,
            to_mode.value if to_mode else None,
            ready,
            summary,
            json.dumps(unmet),
            json.dumps(acks),
            json.dumps(evidence),
            killed,
            kill_reason,
        )
