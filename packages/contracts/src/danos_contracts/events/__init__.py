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
    MarketContext,
    NewsItem,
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
    "MarketContext",
    "NewsItem",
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

# EVENTS ONLY. `MarketContext` and `NewsItem` are exported for callers but are
# deliberately NOT here: they are value objects carried inside DebateRequest,
# not things that appear on the bus with their own trace. The registry maps an
# event name to its model, and a member without an EVENT breaks it loudly -
# which is how this list stays honest about what an event is.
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
