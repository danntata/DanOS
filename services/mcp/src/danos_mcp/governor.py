"""mcp-governor: what the token budget has been spent on.

READ-ONLY, and the PRD says so explicitly in the tool table: `budget_status`,
`spend_history` (read-only). There is no `set_quota` here and there will not
be one - a model that can raise its own budget has no budget.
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
        "danos-governor",
        instructions=(
            "Read-only view of the DanOS token budget: what has been spent, on "
            "what, and how good the estimator is. The quota itself is set in "
            "configuration and cannot be changed from here."
        ),
    )


def register(server: MCPServer, db: ReadOnlyDb) -> MCPServer:
    """Attach this surface's tools to `server` and return it."""

    @server.tool(annotations=READ)
    async def budget_status() -> dict[str, Any]:
        """Today's spend, and how far the ESTIMATOR has drifted from reality.

        Drift is the interesting number. The governor grants a debate against
        an ESTIMATE and corrects against the actual afterwards; a large drift
        means the estimator is wrong, not that the setups were unusual. A
        wildly optimistic estimator is how a daily cap gets blown through.
        """
        row = await db.fetchrow(
            "SELECT count(*) AS debates, "
            "  COALESCE(sum(usd_est), 0) AS estimated, "
            "  COALESCE(sum(COALESCE(usd_actual, usd_est)), 0) AS spent "
            "FROM token_spend WHERE ts >= date_trunc('day', now())"
        )
        assert row is not None  # count(*) always returns a row
        estimated = float(row["estimated"])
        spent = float(row["spent"])
        drift = None if estimated == 0 else ((spent - estimated) / estimated) * 100.0
        return jsonable_dict(
            {
                "debates_today": row["debates"],
                "estimated_usd": row["estimated"],
                "spent_usd": row["spent"],
                # None, not 0.0. No debates means no drift to report, and a
                # confident 0% would read as a perfectly calibrated estimator.
                "estimate_drift_pct": drift,
                "note": (
                    "the cap itself is configuration, not stored here - see "
                    "DANOS_TOKEN_CAP_USD"
                ),
            }
        )

    @server.tool(annotations=READ)
    async def spend_history(days: int = 7) -> dict[str, Any]:
        """Daily spend, by model, over the last `days`.

        Broken out by model because the cheapest way to blow a budget is a
        config change that silently switched provider.
        """
        window = max(1, min(days, 365))
        rows = await db.fetch(
            "SELECT date_trunc('day', ts) AS day, model, count(*) AS debates, "
            "  sum(tokens_in) AS tokens_in, sum(tokens_out) AS tokens_out, "
            "  sum(COALESCE(usd_actual, usd_est)) AS usd "
            "FROM token_spend WHERE ts > now() - make_interval(days => $1) "
            "GROUP BY 1, 2 ORDER BY 1 DESC, 6 DESC",
            window,
        )
        return jsonable_dict({"days": window, "rows": rows})

    @server.tool(annotations=READ)
    async def spend_for_trace(trace_id: str) -> dict[str, Any]:
        """What one decision cost. Joins to `danos trace <id>`.

        A debate that cost ten times its neighbours is worth reading the
        transcript of, and this is how you find it.
        """
        rows = await db.fetch(
            "SELECT ts, service, model, tokens_in, tokens_out, usd_est, usd_actual "
            "FROM token_spend WHERE trace_id = $1 ORDER BY ts",
            trace_id,
        )
        if not rows:
            return {
                "trace_id": trace_id,
                "spend": [],
                "detail": (
                    "no spend recorded for this trace. Either no debate ran - "
                    "kronos-only, or the governor denied it - or the id is wrong."
                ),
            }
        return jsonable_dict({"trace_id": trace_id, "spend": rows})

    return server


def build(db: ReadOnlyDb) -> MCPServer:
    """This surface on its own server."""
    return register(make_server(), db)
