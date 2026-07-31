"""Shared enumerations. These are contracts too - changing a member is a breaking change."""

from __future__ import annotations

from enum import StrEnum


class AssetClass(StrEnum):
    """Instrument classes DanOS trades.

    CRYPTO IS DELIBERATELY ABSENT AND MUST STAY ABSENT (REV3 premise 6).
    Crypto trading is banned in the operator's jurisdiction. This enum is the
    enforcement point: an instrument that cannot be classified cannot be traded.
    """

    FX = "fx"
    METAL = "metal"
    INDEX = "index"
    COMMODITY = "commodity"
    EQUITY = "equity"


class HealthState(StrEnum):
    """Shared service health vocabulary. Drives the console's visual treatment.

    OK          normal operation
    DEGRADED    running, but something upstream is missing or slow
    ORPHAN      desk cannot reach the brain; managing open positions only,
                accepting no new signals, NOT flattening
    HALTED      stopped on purpose; requires explicit manual re-arm
    """

    OK = "ok"
    DEGRADED = "degraded"
    ORPHAN = "orphan"
    HALTED = "halted"


class ExecutionMode(StrEnum):
    """The mode state machine. Promotion is statistical and human-confirmed;
    demotion is automatic, instant, and evaluated locally so it survives brain loss.

        shadow -> paper -> demo -> micro_live -> live
    """

    SHADOW = "shadow"
    PAPER = "paper"
    DEMO = "demo"
    MICRO_LIVE = "micro_live"
    LIVE = "live"

    @property
    def rank(self) -> int:
        return _MODE_ORDER.index(self)

    def demote(self) -> ExecutionMode:
        """One level down. SHADOW is the floor."""
        idx = max(0, self.rank - 1)
        return _MODE_ORDER[idx]

    def is_more_restrictive_than(self, other: ExecutionMode) -> bool:
        return self.rank < other.rank

    @property
    def sends_broker_packets(self) -> bool:
        """shadow and paper never touch the network."""
        return self.rank >= ExecutionMode.DEMO.rank

    @property
    def risks_real_money(self) -> bool:
        return self.rank >= ExecutionMode.MICRO_LIVE.rank


_MODE_ORDER: list[ExecutionMode] = [
    ExecutionMode.SHADOW,
    ExecutionMode.PAPER,
    ExecutionMode.DEMO,
    ExecutionMode.MICRO_LIVE,
    ExecutionMode.LIVE,
]


class Side(StrEnum):
    BUY = "buy"
    SELL = "sell"


class OrderType(StrEnum):
    MARKET = "market"
    LIMIT = "limit"


class RejectReason(StrEnum):
    """Why L3 refused an order. Machine-readable is mandatory - a rejection you
    cannot query is a rejection you cannot learn from.
    """

    SYMBOL_NOT_IN_MANDATE = "symbol_not_in_mandate"
    SIZE_EXCEEDS_CAP = "size_exceeds_cap"
    RISK_PCT_EXCEEDS_CAP = "risk_pct_exceeds_cap"
    DAILY_LOSS_CAP_REACHED = "daily_loss_cap_reached"
    EXPOSURE_CAP_REACHED = "exposure_cap_reached"
    ORDER_RATE_CAP_REACHED = "order_rate_cap_reached"
    MISSING_STOP_LOSS = "missing_stop_loss"
    MODE_FORBIDS_EXECUTION = "mode_forbids_execution"
    NOT_RECONCILED = "not_reconciled"
    KILL_SWITCH_ACTIVE = "kill_switch_active"
    MANDATE_EXPIRED = "mandate_expired"
    STALE_FORECAST = "stale_forecast"
    CONSENSUS_DIVERGENCE_VETO = "consensus_divergence_veto"


class DemotionTrigger(StrEnum):
    """Any one of these drops the desk one level, immediately, without a human."""

    DAILY_LOSS_CAP = "daily_loss_cap"
    DRAWDOWN_CEILING = "drawdown_ceiling"
    SLIPPAGE_2X_BASELINE = "slippage_2x_baseline"
    BROKER_REJECT_RATE = "broker_reject_rate"
    FORECAST_STALENESS = "forecast_staleness"
    BRIDGE_STALENESS = "bridge_staleness"
    EXCEPTION_RATE_SPIKE = "exception_rate_spike"


class ConsensusOutcome(StrEnum):
    """How the narrative (LLM debate) and quantitative (Kronos) views combined.

    DIVERGENCE is the most informative outcome the system produces and is a
    hard veto, not a downgrade. Two epistemologies disagreeing is a signal.
    """

    AGREEMENT = "agreement"
    PARTIAL = "partial"
    DIVERGENCE = "divergence"
    KRONOS_ONLY = "kronos_only"
