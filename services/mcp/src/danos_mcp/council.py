"""mcp-council: what the debate said, and who was in the room.

The PRD's tool list includes `convene_debate(symbol, context)`. IT IS NOT HERE,
and this is the departure worth arguing rather than quietly making.

  §8.5's own reasoning for keeping admin verbs off MCP is that "an MCP tool
  named set_mode is exactly the kind of thing a confused agent calls in the
  middle of a bad debate". `convene_debate` fails the same test for the same
  reason: it SPENDS REAL MONEY, it is unmetered from here, and an agent calling
  a tool in a loop is the normal failure of an agent with a tool - not an
  exotic one.

  The token governor exists precisely to sit in front of that spend, and it
  lives in the runner's process with a daily ledger. A second, unmetered path
  to the same spend would make the governor a suggestion.

  So this surface reads debates the desk actually convened, which is what an
  agent investigating a decision needs. If on-demand debate is wanted, it
  belongs behind the governor - and then it is a spend verb on an
  agent-reachable surface, which is a decision to take deliberately.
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
        "danos-council",
        instructions=(
            "Read-only view of the narrative council's debates: transcripts, "
            "verdicts and cost. Does not convene new debates - that spends "
            "money and is gated by the token governor in the runner."
        ),
    )


def register(server: MCPServer, db: ReadOnlyDb) -> MCPServer:
    """Attach this surface's tools to `server` and return it."""

    @server.tool(annotations=READ)
    async def get_transcript(trace_id: str) -> dict[str, Any]:
        """The full debate for one decision, by trace id.

        The trace id is the same one `danos trace` takes and the same one the
        dashboard's decisions table shows, so a transcript can always be tied
        back to the bars it was argued over.
        """
        row = await db.fetchrow(
            "SELECT trace_id, ts, symbol, transcript, verdict, confidence, cost_usd "
            "FROM debates WHERE trace_id = $1",
            trace_id,
        )
        if row is None:
            return {
                "known": False,
                "trace_id": trace_id,
                "detail": (
                    "no debate for this trace. Either the decision was "
                    "kronos-only - no council configured, or the governor "
                    "denied the spend - or the id is wrong."
                ),
            }
        return jsonable_dict({"known": True, **row})

    @server.tool(annotations=READ)
    async def recent_debates(limit: int = 20, symbol: str | None = None) -> dict[str, Any]:
        """Recent debates, newest first, with verdict and cost.

        Cost is included because an outlier is the cheapest signal that a
        prompt or a provider changed underneath you.
        """
        count = max(1, min(limit, 200))
        if symbol:
            rows = await db.fetch(
                "SELECT trace_id, ts, symbol, verdict, confidence, cost_usd "
                "FROM debates WHERE symbol = $1 ORDER BY ts DESC LIMIT $2",
                symbol,
                count,
            )
        else:
            rows = await db.fetch(
                "SELECT trace_id, ts, symbol, verdict, confidence, cost_usd "
                "FROM debates ORDER BY ts DESC LIMIT $1",
                count,
            )
        return jsonable_dict({"debates": rows, "count": len(rows)})

    @server.tool(annotations=READ)
    async def divergences(limit: int = 20) -> dict[str, Any]:
        """Decisions where the narrative and the quantitative DISAGREED.

        A divergence is a hard veto, not an average - the desk refuses rather
        than splitting the difference, because a half-conviction trade is the
        one nobody can explain afterwards. These are the most informative rows
        in the system: each is a case where one half of the machine stopped
        the other.
        """
        count = max(1, min(limit, 200))
        rows = await db.fetch(
            "SELECT ts, trace_id, payload->>'symbol' AS symbol, "
            "  payload->>'veto_reason' AS veto_reason, "
            "  (payload->>'kronos_direction_prob_up')::float AS kronos_prob_up, "
            "  (payload->>'narrative_confidence')::float AS narrative_confidence "
            "FROM events WHERE event = 'consensus.score.v1' "
            "  AND payload->>'outcome' = 'divergence' "
            "ORDER BY ts DESC LIMIT $1",
            count,
        )
        return jsonable_dict({"divergences": rows, "count": len(rows)})

    @server.tool(annotations=READ)
    async def agent_roster() -> dict[str, Any]:
        """Which model the council runs on, and what it is asked to produce.

        The council returns a STANCE or abstains. An abstention and a failure
        are different outcomes and are kept different all the way through: an
        abstention means the model looked and had no view, a failure means it
        never answered. Collapsing them would let a bad API key authorise
        half-size trades.
        """
        rows = await db.fetch(
            "SELECT model, count(*) AS debates, max(ts) AS latest, "
            "  avg(usd_est) AS mean_est_usd "
            "FROM token_spend WHERE service = 'council' GROUP BY model "
            "ORDER BY max(ts) DESC"
        )
        return jsonable_dict(
            {
                "models": rows,
                "outcomes": {
                    "agreement": "narrative and quantitative point the same way",
                    "partial": "the council abstained; sized down, not vetoed",
                    "divergence": "they disagree - a hard veto, never an average",
                    "kronos_only": "the council FAILED or was not configured",
                },
            }
        )

    return server


def build(db: ReadOnlyDb) -> MCPServer:
    """This surface on its own server."""
    return register(make_server(), db)
