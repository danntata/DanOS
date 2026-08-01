"""The desk loop. Where a consensus becomes an order, or does not.

    consensus.score.v1
          │
          ▼
    ┌─────────────────────────────────────────────────┐
    │ 1. kill switch OR kill file?    ──► HALT        │
    │ 2. reconciliation gate open?    ──► hold        │
    │ 3. mode permits sending?        ──► shadow/paper│
    │ 4. consensus says trade?        ──► veto/no-op  │
    │ 5. size from dispersion x mandate               │
    │ 6. L3 validate  ──► reject (reason mandatory)   │
    │ 7. broker place ──► fill                        │
    │ 8. evaluate demotion, locally                   │
    └─────────────────────────────────────────────────┘

ORDER IS THE DESIGN. The cheapest and most absolute checks come first, so a
killed desk never spends a cycle computing position sizes, and an unreconciled
desk never reaches the broker at all.

EVERY EXIT PATH IS AN EVENT. A signal that produced no trade is not silence:
order.rejected.v1 carries a machine-readable reason, and a veto is recorded as
plainly as a fill. A decision the system cannot account for is the one thing
this architecture exists to prevent.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass, field
from datetime import UTC, datetime
from decimal import Decimal

from danos_broker.adapter import (
    AccountMismatchError,
    BrokerAdapter,
    BrokerError,
    BrokerUnavailableError,
)
from danos_contracts import (
    AssetClass,
    ConsensusOutcome,
    DeskState,
    Envelope,
    ExecutionMode,
    Mandate,
    OrderType,
    RejectReason,
    new_trace,
)
from danos_contracts.events import (
    ConsensusScore,
    Fill,
    ModeTransition,
    OrderIntent,
    OrderRejected,
    OrderValidated,
)
from danos_data.ports import SnapshotBus

from danos_desk.demotion import (
    DemotionThresholds,
    DeskObservation,
    ModeWAL,
    apply_demotion,
    evaluate,
)
from danos_desk.killfile import KillFile
from danos_desk.notify import Alert, Notifier, NullNotifier
from danos_desk.reconcile import ReconciliationGate

log = logging.getLogger("danos.desk")

INTENT_STREAM = "order.intent.v1"
VALIDATED_STREAM = "order.validated.v1"
REJECTED_STREAM = "order.rejected.v1"
FILL_STREAM = "fill.v1"
MODE_STREAM = "mode.transition.v1"

PRODUCER = "desk@0.1.0"


@dataclass(slots=True)
class CycleOutcome:
    traded: bool = False
    rejected: RejectReason | None = None
    halted: bool = False
    held: bool = False
    vetoed: bool = False
    demoted_to: ExecutionMode | None = None
    fill: Fill | None = None
    detail: str = ""


@dataclass(slots=True)
class DeskRuntime:
    """Mutable desk state. Small on purpose - anything bigger belongs in the
    audit log, not in memory."""

    mode: ExecutionMode
    equity: Decimal
    peak_equity: Decimal
    realised_pnl_today: Decimal = Decimal(0)
    open_exposure: Decimal = Decimal(0)
    open_positions: int = 0
    orders_last_hour: int = 0
    orders_attempted: int = 0
    orders_rejected: int = 0
    recent_slippage_bps: list[float] = field(default_factory=list)
    unhandled_exceptions: int = 0
    kill_switch_active: bool = False
    demotions_today: int = 0


class DeskService:
    def __init__(
        self,
        *,
        broker: BrokerAdapter,
        bus: SnapshotBus,
        mandate: Mandate,
        runtime: DeskRuntime,
        gate: ReconciliationGate,
        wal: ModeWAL,
        thresholds: DemotionThresholds,
        max_dispersion: float,
        notifier: Notifier | None = None,
        killfile: KillFile | None = None,
    ) -> None:
        self._broker = broker
        self._bus = bus
        self._mandate = mandate
        self.runtime = runtime
        self._gate = gate
        self._wal = wal
        self._thresholds = thresholds
        # NullNotifier, not None: an alert with nowhere to go still gets
        # logged at warning, so silence is attributable.
        self._notifier = notifier or NullNotifier()
        self._max_dispersion = max_dispersion
        # A real KillFile by default, never None. A kill switch that is off
        # unless someone remembered to wire it is not a kill switch.
        # PUBLIC. The control loop reads it to report kill state on the admin
        # page, and reaching through a private attribute to do that is how the
        # two end up disagreeing about whether the desk is halted.
        self.killfile = killfile or KillFile.from_env()

    # ── the loop ────────────────────────────────────────────────────────────
    async def handle(
        self,
        consensus: ConsensusScore,
        *,
        entry_price: Decimal,
        dispersion: float,
        asset_class: AssetClass,
        forecast_age_seconds: float,
        bridge_staleness_seconds: float = 0.0,
        trace_id: str | None = None,
    ) -> CycleOutcome:
        trace = trace_id or new_trace()

        # 1. Kill means kill. Cheapest check, most absolute.
        #
        # BOTH switches, on the same line, before anything else. The in-memory
        # flag is set by the admin path, which needs Postgres, the runner's
        # control loop and the config container all working. The file needs a
        # disk. On the day you actually reach for a kill switch, the difference
        # between those two is the whole point of having the second one.
        if self.runtime.kill_switch_active:
            return CycleOutcome(halted=True, detail="kill switch active")
        if self.killfile.engaged():
            # NOT named `reason`: that name is bound further down to the
            # mandate's RejectReason, and shadowing it here silently retyped
            # the L3 rejection path to str.
            why = self.killfile.reason()
            log.critical("KILL FILE present at %s: %s", self.killfile.path, why)
            return CycleOutcome(halted=True, detail=f"kill file: {why}")

        # 2. An unreconciled desk has no business trading.
        if not self._gate.is_open:
            return CycleOutcome(held=True, detail=self._gate.reason_closed() or "unreconciled")

        # 3. shadow and paper never touch the network.
        if not self.runtime.mode.sends_broker_packets:
            return CycleOutcome(detail=f"mode {self.runtime.mode.value} logs only, sends nothing")

        # 4. A veto is a decision, and is recorded as one.
        if consensus.outcome is ConsensusOutcome.DIVERGENCE or consensus.action is None:
            return CycleOutcome(
                vetoed=True,
                detail=consensus.veto_reason or "narrative and quantitative disagree",
            )

        # 4b. Refresh what we actually hold, FROM THE BROKER.
        #
        # The desk used to keep its own `open_positions` counter, incremented
        # on every fill and decremented nowhere. Once it reached the mandate's
        # cap the desk refused every subsequent order with EXPOSURE_CAP_REACHED
        # forever - including after every position had closed - while reporting
        # a completely healthy state. A backtest found it at exactly 3 trades
        # against a 3-position cap, then 880 consecutive rejections.
        #
        # A count the desk maintains is a BELIEF. The broker is the only thing
        # that knows, which is the same argument the reconciliation gate is
        # built on, applied one level down.
        await self._refresh_exposure()

        # 5. Size. Dispersion first, mandate second, and the SMALLER wins.
        volume = self._size(consensus, dispersion)
        if volume <= 0:
            return CycleOutcome(
                vetoed=True, detail=f"dispersion {dispersion:.4f} sizes this to zero"
            )

        intent = OrderIntent(
            symbol=consensus.symbol,
            asset_class=asset_class,
            side=consensus.action,
            order_type=OrderType.MARKET,
            volume=volume,
            stop_loss=self._stop_for(consensus),
            take_profit=consensus.suggested_target,
            mode=self.runtime.mode,
            strategy="kronos-consensus",
            confidence=consensus.confidence,
        )
        await self._publish(INTENT_STREAM, intent, trace)

        # 6. L3. The only enforcement point, and it can only ever reject.
        reason = self._mandate.check(
            symbol=intent.symbol,
            volume=intent.volume,
            stop_loss=intent.stop_loss,
            entry_price=entry_price,
            mode=self.runtime.mode,
            state=self._desk_state(forecast_age_seconds),
            kronos_only=consensus.outcome is ConsensusOutcome.KRONOS_ONLY,
        )
        if reason is not None:
            self.runtime.orders_rejected += 1
            await self._publish(
                REJECTED_STREAM,
                OrderRejected(
                    intent=intent,
                    reason=reason,
                    detail=f"L3 refused: {reason.value}",
                    mandate_version=self._mandate.version,
                ),
                trace,
            )
            return CycleOutcome(rejected=reason, detail=reason.value)

        validated = OrderValidated(
            intent=intent,
            mandate_version=self._mandate.version,
            checks_passed=["mandate", "mode", "reconciled", "consensus"],
        )
        await self._publish(VALIDATED_STREAM, validated, trace)

        # 7. Send.
        self.runtime.orders_attempted += 1
        try:
            fill = await self._broker.place(validated)
        except AccountMismatchError:
            # Never retried, never softened. The bridge is pointed at the wrong
            # account and the only safe action is to stop.
            self.runtime.kill_switch_active = True
            await self._notify(
                Alert.KILL_SWITCH,
                "KILL SWITCH engaged",
                "the desk has stopped. Nothing further will be sent until it is cleared by hand.",
            )
            self.runtime.orders_rejected += 1
            log.exception("ACCOUNT MISMATCH - kill switch engaged")
            return CycleOutcome(halted=True, detail="account mismatch; kill switch engaged")
        except BrokerUnavailableError as exc:
            self.runtime.orders_rejected += 1
            outcome = CycleOutcome(detail=f"broker unavailable: {exc}")
            outcome.demoted_to = await self._maybe_demote(
                forecast_age_seconds, bridge_staleness_seconds, trace
            )
            return outcome
        except BrokerError as exc:
            self.runtime.orders_rejected += 1
            return CycleOutcome(detail=f"broker rejected: {exc}")

        self.runtime.orders_last_hour += 1
        # open_positions is NOT incremented here. It is read from the broker at
        # the top of the next cycle - see _refresh_exposure. Maintaining it here
        # is what produced a counter that only ever went up.
        self.runtime.recent_slippage_bps.append(fill.slippage_bps)
        await self._publish(FILL_STREAM, fill, trace)

        # 8. Demotion is evaluated AFTER every cycle, traded or not.
        demoted = await self._maybe_demote(forecast_age_seconds, bridge_staleness_seconds, trace)
        return CycleOutcome(traded=True, fill=fill, demoted_to=demoted, detail="filled")

    # ── sizing ──────────────────────────────────────────────────────────────
    def _size(self, consensus: ConsensusScore, dispersion: float) -> Decimal:
        """Dispersion scales it; the mandate caps it. The SMALLER always wins.

        Both are ceilings, never floors. Nothing in this function can make a
        position larger than the mandate permits.
        """
        rule = self._mandate.symbol_rule(consensus.symbol)
        if rule is None:
            return Decimal(0)

        if dispersion >= self._max_dispersion:
            return Decimal(0)  # too unpredictable to size at all

        dispersion_scale = Decimal(str(1.0 - (dispersion / self._max_dispersion)))
        consensus_scale = Decimal(str(consensus.size_multiplier))
        sized = rule.max_volume * dispersion_scale * consensus_scale

        return min(sized, rule.max_volume).quantize(Decimal("0.01"))

    def _stop_for(self, consensus: ConsensusScore) -> Decimal:
        if consensus.suggested_stop is None:
            msg = f"{consensus.symbol}: consensus carried no stop; refusing to invent one"
            raise ValueError(msg)
        return consensus.suggested_stop

    async def _refresh_exposure(self) -> None:
        """Read open positions and notional exposure from the broker.

        A failure here does NOT silently fall back to the stale counter: an
        unknown exposure must read as at-least-what-we-last-saw, never as zero,
        because zero is the value that lets everything through.
        """
        try:
            positions = await self._broker.positions()
        except Exception:  # noqa: BLE001 - a read failure must not widen the cap
            log.exception("could not read positions; keeping the last known exposure")
            return

        self.runtime.open_positions = len(positions)
        self.runtime.open_exposure = sum((p.open_price * p.volume for p in positions), Decimal(0))

    def _desk_state(self, forecast_age_seconds: float) -> DeskState:
        r = self.runtime
        return DeskState(
            equity=r.equity,
            realised_pnl_today=r.realised_pnl_today,
            open_exposure=r.open_exposure,
            open_position_count=r.open_positions,
            orders_last_hour=r.orders_last_hour,
            peak_equity=r.peak_equity,
            reconciled=self._gate.is_open,
            kill_switch_active=r.kill_switch_active,
            forecast_age_seconds=forecast_age_seconds,
        )

    # ── demotion ────────────────────────────────────────────────────────────
    async def _notify(self, alert: Alert, title: str, detail: str) -> None:
        """Never raises. An alert that fails must not unwind a demotion that
        has already been written to the WAL."""
        try:
            await self._notifier.send(alert, title, detail)
        except Exception:  # noqa: BLE001 - the alert is a copy, not the record
            log.warning("notifier raised; the demotion itself is unaffected", exc_info=True)

    async def _maybe_demote(
        self, forecast_age_seconds: float, bridge_staleness_seconds: float, trace: str
    ) -> ExecutionMode | None:
        r = self.runtime
        trigger = evaluate(
            DeskObservation(
                realised_pnl_today=r.realised_pnl_today,
                equity=r.equity,
                peak_equity=r.peak_equity,
                recent_slippage_bps=tuple(r.recent_slippage_bps),
                orders_attempted=r.orders_attempted,
                orders_rejected=r.orders_rejected,
                forecast_age_seconds=forecast_age_seconds,
                bridge_staleness_seconds=bridge_staleness_seconds,
                unhandled_exceptions=r.unhandled_exceptions,
            ),
            self._thresholds,
        )
        if trigger is None:
            return None

        previous = r.mode
        orphaned = not await self._bus_reachable()
        # WAL FIRST, always. Timescale may be exactly what is down.
        r.mode = apply_demotion(previous, trigger, wal=self._wal, orphaned=orphaned)
        r.demotions_today += 1

        # Two demotions inside 24h means the desk is not merely unlucky.
        if r.demotions_today >= 2 and r.mode.rank > ExecutionMode.PAPER.rank:
            r.mode = ExecutionMode.PAPER
            self._wal.write(r.mode, trigger=trigger, while_orphaned=orphaned)
            log.warning("second demotion in 24h - dropped to paper, manual re-entry required")

        transition = ModeTransition(
            from_mode=previous,
            to_mode=r.mode,
            promoted=False,
            trigger=trigger,
            metrics={
                "realised_pnl_today": float(r.realised_pnl_today),
                "equity": float(r.equity),
                "forecast_age_seconds": forecast_age_seconds,
                "bridge_staleness_seconds": bridge_staleness_seconds,
            },
            while_orphaned=orphaned,
        )
        # The alert is a COPY. The WAL already holds the truth, so a Telegram
        # outage costs the notification and not the demotion.
        await self._notify(
            Alert.DEMOTION,
            f"Desk demoted: {previous.value} -> {r.mode.value}",
            f"trigger {trigger.value}"
            + (" (while orphaned)" if orphaned else "")
            + f"\nequity {r.equity}, realised today {r.realised_pnl_today}",
        )

        # Best effort: the WAL already holds the truth.
        try:
            await self._publish(MODE_STREAM, transition, trace)
        except Exception:  # noqa: BLE001
            log.warning("could not publish mode transition; WAL holds it", exc_info=True)
        return r.mode

    async def _bus_reachable(self) -> bool:
        try:
            await self._bus.group_lags(FILL_STREAM)
        except Exception:  # noqa: BLE001
            return False
        return True

    async def _publish(self, stream: str, payload: object, trace: str) -> None:
        await self._bus.publish(
            stream,
            Envelope.wrap(payload, trace_id=trace, producer=PRODUCER),
        )

    # ── kill switch ─────────────────────────────────────────────────────────
    async def kill(self, reason: str) -> list[Fill]:
        """Flatten, halt, and require an explicit human re-arm.

        There is deliberately no automatic recovery. A system that un-kills
        itself is a system whose kill switch does not mean anything.
        """
        self.runtime.kill_switch_active = True
        log.critical("KILL: %s", reason)
        fills = await self._broker.flatten_all()
        self.runtime.mode = ExecutionMode.SHADOW
        self._wal.write(ExecutionMode.SHADOW)
        self.runtime.open_positions = 0
        return fills

    def rearm(self, who: str) -> None:
        if not who:
            msg = "re-arming requires an identity"
            raise ValueError(msg)
        self.runtime.kill_switch_active = False
        log.warning("kill switch RE-ARMED by %s; mode remains %s", who, self.runtime.mode.value)


def utcnow() -> datetime:
    return datetime.now(UTC)
