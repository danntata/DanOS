"""What must never appear on an MCP surface, and how that is enforced.

PRD §8.5, verbatim: "MCP exists to let LLM agents call functions. Anything that
moves money or changes execution mode is therefore disqualified from an MCP
surface by construction."

The split it describes:

    mcp-desk-read   (MCP, agent-reachable)
        positions | mandate | pnl | mode_status

    desk-admin      (NOT MCP - authenticated console endpoint only)
        set_mode | flatten_all | kill | edit_mandate | set_quota

This module is the second half of that sentence made executable. A convention
that admin verbs "are not exposed" is a convention someone breaks in a hurry;
`assert_read_only` walks the live tool registry and fails the build.

IT CHECKS TWO THINGS, because either alone is defeatable:

  THE ANNOTATION, which an MCP host may show the user and which a reviewer
  reads. A tool that mutates and claims read_only_hint is lying to the client.

  THE NAME, against the actual verbs from the PRD. A tool called `set_mode`
  that correctly declares itself destructive is still a tool called `set_mode`
  on a surface a confused agent can reach mid-debate.
"""

from __future__ import annotations

from typing import Any

# The admin verbs, from PRD §8.5. Matched as substrings of the tool name, so
# `desk_set_mode` and `admin_kill` are caught as readily as the bare verb.
FORBIDDEN_VERBS = (
    "set_mode",
    "promote",
    "demote",
    "flatten",
    "kill",
    "rearm",
    "edit_mandate",
    "set_quota",
    "place",
    "order",
    "cancel",
    "modify",
    "write",
    "delete",
    "update",
    "insert",
)


class ForbiddenToolError(RuntimeError):
    """A tool that must not exist on an agent-reachable surface."""


async def assert_read_only(server: Any) -> list[str]:
    """Walk a live server's registry. Raises on the first violation.

    Returns the tool names it checked, so a caller can assert the surface is
    not accidentally EMPTY - a guard that passes because there is nothing to
    guard is the failure mode this whole codebase keeps finding.
    """
    tools = await server.list_tools()
    names: list[str] = []

    for tool in tools:
        name = tool.name
        names.append(name)

        annotations = getattr(tool, "annotations", None)
        if annotations is None or annotations.read_only_hint is not True:
            msg = (
                f"tool {name!r} is not declared read-only. Every MCP surface in "
                f"DanOS is a window; if this tool needs to act, it belongs on "
                f"the authenticated admin console, not here."
            )
            raise ForbiddenToolError(msg)

        if annotations.destructive_hint is True:
            msg = f"tool {name!r} declares itself destructive and is on an MCP surface"
            raise ForbiddenToolError(msg)

        lowered = name.lower()
        for verb in FORBIDDEN_VERBS:
            if verb in lowered:
                msg = (
                    f"tool {name!r} contains the admin verb {verb!r}. PRD §8.5: "
                    f"anything that moves money or changes execution mode is "
                    f"disqualified from an MCP surface by construction."
                )
                raise ForbiddenToolError(msg)

    return names
