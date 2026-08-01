"""mcp-desk-read: what the desk holds, is allowed to do, and has made.

READ-ONLY, and that is the entire point of it existing separately. `desk-admin`
holds set_mode, flatten_all and kill; it is an authenticated console endpoint
and is registered with no agent host, ever. This is the half a model may see.
"""

from __future__ import annotations

from typing import Any

from mcp.server.mcpserver import MCPServer
from mcp.types import ToolAnnotations

from danos_mcp.readonly import ReadOnlyDb, jsonable_dict

READ = ToolAnnotations(read_only_hint=True, destructive_hint=False)


def make_server() -> MCPServer:
    """This surface, empty. Split from `register` so the four can be
    composed into ONE registry without reaching into private internals -
    the SDK has no mount API, and `add_tool` takes a function, not a Tool.
    """
    return MCPServer(
        "danos-desk-read",
        instructions=(
            "Read-only view of the DanOS trading desk. Positions, mandate, "
            "P&L and execution mode. Nothing here can place, modify or cancel "
            "an order, or change the execution mode - those verbs live on the "
            "authenticated admin console and are deliberately not reachable "
            "from here."
        ),
    )


def register(server: MCPServer, db: ReadOnlyDb) -> MCPServer:
    """Attach this surface's tools to `server` and return it."""

    @server.tool(annotations=READ)
    async def desk_positions() -> dict[str, Any]:
        """Open positions as the BROKER reports them, plus when that was true.

        The count is read from the reconciliation record rather than a counter
        the desk maintains: a count the desk keeps is a belief, and one that
        drifted once already caused 880 consecutive false rejections.
        """
        row = await db.fetchrow(
            "SELECT ts, mode, open_positions, equity, balance FROM ("
            "  SELECT ts, mode, NULL::int AS open_positions, equity, balance"
            "  FROM equity ORDER BY ts DESC LIMIT 1"
            ") latest"
        )
        assessment = await db.fetchrow(
            "SELECT ts, evidence FROM desk_assessment ORDER BY ts DESC LIMIT 1"
        )
        if row is None:
            return {
                "known": False,
                "detail": (
                    "the desk has never reported equity. This is 'we have not "
                    "heard from it', not 'it holds nothing'."
                ),
            }
        return jsonable_dict(
            {
                "known": True,
                "as_of": row["ts"],
                "mode": row["mode"],
                "equity": row["equity"],
                "balance": row["balance"],
                "assessment_as_of": assessment["ts"] if assessment else None,
            }
        )

    @server.tool(annotations=READ)
    async def desk_mandate() -> dict[str, Any]:
        """The active risk mandate: the ceilings the desk cannot exceed.

        These are LIMITS, not targets, and the L3 validator checks every order
        against them in-path. An expired mandate stops trading, which is why
        `expires_at` is worth reading before concluding a quiet day was quiet.
        """
        row = await db.fetchrow(
            "SELECT version, expires_at, payload FROM mandates ORDER BY version DESC LIMIT 1"
        )
        if row is None:
            return {"known": False, "detail": "no mandate recorded"}
        return jsonable_dict({"known": True, **row})

    @server.tool(annotations=READ)
    async def desk_pnl(window_hours: int = 24) -> dict[str, Any]:
        """P&L over a window, as the BALANCE DELTA - never a sum over fills.

        Fills are unpaired: an open position has an entry and no exit. Adding
        them up measures money that changed hands, not money made. Returns null
        rather than zero when there are fewer than two equity samples, because
        zero is a claim that the account is flat.
        """
        hours = max(1, min(window_hours, 24 * 90))
        rows = await db.fetch(
            "SELECT ts, balance, equity, drawdown_pct FROM equity "
            "WHERE ts > now() - make_interval(hours => $1) ORDER BY ts",
            hours,
        )
        fills = await db.fetch(
            "SELECT count(*) AS n, "
            "  percentile_cont(0.5) WITHIN GROUP (ORDER BY slippage_bps) AS median_slip, "
            "  sum(fee) AS fees "
            "FROM fills WHERE ts > now() - make_interval(hours => $1)",
            hours,
        )
        stats = fills[0] if fills else {}
        if len(rows) < 2:
            return jsonable_dict(
                {
                    "window_hours": hours,
                    "pnl": None,
                    "detail": (
                        f"{len(rows)} equity sample(s) in this window; a change "
                        f"needs two. This is not a flat account."
                    ),
                    "trades": stats.get("n", 0),
                }
            )
        return jsonable_dict(
            {
                "window_hours": hours,
                "pnl": rows[-1]["balance"] - rows[0]["balance"],
                "max_drawdown_pct": max(r["drawdown_pct"] for r in rows),
                "equity_samples": len(rows),
                "trades": stats.get("n", 0),
                "median_slippage_bps": stats.get("median_slip"),
                "fees": stats.get("fees"),
            }
        )

    @server.tool(annotations=READ)
    async def desk_mode_status() -> dict[str, Any]:
        """Current execution mode, and the desk's own promotion assessment.

        `ready` means the EVIDENCE is sufficient for a human to consider - it
        is never permission to act. Promotion requires a named human and, for
        the step into real money, an explicit acknowledgement. Neither is
        reachable from here.
        """
        row = await db.fetchrow(
            "SELECT ts, mode, to_mode, ready, summary, unmet, acks, killed, kill_reason "
            "FROM desk_assessment ORDER BY ts DESC LIMIT 1"
        )
        if row is None:
            return {
                "known": False,
                "detail": (
                    "the desk has never published an assessment. Not the same "
                    "as 'not ready' - nobody has heard from it."
                ),
            }
        history = await db.fetch(
            "SELECT ts, from_mode, to_mode, promoted, trigger, human_confirmed_by "
            "FROM mode_transitions ORDER BY ts DESC LIMIT 10"
        )
        return jsonable_dict({"known": True, **row, "recent_transitions": history})

    return server


def build(db: ReadOnlyDb) -> MCPServer:
    """This surface on its own server."""
    return register(make_server(), db)
