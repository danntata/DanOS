"""The token governor. A financial circuit breaker, treated as seriously as the
risk one - because an overnight retry loop ends this project faster than a bad
trade does.

CONTROL IS INVERTED, and that is the whole design:

    conventional:  run debates ──► receive a bill
    DanOS:         budget ──► grants ──► debates that fit inside it

    candidate ──► governor
                    ├─ estimate tokens BEFORE the call
                    ├─ over the per-debate ceiling? DENY (context bug, not a
                    │                                complex setup)
                    ├─ over the daily hard cap?     DENY + degrade to Kronos-only
                    └─ otherwise                    GRANT a reservation
                                │
                                ▼
                        debate.request.v1

THE ARITHMETIC THAT FORCED THIS: a 20-symbol watchlist scanned every 15 minutes
is 1,920 cycles/day. Even filtering 85% away leaves ~290 debates at $0.10-0.80
each - $30 to $230 PER DAY. Gating alone does not save you; it turns a
catastrophic number into a merely unaffordable one. The budget has to be the
input that decides how wide the funnel can be.

DEGRADATION IS EXPLICIT, NEVER SILENT. On exhaustion the system does not quietly
stop thinking: it emits kronos_only consensus, alerts, and lets each desk's
mandate decide independently whether that is tradeable. Default: it is not.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass, field
from datetime import UTC, date, datetime
from decimal import Decimal
from enum import StrEnum
from typing import Protocol, runtime_checkable

log = logging.getLogger("danos.decision.governor")


class GrantDecision(StrEnum):
    GRANTED = "granted"
    DENIED_DAILY_CAP = "denied_daily_cap"
    DENIED_PER_DEBATE_CEILING = "denied_per_debate_ceiling"


@dataclass(frozen=True, slots=True)
class Grant:
    decision: GrantDecision
    estimated_tokens: int
    estimated_usd: Decimal
    remaining_usd: Decimal
    detail: str

    @property
    def approved(self) -> bool:
        return self.decision is GrantDecision.GRANTED


@dataclass(frozen=True, slots=True)
class ModelPricing:
    """Per-million-token pricing. SUPPLIED, never guessed.

    Prices differ by an order of magnitude between vendors and change without
    warning. A hardcoded default would silently mis-estimate every grant, and
    the estimator would then look broken when it was only misinformed.
    """

    input_per_mtok: Decimal
    output_per_mtok: Decimal

    def cost(self, tokens_in: int, tokens_out: int) -> Decimal:
        return (
            Decimal(tokens_in) * self.input_per_mtok + Decimal(tokens_out) * self.output_per_mtok
        ) / Decimal(1_000_000)


@runtime_checkable
class SpendStore(Protocol):
    """Where the ledger goes so it survives a restart.

    A Protocol, so the governor stays pure and testable with no database - and
    so the runner can inject the same Timescale pool everything else uses.
    """

    async def today_total(self, day: date) -> tuple[Decimal, int]:  # pragma: no cover
        """(spent_usd, debates) already recorded for `day`."""
        ...

    async def record(  # pragma: no cover
        self,
        *,
        trace_id: str,
        model: str,
        tokens_in: int,
        tokens_out: int,
        usd_est: Decimal,
        usd_actual: Decimal | None,
    ) -> None: ...


@dataclass
class SpendLedger:
    """Today's spend. Resets on a configured UTC hour."""

    day: date
    spent_usd: Decimal = Decimal(0)
    debates: int = 0
    denials: int = 0
    estimates: list[Decimal] = field(default_factory=list)
    actuals: list[Decimal] = field(default_factory=list)

    def roll_if_new_day(self, now: datetime) -> None:
        if now.date() != self.day:
            log.info(
                "budget day rolled %s -> %s (spent %s over %s debates)",
                self.day,
                now.date(),
                self.spent_usd,
                self.debates,
            )
            self.day = now.date()
            self.spent_usd = Decimal(0)
            self.debates = 0
            self.denials = 0
            self.estimates.clear()
            self.actuals.clear()

    @property
    def estimate_drift_pct(self) -> float | None:
        """Persistent drift means the ESTIMATOR is broken, not that setups got
        complex. Surfaced so it can be noticed rather than absorbed."""
        if not self.actuals or len(self.actuals) != len(self.estimates):
            return None
        est = sum(self.estimates)
        act = sum(self.actuals)
        if est == 0:
            return None
        return float((act - est) / est) * 100.0


class TokenGovernor:
    def __init__(
        self,
        *,
        pricing: ModelPricing,
        hard_cap_usd_per_day: Decimal,
        per_debate_ceiling_usd: Decimal,
        typical_debate_cost_usd: Decimal,
        soft_cap_pct: float = 0.8,
        now: datetime | None = None,
    ) -> None:
        if hard_cap_usd_per_day <= 0:
            msg = "hard_cap_usd_per_day must be positive"
            raise ValueError(msg)
        if per_debate_ceiling_usd <= 0 or per_debate_ceiling_usd > hard_cap_usd_per_day:
            msg = "per_debate_ceiling_usd must be positive and <= the daily cap"
            raise ValueError(msg)
        if typical_debate_cost_usd <= 0 or typical_debate_cost_usd > per_debate_ceiling_usd:
            msg = "typical_debate_cost_usd must be positive and <= the per-debate ceiling"
            raise ValueError(msg)
        if not 0 < soft_cap_pct < 1:
            msg = "soft_cap_pct must be between 0 and 1"
            raise ValueError(msg)

        self._pricing = pricing
        self.hard_cap = hard_cap_usd_per_day
        self.per_debate_ceiling = per_debate_ceiling_usd
        self.typical_debate_cost = typical_debate_cost_usd
        self.soft_cap_pct = soft_cap_pct
        self.ledger = SpendLedger(day=(now or datetime.now(UTC)).date())
        self._store: SpendStore | None = None

    async def load(self, store: SpendStore) -> None:
        """Restore today's spend from durable storage.

        WITHOUT THIS THE CAP RESETS ON EVERY RESTART. The ledger is in memory;
        `TokenGovernor` is constructed fresh in the runner's main(), so a
        crash-looping process got a full daily budget on each attempt. The
        financial circuit breaker was defeated by a restart loop - and this
        codebase watched the runner restart-loop twice today, on a missing
        mandate and on a read-only vault mount.

        Called BEFORE the first grant, and it does not clear anything: a
        failure to load must not present as a fresh budget.
        """
        self._store = store
        spent, debates = await store.today_total(self.ledger.day)
        self.ledger.spent_usd = spent
        self.ledger.debates = debates
        log.info(
            "budget restored for %s: $%s over %s debate(s), $%s remaining",
            self.ledger.day,
            spent,
            debates,
            self.remaining_usd,
        )

    # ── state ───────────────────────────────────────────────────────────────
    @property
    def remaining_usd(self) -> Decimal:
        return max(Decimal(0), self.hard_cap - self.ledger.spent_usd)

    @property
    def fully_spent(self) -> bool:
        """Literally nothing left. Rarely true, and NOT the degradation signal."""
        return self.remaining_usd <= 0

    @property
    def exhausted(self) -> bool:
        """No longer able to fund a typical debate. THIS is the degradation signal.

        Defining exhaustion as `remaining <= 0` looks right and is nearly
        unreachable: the gate denies a request BEFORE spending it, so the
        balance parks a few cents above zero and stays there. A downstream desk
        waiting for that flag would wait forever while every debate was quietly
        being denied. Exhaustion has to mean "cannot afford the next one", which
        is the state that actually changes behaviour.
        """
        return self.remaining_usd < self.typical_debate_cost

    @property
    def past_soft_cap(self) -> bool:
        return self.ledger.spent_usd >= self.hard_cap * Decimal(str(self.soft_cap_pct))

    # ── the gate ────────────────────────────────────────────────────────────
    def request(
        self,
        *,
        estimated_tokens_in: int,
        estimated_tokens_out: int,
        now: datetime | None = None,
    ) -> Grant:
        """Ask BEFORE spending. This is the only way a debate may start."""
        self.ledger.roll_if_new_day(now or datetime.now(UTC))

        tokens = estimated_tokens_in + estimated_tokens_out
        estimate = self._pricing.cost(estimated_tokens_in, estimated_tokens_out)

        # An oversized estimate is almost always a context-assembly bug rather
        # than a genuinely complex setup. Denying it outright surfaces the bug
        # instead of quietly paying for it.
        if estimate > self.per_debate_ceiling:
            self.ledger.denials += 1
            return Grant(
                decision=GrantDecision.DENIED_PER_DEBATE_CEILING,
                estimated_tokens=tokens,
                estimated_usd=estimate,
                remaining_usd=self.remaining_usd,
                detail=(
                    f"estimate ${estimate:.4f} exceeds the per-debate ceiling "
                    f"${self.per_debate_ceiling}. This is usually an oversized prompt, "
                    f"not a complex setup - check what the context assembler included."
                ),
            )

        if estimate > self.remaining_usd:
            self.ledger.denials += 1
            return Grant(
                decision=GrantDecision.DENIED_DAILY_CAP,
                estimated_tokens=tokens,
                estimated_usd=estimate,
                remaining_usd=self.remaining_usd,
                detail=(
                    f"daily budget exhausted: ${self.remaining_usd:.4f} left, "
                    f"${estimate:.4f} needed. Degrading to Kronos-only."
                ),
            )

        # Reserve immediately. Reserving on completion allows concurrent
        # requests to each see the full remaining budget and collectively
        # overspend it.
        self.ledger.spent_usd += estimate
        self.ledger.debates += 1
        self.ledger.estimates.append(estimate)

        if self.past_soft_cap:
            log.warning(
                "past the soft cap: ${%s} of ${%s} spent today",
                self.ledger.spent_usd,
                self.hard_cap,
            )

        return Grant(
            decision=GrantDecision.GRANTED,
            estimated_tokens=tokens,
            estimated_usd=estimate,
            remaining_usd=self.remaining_usd,
            detail="granted",
        )

    async def settle_and_record(
        self,
        *,
        trace_id: str,
        model: str,
        actual_tokens_in: int,
        actual_tokens_out: int,
    ) -> Decimal:
        """settle(), then persist. The durable half of the ledger.

        Recording FAILS SOFT: a database hiccup must not turn a completed
        debate into an exception on the trading path. But it logs loudly,
        because unrecorded spend is spend the cap will not see after a restart.
        """
        estimate = self.ledger.estimates[-1] if self.ledger.estimates else Decimal(0)
        correction = self.settle(
            actual_tokens_in=actual_tokens_in, actual_tokens_out=actual_tokens_out
        )
        if self._store is None:
            return correction
        try:
            await self._store.record(
                trace_id=trace_id,
                model=model,
                tokens_in=actual_tokens_in,
                tokens_out=actual_tokens_out,
                usd_est=estimate,
                usd_actual=estimate + correction,
            )
        except Exception:  # noqa: BLE001 - never break the tick over bookkeeping
            log.exception(
                "FAILED TO RECORD SPEND for %s - this debate will be invisible "
                "to the cap after a restart",
                trace_id,
            )
        return correction

    def settle(self, *, actual_tokens_in: int, actual_tokens_out: int) -> Decimal:
        """Reconcile a completed debate against its reservation.

        Returns the signed correction. The reservation already moved the
        ledger, so this only adjusts the difference - and records both numbers
        so drift is measurable rather than invisible.
        """
        actual = self._pricing.cost(actual_tokens_in, actual_tokens_out)
        self.ledger.actuals.append(actual)

        estimate = self.ledger.estimates[-1] if self.ledger.estimates else Decimal(0)
        correction = actual - estimate
        self.ledger.spent_usd += correction

        drift = self.ledger.estimate_drift_pct
        if drift is not None and abs(drift) > 25:
            log.warning(
                "estimate drift %.1f%% - the estimator is probably wrong, not the setups",
                drift,
            )
        return correction

    # ── funnel width ────────────────────────────────────────────────────────
    def affordable_debates(self) -> int:
        """How many debates the REMAINING budget still permits.

        This is what makes the funnel taper instead of stopping dead at 2pm.
        The ranker asks each cycle and narrows its top-N accordingly, so a
        depleted budget means fewer candidates rather than an abrupt silence.

        Measured against the governor's own typical cost so that this and
        `exhausted` can never disagree about what "affordable" means.
        """
        return int(self.remaining_usd / self.typical_debate_cost)
