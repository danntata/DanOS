"""Serve the MCP surfaces over stdio.

ONE PROCESS, FOUR SERVERS. They are four independent MCPServer objects - four
registries, four instruction strings, four things to reason about separately -
but a box chosen for being cheap does not need four containers to answer
questions it is not being asked most of the time.

`DANOS_MCP_SURFACE` picks one. An MCP host that wants them separate gets them
separate; the default composes all four into one registry so `claude mcp add`
is a single line.

THE GUARD RUNS AT STARTUP, not only in CI. A tool that acquired a mutating verb
between the test run and the deploy would otherwise be live. It refuses to
serve rather than serving something it cannot vouch for.
"""

from __future__ import annotations

import asyncio
import logging
import os
import sys

from mcp.server.mcpserver import MCPServer

from danos_mcp import ReadOnlyDb, assert_read_only, build_all

log = logging.getLogger("danos.mcp")


async def _compose(db: ReadOnlyDb) -> MCPServer:
    """One registry holding every surface's tools, each verified first.

    Each module REGISTERS onto a shared server rather than being merged after
    the fact. The SDK has no mount API and `add_tool` takes a function rather
    than a Tool, so merging would mean reaching into `_tool_manager` - and a
    composition that depends on a private attribute breaks silently on an SDK
    upgrade, on the surface whose whole job is being trustworthy.
    """
    from danos_mcp import council, desk, forecast, governor

    combined = MCPServer(
        "danos",
        instructions=(
            "Read-only access to a running DanOS trading system: the desk's "
            "positions and mandate, the token budget, stored forecasts, and "
            "council transcripts. NOTHING here can place an order, change the "
            "execution mode, or alter the mandate - those live on an "
            "authenticated console that is deliberately not an MCP surface."
        ),
    )
    for module in (desk, governor, forecast, council):
        module.register(combined, db)

    checked = await assert_read_only(combined)
    if not checked:
        # A registry that ended up empty would pass every check by having
        # nothing to check - the failure this codebase keeps finding.
        msg = "the composed MCP surface registered no tools"
        raise RuntimeError(msg)
    return combined


async def _serve() -> int:
    logging.basicConfig(
        level=os.environ.get("DANOS_LOG_LEVEL", "INFO"),
        format="%(asctime)s %(levelname)s %(name)s: %(message)s",
        # stderr: stdout IS the protocol channel on a stdio transport, and a
        # log line written there corrupts the stream.
        stream=sys.stderr,
    )

    db = ReadOnlyDb()
    if not db.configured:
        print(
            "FATAL: DANOS_MCP_DSN is not set. The MCP surfaces read the event "
            "log directly and will not guess a connection.",
            file=sys.stderr,
        )
        return 2

    surface = os.environ.get("DANOS_MCP_SURFACE", "").strip()
    if surface:
        servers = build_all(db)
        if surface not in servers:
            print(
                f"FATAL: unknown DANOS_MCP_SURFACE {surface!r}; "
                f"one of: {', '.join(sorted(servers))}",
                file=sys.stderr,
            )
            return 2
        server = servers[surface]
        await assert_read_only(server)
    else:
        server = await _compose(db)

    tools = await server.list_tools()
    log.info("serving %s read-only tools over stdio", len(tools))
    await server.run_stdio_async()
    return 0


def main() -> int:
    return asyncio.run(_serve())


if __name__ == "__main__":  # pragma: no cover
    sys.exit(main())
