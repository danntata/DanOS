"""DanOS desk.

Where a consensus becomes an order, or does not. Promotion lives in the brain;
demotion, reconciliation and L3 enforcement all live HERE, so they keep working
when the brain does not.
"""

from __future__ import annotations

from danos_desk.demotion import (
    DemotionThresholds,
    DeskObservation,
    ModeWAL,
    apply_demotion,
    evaluate,
)
from danos_desk.notify import (
    Alert,
    Notifier,
    NullNotifier,
    TelegramNotifier,
    build_notifier,
)
from danos_desk.promotion import (
    PromotionAssessment,
    PromotionCriteria,
    PromotionEvidence,
    PromotionRefused,
    assess,
    confirm_promotion,
    next_mode,
)
from danos_desk.reconcile import (
    DeskBelief,
    ReconciliationGate,
    ReconciliationResult,
    reconcile,
)
from danos_desk.service import CycleOutcome, DeskRuntime, DeskService

__version__ = "0.1.0"

__all__ = [
    "next_mode",
    "confirm_promotion",
    "assess",
    "PromotionRefused",
    "PromotionEvidence",
    "PromotionCriteria",
    "PromotionAssessment",
    "build_notifier",
    "TelegramNotifier",
    "NullNotifier",
    "Notifier",
    "Alert",
    "CycleOutcome",
    "DemotionThresholds",
    "DeskBelief",
    "DeskObservation",
    "DeskRuntime",
    "DeskService",
    "ModeWAL",
    "ReconciliationGate",
    "ReconciliationResult",
    "apply_demotion",
    "evaluate",
    "reconcile",
]
