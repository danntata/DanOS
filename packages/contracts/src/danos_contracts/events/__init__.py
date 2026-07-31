"""Every v1 event model, and the registry CI validates against.

Adding an event: define it, export it here, add it to EVENT_REGISTRY.
Changing an existing v1 model in a breaking way: DON'T. Mint v2 as a new stream.
Old events must stay replayable forever - the events table is the product.
"""

from __future__ import annotations

from pydantic import BaseModel

from danos_contracts.events.decision import (
    CandidateRanked,
    ConsensusScore,
    DebateRequest,
    DebateVerdict,
    GovernorBudget,
)
from danos_contracts.events.forecast import ForecastBenchmark, KronosForecast
from danos_contracts.events.market import MarketSnapshot, MarketStale
from danos_contracts.events.order import (
    Fill,
    OrderIntent,
    OrderRejected,
    OrderValidated,
    Reconciliation,
)
from danos_contracts.events.system import ModeTransition, SystemHealth, VaultKeyChanged

__all__ = [
    "EVENT_REGISTRY",
    "CandidateRanked",
    "ConsensusScore",
    "DebateRequest",
    "DebateVerdict",
    "Fill",
    "ForecastBenchmark",
    "GovernorBudget",
    "KronosForecast",
    "MarketSnapshot",
    "MarketStale",
    "ModeTransition",
    "OrderIntent",
    "OrderRejected",
    "OrderValidated",
    "Reconciliation",
    "SystemHealth",
    "VaultKeyChanged",
]

_MODELS: list[type[BaseModel]] = [
    MarketSnapshot,
    MarketStale,
    KronosForecast,
    ForecastBenchmark,
    CandidateRanked,
    DebateRequest,
    DebateVerdict,
    ConsensusScore,
    GovernorBudget,
    OrderIntent,
    OrderValidated,
    OrderRejected,
    Fill,
    Reconciliation,
    ModeTransition,
    SystemHealth,
    VaultKeyChanged,
]

EVENT_REGISTRY: dict[str, type[BaseModel]] = {m.EVENT: m for m in _MODELS}  # type: ignore[attr-defined]
