"""What Mission Control is allowed to know, and how old it is.

THE RULE THIS MODULE EXISTS TO ENFORCE: an empty dashboard must never render as
a healthy one.

The tempting shape is `latest_mode() -> ExecutionMode` returning DEMO when the
table is empty, `budget() -> spent 0.00` when the governor has never reported.
Every panel then reads green on a system that is not running at all, and the
operator learns that green means nothing. So every reading here is a `Reading`:
a value, the moment it was produced, and whether anything produced it at all.
The renderer cannot show a number without also being handed its age.

READ-ONLY BY CONSTRUCTION. This service issues SELECTs. It cannot place an
order, change a mode, or write to the vault - the dashboard is a window, and a
window that can also steer is a second, untested control plane.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from typing import Any, Protocol, runtime_checkable

log = logging.getLogger("danos.dashboard.readmodel")

# Past this, a reading is stale enough that showing it as current would be a
# lie. Chosen as four times the 15-minute scan cadence: one missed cycle is
# noise, four in a row is a stopped system.
DEFAULT_STALE_AFTER = timedelta(minutes=60)


@dataclass(frozen=True, slots=True)
class Reading[T]:
    """A value AND its provenance. There is no way to get one without the other."""

    value: T | None
    observed_at: datetime | None
    stale_after: timedelta = DEFAULT_STALE_AFTER

    @property
    def present(self) -> bool:
        return self.value is not None and self.observed_at is not None

    def age(self, now: datetime | None = None) -> timedelta | None:
        if self.observed_at is None:
            return None
        return (now or datetime.now(UTC)) - self.observed_at

    def is_stale(self, now: datetime | None = None) -> bool:
        """Absent counts as stale.

        'We have never heard from this' and 'we have not heard recently' are
        different diagnoses but the same instruction: do not trust the number.
        """
        age = self.age(now)
        if age is None:
            return True
        return age > self.stale_after

    def status(self, now: datetime | None = None) -> str:
        """What the panel should render. Never 'ok' without fresh evidence."""
        if not self.present:
            return "absent"
        return "stale" if self.is_stale(now) else "live"

    @classmethod
    def missing(cls, stale_after: timedelta = DEFAULT_STALE_AFTER) -> Reading[T]:
        return cls(value=None, observed_at=None, stale_after=stale_after)


@dataclass(frozen=True, slots=True)
class DeskState:
    mode: str
    equity: Decimal | None
    peak_equity: Decimal | None
    open_positions: int
    demotion_reason: str | None = None


@dataclass(frozen=True, slots=True)
class BudgetState:
    spent_usd: Decimal
    hard_cap_usd: Decimal
    debates: int
    denials: int
    exhausted: bool
    drift_pct: float | None

    @property
    def used_pct(self) -> float:
        if self.hard_cap_usd <= 0:
            return 0.0
        return min(100.0, float(self.spent_usd / self.hard_cap_usd) * 100.0)


@dataclass(frozen=True, slots=True)
class DecisionRow:
    ts: datetime
    symbol: str
    outcome: str
    action: str | None
    confidence: float
    size_multiplier: float
    veto_reason: str | None
    trace_id: str


@dataclass(frozen=True, slots=True)
class SymbolFreshness:
    symbol: str
    last_forecast_at: datetime | None
    consecutive_failures: int
    reason: str | None


@dataclass(frozen=True, slots=True)
class Snapshot:
    """Everything one dashboard render needs, gathered at one instant."""

    generated_at: datetime
    desk: Reading[DeskState]
    budget: Reading[BudgetState]
    decisions: list[DecisionRow] = field(default_factory=list)
    freshness: list[SymbolFreshness] = field(default_factory=list)
    rejections: list[dict[str, Any]] = field(default_factory=list)
    event_counts: dict[str, int] = field(default_factory=dict)

    # DESIGN.md §4, in the order the Overview answers them.
    equity_today: Reading[EquityToday] = field(default_factory=Reading["EquityToday"].missing)
    candidates: list[Candidate] = field(default_factory=list)
    gate: Reading[GateProgress] = field(default_factory=Reading["GateProgress"].missing)

    @property
    def any_data(self) -> bool:
        """False on a system that has never run. The renderer leads with this
        rather than drawing empty gauges that look like calm ones."""
        return bool(
            self.desk.present
            or self.budget.present
            or self.decisions
            or self.freshness
            or self.event_counts
        )

    def worst_status(self, now: datetime | None = None) -> str:
        """The headline. Degrades to the WORST panel, never averages.

        An average would let a live data feed mask a dead desk.
        """
        if not self.any_data:
            return "absent"
        statuses = {self.desk.status(now), self.budget.status(now)}
        for bad in ("absent", "stale"):
            if bad in statuses:
                return bad
        return "live"


@dataclass(frozen=True, slots=True)
class EquityToday:
    """The headline figure, and what it has done since midnight UTC.

    `delta` is None rather than zero when there are too few samples to say -
    a confident 0.00 on a desk that has reported once is a claim it is flat.
    """

    equity: Decimal
    balance: Decimal
    delta: Decimal | None
    drawdown_pct: float
    drawdown_cap_pct: float

    @property
    def drawdown_used_pct(self) -> float:
        """How much of the ALLOWED drawdown has been used. The cap is what
        demotes the desk, so distance to it is the number that matters."""
        if self.drawdown_cap_pct <= 0:
            return 0.0
        return min(100.0, (self.drawdown_pct / self.drawdown_cap_pct) * 100.0)


@dataclass(frozen=True, slots=True)
class Candidate:
    """One symbol the desk is about to consider, ranked by Kronos edge.

    DESIGN.md §4 asks for divergence flags "weighted heavily", so `diverged`
    is carried separately from the outcome string: a divergence is a VETO, not
    a low score, and it must not read as one more mediocre candidate on a
    sorted list.
    """

    symbol: str
    edge_score: float
    direction_prob_up: float
    dispersion: float
    forecast_at: datetime
    outcome: str | None = None
    action: str | None = None
    veto_reason: str | None = None

    @property
    def diverged(self) -> bool:
        return self.outcome == "divergence"

    @property
    def undecided(self) -> bool:
        """Forecast made, no decision recorded against it yet."""
        return self.outcome is None


@dataclass(frozen=True, slots=True)
class GateProgress:
    """How close the desk is to being ALLOWED real money.

    `ready` means the evidence is sufficient for a human to consider - never
    permission to act. Carried with `unmet` so a page cannot show one without
    the other; a green figure beside a list of failures is how an operator
    gets talked into a promotion the gate refused.
    """

    mode: str
    to_mode: str | None
    ready: bool
    summary: str
    unmet: list[str] = field(default_factory=list)
    acknowledgements: list[str] = field(default_factory=list)
    killed: bool = False
    kill_reason: str | None = None


@dataclass(frozen=True, slots=True)
class EquityPoint:
    ts: datetime
    equity: Decimal
    balance: Decimal
    drawdown_pct: float


@dataclass(frozen=True, slots=True)
class FillRow:
    """One execution as the broker reported it.

    `expected_price` is carried alongside `fill_price` so slippage is a
    difference the operator can check, not a number the desk asserts.
    """

    ts: datetime
    symbol: str
    side: str
    volume: Decimal
    fill_price: Decimal
    expected_price: Decimal
    slippage_bps: float
    fee: Decimal
    mode: str
    trace_id: str


@dataclass(frozen=True, slots=True)
class DeskDetail:
    """The desk view: what the account did over a window, and what it cost.

    P&L HERE IS THE EQUITY DELTA, NOT A SUM OVER FILLS. Fills are unpaired -
    an open position has an entry and no exit - so adding them up produces a
    number that looks like profit and is really "money that changed hands".
    The equity curve is what the broker says the account is worth, which is
    the only P&L that reconciles.
    """

    window_hours: int
    equity_curve: list[EquityPoint] = field(default_factory=list)
    fills: list[FillRow] = field(default_factory=list)
    open_positions: Reading[int] = field(default_factory=Reading[int].missing)

    @property
    def pnl(self) -> Decimal | None:
        """None, NOT zero, when the window cannot support the claim.

        Zero renders as "flat", which is an assertion about the account. One
        equity sample - or none - supports no assertion at all, and a desk
        that has never reported must not display a calm 0.00.
        """
        if len(self.equity_curve) < 2:
            return None
        return self.equity_curve[-1].balance - self.equity_curve[0].balance

    @property
    def max_drawdown_pct(self) -> float | None:
        if not self.equity_curve:
            return None
        return max(p.drawdown_pct for p in self.equity_curve)

    @property
    def fees(self) -> Decimal:
        return sum((f.fee for f in self.fills), Decimal(0))

    @property
    def slippage_bias_bps(self) -> float | None:
        """The SIGNED mean. A mean of absolute values would hide the only
        thing worth knowing: whether the venue is consistently filling us on
        the wrong side. Symmetric noise averages to zero; a bias does not."""
        if not self.fills:
            return None
        return sum(f.slippage_bps for f in self.fills) / len(self.fills)

    @property
    def worst_slippage_bps(self) -> float | None:
        if not self.fills:
            return None
        return max(f.slippage_bps for f in self.fills)

    @property
    def any_data(self) -> bool:
        return bool(self.equity_curve or self.fills)


@runtime_checkable
class DashboardSource(Protocol):
    """Where a Snapshot comes from. A Protocol so the page can be built and
    tested without a database anywhere near it."""

    async def snapshot(self) -> Snapshot: ...  # pragma: no cover - protocol

    async def trace(self, trace_id: str) -> list[dict[str, Any]]: ...  # pragma: no cover

    async def desk_detail(self, window_hours: int) -> DeskDetail: ...  # pragma: no cover
