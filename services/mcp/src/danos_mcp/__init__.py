"""Read-only MCP surfaces over the DanOS event log.

Four servers, per PRD §8.5 - and the split that matters is not between the
four, it is between all of them and `desk-admin`. These are windows. The verbs
that move money or change execution mode live on an authenticated console and
are registered with no agent host, ever.
"""

from __future__ import annotations

from typing import TYPE_CHECKING

from danos_mcp.guard import ForbiddenToolError, assert_read_only
from danos_mcp.readonly import NotReadOnlyError, ReadOnlyDb, select_only

if TYPE_CHECKING:
    from mcp.server.mcpserver import MCPServer

__all__ = [
    "ForbiddenToolError",
    "NotReadOnlyError",
    "ReadOnlyDb",
    "assert_read_only",
    "build_all",
    "select_only",
]


def build_all(db: ReadOnlyDb) -> dict[str, MCPServer]:
    """Every surface, by name. Imported lazily so the guard tests can walk one
    server without pulling the others' dependencies."""
    from danos_mcp import council, desk, forecast, governor

    return {
        "desk-read": desk.build(db),
        "governor": governor.build(db),
        "forecast": forecast.build(db),
        "council": council.build(db),
    }
