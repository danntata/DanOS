"""DanOS decision service.

Kronos ranks everything cheaply; only the top few earn an LLM debate; the budget
decides how many "few" is. Where the two epistemologies disagree, nothing trades.
"""

from __future__ import annotations

from danos_decision.consensus import build, classify
from danos_decision.council import (
    ContraryCouncil,
    Council,
    CouncilError,
    FakeCouncil,
)
from danos_decision.governor import (
    Grant,
    GrantDecision,
    ModelPricing,
    SpendLedger,
    TokenGovernor,
)
from danos_decision.llm import LlmConfig, LlmCouncil, load_llm_config
from danos_decision.loop import (
    CycleResult,
    DebateOutcome,
    DebateSizing,
    run_cycle,
    summarize,
)
from danos_decision.ranker import (
    RankedCandidate,
    RankingPolicy,
    debated,
    kronos_only,
    rank,
)

__version__ = "0.1.0"

__all__ = [
    "ContraryCouncil",
    "Council",
    "CouncilError",
    "CycleResult",
    "DebateOutcome",
    "DebateSizing",
    "FakeCouncil",
    "Grant",
    "GrantDecision",
    "LlmConfig",
    "LlmCouncil",
    "ModelPricing",
    "RankedCandidate",
    "RankingPolicy",
    "SpendLedger",
    "TokenGovernor",
    "build",
    "classify",
    "debated",
    "kronos_only",
    "load_llm_config",
    "rank",
    "run_cycle",
    "summarize",
]
