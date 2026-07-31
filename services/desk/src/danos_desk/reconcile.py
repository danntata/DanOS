"""Reconciliation: ask the broker what is true, before doing anything.

    desk start  OR  orphan exit
            │
            ▼
      pull broker truth (positions, balance)
            │
            ▼
      diff against DanOS state ──► reconciliation.v1
            │
       ┌────┴────┐
     match     MISMATCH
       │          │
       ▼          ▼
    accept    HOLD every signal + alert + require a human ack
    signals

WHY FAIL CLOSED: while the brain is down the world keeps moving. Stops fire,
positions close, margin changes - and DanOS sees none of it. On recovery the
desk would otherwise size new trades against a balance that no longer exists
and skip entries it thinks it already holds.

Both errors are silent. No exception, no alert, just wrong numbers driving real
orders. So the desk trusts the BROKER's record, never its own memory, and
refuses to trade until they agree.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass, field
from decimal import Decimal

from danos_broker.adapter import BrokerAdapter, Position

log = logging.getLogger("danos.desk.reconcile")

# Balances drift by rounding, swap and pending commission. A tolerance avoids
# holding every signal over a cent, but it is deliberately tight: a real
# discrepancy is usually a whole position, not small change.
DEFAULT_BALANCE_TOLERANCE = Decimal("0.50")


@dataclass(frozen=True, slots=True)
class DeskBelief:
    """What DanOS thinks is true, before asking."""

    positions: tuple[str, ...]  # broker tickets
    balance: Decimal | None


@dataclass(slots=True)
class ReconciliationResult:
    trigger: str
    matched: bool
    broker_positions: int
    danos_positions: int
    broker_balance: Decimal
    danos_balance: Decimal | None
    discrepancies: list[str] = field(default_factory=list)

    @property
    def signals_held(self) -> bool:
        """A mismatch holds EVERYTHING until a human acknowledges it."""
        return not self.matched


async def reconcile(
    broker: BrokerAdapter,
    belief: DeskBelief,
    *,
    trigger: str,
    balance_tolerance: Decimal = DEFAULT_BALANCE_TOLERANCE,
) -> ReconciliationResult:
    """Compare broker truth against DanOS belief. Never mutates either."""
    account = await broker.account()
    positions: list[Position] = await broker.positions()

    broker_tickets = {p.ticket for p in positions}
    believed = set(belief.positions)
    discrepancies: list[str] = []

    for ticket in sorted(broker_tickets - believed):
        pos = next(p for p in positions if p.ticket == ticket)
        discrepancies.append(
            f"UNKNOWN POSITION at broker: {pos.symbol} {pos.side.value} "
            f"{pos.volume} (ticket {ticket}) - opened by hand, or by a DanOS "
            f"instance we lost track of"
        )

    for ticket in sorted(believed - broker_tickets):
        discrepancies.append(
            f"POSITION GONE at broker: ticket {ticket} - almost certainly a stop "
            f"or target that fired while we were not watching"
        )

    if belief.balance is not None:
        delta = abs(account.balance - belief.balance)
        if delta > balance_tolerance:
            discrepancies.append(
                f"BALANCE DRIFT: broker {account.balance}, DanOS {belief.balance} (delta {delta})"
            )

    result = ReconciliationResult(
        trigger=trigger,
        matched=not discrepancies,
        broker_positions=len(positions),
        danos_positions=len(believed),
        broker_balance=account.balance,
        danos_balance=belief.balance,
        discrepancies=discrepancies,
    )

    if result.matched:
        log.info(
            "reconciled on %s: %s position(s), balance %s",
            trigger,
            len(positions),
            account.balance,
        )
    else:
        log.error(
            "RECONCILIATION MISMATCH on %s - holding all signals until acked:\n  %s",
            trigger,
            "\n  ".join(discrepancies),
        )
    return result


class ReconciliationGate:
    """Holds signals until reconciliation succeeds or a human acknowledges.

    Starts CLOSED. A desk that has not reconciled has no business trading, and
    "we just started up" is not evidence that our picture is current.
    """

    def __init__(self) -> None:
        self._open = False
        self._last: ReconciliationResult | None = None
        self._acked_by: str | None = None

    @property
    def is_open(self) -> bool:
        return self._open

    @property
    def last_result(self) -> ReconciliationResult | None:
        return self._last

    def record(self, result: ReconciliationResult) -> None:
        self._last = result
        self._open = result.matched
        if result.matched:
            self._acked_by = None

    def acknowledge(self, who: str) -> None:
        """A human accepts a known mismatch and reopens the gate.

        Requires a name, recorded in the audit log. Someone chose to trade on a
        picture the system flagged as wrong, and that is a decision with an
        owner, not a config toggle.
        """
        if not who:
            msg = "acknowledgement requires an identity; it is a decision with an owner"
            raise ValueError(msg)
        if self._last is None:
            msg = "nothing to acknowledge - no reconciliation has run"
            raise ValueError(msg)
        self._acked_by = who
        self._open = True
        log.warning("reconciliation mismatch ACKNOWLEDGED by %s; trading resumes", who)

    def reason_closed(self) -> str | None:
        if self._open:
            return None
        if self._last is None:
            return "no reconciliation has run yet"
        return "; ".join(self._last.discrepancies) or "unreconciled"
