"""mcp-forecast: what the model said, and what its numbers mean.

The PRD's tool list for this server includes `forecast_symbol(...)`, which
would run inference on demand. IT IS NOT HERE, and that is a deliberate
departure worth stating rather than quietly making:

  Inference is ~30 sequential forward passes per call on a CPU box shared with
  the desk. An agent that calls it in a loop - which is the normal failure mode
  of an agent with a tool - starves the tick that actually trades. The runner
  already forecasts every symbol every cycle and stores the result, so the
  on-demand version buys a fresher number at the cost of the thing that uses it.

  `forecast_latest` returns the real forecast from the last cycle, with its
  age, so a model can see for itself whether it is stale rather than being
  handed a fresh one it did not know it needed.

If on-demand forecasting is wanted later it belongs behind the same governor
that gates debates, not on an unmetered surface.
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
        "danos-forecast",
        instructions=(
            "Read-only view of the Kronos forecaster's output. Returns stored "
            "forecasts with their age; does not run inference on demand."
        ),
    )


def register(server: MCPServer, db: ReadOnlyDb) -> MCPServer:
    """Attach this surface's tools to `server` and return it."""

    @server.tool(annotations=READ)
    async def forecast_latest(symbol: str) -> dict[str, Any]:
        """The most recent stored forecast for a symbol, WITH ITS AGE.

        Age is returned rather than left implicit because a forecast is a
        perishable claim - the desk refuses orders on one older than 15
        minutes, and a model reasoning about a two-hour-old p50 should know
        that is what it is holding.
        """
        row = await db.fetchrow(
            "SELECT ts, symbol, model, horizon_bars, sample_count, "
            "  p10, p50, p90, direction_prob_up, expected_move_pct, dispersion, "
            "  edge_score, EXTRACT(EPOCH FROM (now() - ts)) AS age_seconds "
            "FROM forecasts WHERE symbol = $1 ORDER BY ts DESC LIMIT 1",
            symbol,
        )
        if row is None:
            return {
                "known": False,
                "symbol": symbol,
                "detail": (
                    "no forecast stored for this symbol. Either it is not in "
                    "the universe, or every attempt went stale - check "
                    "market.stale.v1 events."
                ),
            }
        age = float(row["age_seconds"])
        return jsonable_dict(
            {
                "known": True,
                **row,
                "stale_for_trading": age > 900,
                "note": "the desk refuses orders on a forecast older than 900s",
            }
        )

    @server.tool(annotations=READ)
    async def explain_dispersion(symbol: str) -> dict[str, Any]:
        """What this symbol's dispersion means for sizing, in its own terms.

        Dispersion is the coefficient of variation across sampled terminal
        prices - spread relative to level, so it is comparable between XAUUSD
        at 4050 and EURUSD at 1.15. It is the FIRST input to position sizing:
        the desk takes dispersion-based size and mandate-based size and uses
        the smaller.

        A dispersion of exactly 0.0 is not confidence, it is a bug: it means
        every sampled path was identical, which the sampler asserts against.
        """
        row = await db.fetchrow(
            "SELECT ts, dispersion, sample_count, direction_prob_up, expected_move_pct "
            "FROM forecasts WHERE symbol = $1 ORDER BY ts DESC LIMIT 1",
            symbol,
        )
        if row is None:
            return {"known": False, "symbol": symbol}

        history = await db.fetchrow(
            "SELECT avg(dispersion) AS mean, min(dispersion) AS low, max(dispersion) AS high "
            "FROM forecasts WHERE symbol = $1 AND ts > now() - interval '7 days'",
            symbol,
        )
        dispersion = float(row["dispersion"])
        mean = float(history["mean"]) if history and history["mean"] else None

        if dispersion == 0.0:
            reading = (
                "ZERO - every sampled path was identical. This is a sampler "
                "fault, not certainty, and the desk should be refusing to size."
            )
        elif mean is None:
            reading = "no history yet to compare against"
        elif dispersion > mean * 1.5:
            reading = "wide against this symbol's own 7-day norm - sizing will shrink"
        elif dispersion < mean * 0.5:
            reading = "tight against its 7-day norm - sizing will be at the mandate cap"
        else:
            reading = "typical for this symbol over the last 7 days"

        return jsonable_dict(
            {
                "known": True,
                "symbol": symbol,
                **row,
                "seven_day_mean": history["mean"] if history else None,
                "seven_day_range": [history["low"], history["high"]] if history else None,
                "reading": reading,
            }
        )

    @server.tool(annotations=READ)
    async def model_info() -> dict[str, Any]:
        """Which model produced the stored forecasts, and how it is sampled.

        The sampling detail matters: Kronos's own `predict(sample_count=k)`
        averages the sample dimension away and returns ONE mean path. DanOS
        calls it k times at sample_count=1 and keeps the paths, because a
        dispersion computed from a mean path is exactly 0.0 and every
        downstream consumer would keep working on a number that is wrong.
        """
        rows = await db.fetch(
            "SELECT model, count(*) AS forecasts, max(ts) AS latest, "
            "  avg(sample_count) AS mean_samples, avg(horizon_bars) AS mean_horizon "
            "FROM forecasts GROUP BY model ORDER BY max(ts) DESC"
        )
        return jsonable_dict(
            {
                "models": rows,
                "sampling": (
                    "repeated single-path calls, not one batched call - see "
                    "danos_forecast.kronos for why"
                ),
            }
        )

    return server


def build(db: ReadOnlyDb) -> MCPServer:
    """This surface on its own server."""
    return register(make_server(), db)
