"""DanOS Mission Control.

A window over the audit log, not a second control plane. Read-only by
construction: no route here mutates anything, and a test walks the route table
to keep it that way.
"""

from __future__ import annotations

from danos_dashboard.app import create_app, snapshot_to_json
from danos_dashboard.page import render_page
from danos_dashboard.readmodel import (
    BudgetState,
    DashboardSource,
    DecisionRow,
    DeskState,
    Reading,
    Snapshot,
    SymbolFreshness,
)
from danos_dashboard.sources import FakeSource, TimescaleSource

__version__ = "0.1.0"

__all__ = [
    "BudgetState",
    "DashboardSource",
    "DecisionRow",
    "DeskState",
    "FakeSource",
    "Reading",
    "Snapshot",
    "SymbolFreshness",
    "TimescaleSource",
    "create_app",
    "render_page",
    "snapshot_to_json",
]
