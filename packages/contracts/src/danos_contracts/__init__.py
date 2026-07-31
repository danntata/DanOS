"""DanOS shared contracts.

Every service imports these. Nine services hand-rolling the same envelope is how
schema drift happens, and drift in this system is silent: a consumer that cannot
parse an event either crashes loudly (fine) or drops it quietly (not fine). The
events table is the product, so silently dropped events destroy the thing being built.
"""

from __future__ import annotations

from danos_contracts.enums import (
    AssetClass,
    ConsensusOutcome,
    DemotionTrigger,
    ExecutionMode,
    HealthState,
    OrderType,
    RejectReason,
    Side,
)
from danos_contracts.envelope import Envelope, new_id, new_trace, utcnow
from danos_contracts.events import EVENT_REGISTRY
from danos_contracts.mandate import DeskState, Mandate, SymbolRule

__version__ = "0.1.0"

__all__ = [
    "EVENT_REGISTRY",
    "AssetClass",
    "ConsensusOutcome",
    "DemotionTrigger",
    "DeskState",
    "Envelope",
    "ExecutionMode",
    "HealthState",
    "Mandate",
    "OrderType",
    "RejectReason",
    "Side",
    "SymbolRule",
    "new_id",
    "new_trace",
    "utcnow",
]
