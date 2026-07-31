"""Decision-layer events: ranking, budget, debate, consensus.

The decision service merges what were three services in REV2 (ranker, governor,
consensus). All three are stateless arithmetic on messages in flight, they always
scale together and always fail together, so three deploy units bought nothing.

Control is INVERTED here: the budget grants BEFORE a debate starts. The daily
quota auto-tunes how wide the funnel can be, rather than the funnel producing a
bill after the fact.
"""

from __future__ import annotations

from decimal import Decimal
from typing import ClassVar

from pydantic import BaseModel, ConfigDict, Field

from danos_contracts.enums import ConsensusOutcome, Side


class CandidateRanked(BaseModel):
    """Internal to the decision service. Top N by edge_score earn a debate."""

    EVENT: ClassVar[str] = "candidate.ranked.v1"
    model_config = ConfigDict(frozen=True, extra="forbid")

    symbol: str
    edge_score: float = Field(ge=0.0)
    rank: int = Field(ge=1)
    universe_size: int = Field(gt=0)
    threshold: float = Field(ge=0.0, description="Below this, no debate is requested")


class DebateRequest(BaseModel):
    """Only emitted AFTER the governor grants budget. No grant, no debate."""

    EVENT: ClassVar[str] = "debate.request.v1"
    model_config = ConfigDict(frozen=True, extra="forbid")

    symbol: str
    edge_score: float
    budget_granted_usd: Decimal = Field(gt=0)
    estimated_tokens: int = Field(gt=0)
    snapshot_id: str
    forecast_summary: str = Field(
        description="Pre-computed numeric context injected into the prompt. Replaces "
        "the technical analyst reasoning through raw OHLCV arrays."
    )


class DebateVerdict(BaseModel):
    EVENT: ClassVar[str] = "debate.verdict.v1"
    model_config = ConfigDict(frozen=True, extra="forbid")

    symbol: str
    stance: Side | None = Field(description="None means the council declined to take a side")
    confidence: float = Field(ge=0.0, le=1.0)
    agent_votes: dict[str, str] = Field(description="agent name -> its stance")
    transcript_ref: str = Field(description="Fetch the full transcript from debates by trace_id")

    tokens_in: int = Field(ge=0)
    tokens_out: int = Field(ge=0)
    cost_usd_actual: Decimal = Field(ge=0)
    model: str


class ConsensusScore(BaseModel):
    """The fan-out point. This is what the desk consumes.

    The divergence rule is the highest-value line in the system: LLM consensus is
    one epistemology and it is agreeable by construction. Kronos is another, with
    no narrative bias. Agreement is meaningful. DISAGREEMENT IS A HARD VETO, not
    noise to average away.
    """

    EVENT: ClassVar[str] = "consensus.score.v1"
    model_config = ConfigDict(frozen=True, extra="forbid")

    symbol: str
    outcome: ConsensusOutcome
    action: Side | None = Field(description="None when vetoed or no trade")
    confidence: float = Field(ge=0.0, le=1.0)

    size_multiplier: float = Field(
        ge=0.0,
        le=1.0,
        description="agreement=1.0, partial=0.5, divergence=0.0, kronos_only=mandate decides",
    )

    # Derived from the sampled distribution, not from a fixed ATR multiple.
    suggested_stop: Decimal | None = None
    suggested_target: Decimal | None = None

    kronos_direction_prob_up: float = Field(ge=0.0, le=1.0)
    narrative_confidence: float | None = Field(
        default=None, description="None when the governor was exhausted (kronos_only)"
    )

    veto_reason: str | None = None


class GovernorBudget(BaseModel):
    """Spend telemetry and the degradation signal.

    On hard cap the system does NOT silently continue: it stops debating, emits
    kronos_only consensus, and alerts. The desk's mandate decides independently
    whether it accepts kronos-only signals. Default: it does not.
    """

    EVENT: ClassVar[str] = "governor.budget.v1"
    model_config = ConfigDict(frozen=True, extra="forbid")

    spent_today_usd: Decimal = Field(ge=0)
    hard_cap_usd: Decimal = Field(gt=0)
    soft_cap_pct: float = Field(ge=0.0, le=1.0, default=0.8)

    debates_today: int = Field(ge=0)
    debates_denied_today: int = Field(ge=0)

    exhausted: bool
    degraded_to_kronos_only: bool

    estimate_vs_actual_drift_pct: float | None = Field(
        default=None,
        description="Persistent drift means the estimator is broken, not that setups got complex",
    )
