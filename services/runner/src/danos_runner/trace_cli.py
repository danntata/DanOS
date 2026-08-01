"""`danos trace <trace_id>` - the full decision chain in the terminal.

    $ danos trace 01KYZK0WF34FB0
    XAUUSD · 3 events · 54s end to end

    21:17:31  market.snapshot.v1   data@0.1.0
              300 bars of 5m, last close 4051.11
       +36s   forecast.kronos.v1   forecast@0.1.0
              p50 4058.20  up 78%  dispersion 0.019  30 samples
       +18s   consensus.score.v1   runner@0.1.0
              AGREEMENT  buy  confidence 0.90  size x1.00

WHY A CLI AND NOT JUST THE DASHBOARD. The moment you need this most is the
moment the dashboard is the thing that is broken, or you are on a phone over
ssh, or the answer needs to go into an incident note as text. It reads the
same `events` table the drawer reads, over the same index, so the two cannot
disagree about what happened.

IT PRINTS WHAT IT FOUND AND NOTHING ELSE. No inferred "and then the order was
placed" for a chain that stops at the consensus - a chain that stops IS the
finding, and the most common reason to open this is that something did not
happen. The summary line says how many events there were, so a short chain
looks short rather than complete.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import os
import sys
from datetime import datetime
from typing import Any

# The stages of a decision, in the order they must occur. Used ONLY to render
# a missing-stage hint; the events themselves are always shown in timestamp
# order, because the record is the record.
EXPECTED_CHAIN = [
    "market.snapshot.v1",
    "forecast.kronos.v1",
    "consensus.score.v1",
    "order.intent.v1",
    "order.validated.v1",
    "fill.v1",
]

# Terminal colour, only when attached to one. A pipe into a file or an incident
# note should get plain text, not escape codes.
_TTY = sys.stdout.isatty()


def _c(code: str, text: str) -> str:
    return f"\033[{code}m{text}\033[0m" if _TTY else text


def DIM(s: str) -> str:  # noqa: N802 - these read as constants at the call site
    return _c("2", s)


def BOLD(s: str) -> str:  # noqa: N802
    return _c("1", s)


def RED(s: str) -> str:  # noqa: N802
    return _c("31", s)


def GREEN(s: str) -> str:  # noqa: N802
    return _c("32", s)


def YELLOW(s: str) -> str:  # noqa: N802
    return _c("33", s)


def summarise(event: str, payload: dict[str, Any]) -> str:
    """One line per event, in the vocabulary of that event.

    A generic key dump would technically be complete and useless - the point of
    this tool is reading a chain at a glance, and every stage has two or three
    numbers that matter and a dozen that do not.
    """
    p = payload

    def g(*keys: str) -> Any:
        for k in keys:
            if p.get(k) is not None:
                return p[k]
        return None

    def num(*keys: str, places: int = 4) -> str:
        """Round for reading. A dispersion printed as 0.0012784997702998053
        is nineteen significant figures of a number nobody needs past four,
        and it pushes the rest of the line off the terminal.

        The FULL value is always one `--json` away; this view is for the eye.
        """
        value = g(*keys)
        if value is None:
            return "?"
        try:
            return f"{float(value):.{places}g}"
        except (TypeError, ValueError):
            return str(value)

    match event:
        case "market.snapshot.v1":
            return (
                f"{g('bar_count', 'bars') or '?'} bars of {g('timeframe') or '?'}, "
                f"last close {g('last_close') or '?'}"
            )
        case "forecast.kronos.v1":
            prob = g("direction_prob_up")
            return (
                f"p50 {num('p50', places=8)}  "
                f"up {f'{float(prob):.0%}' if prob is not None else '?'}  "
                f"dispersion {num('dispersion')}  {g('sample_count')} samples"
            )
        case "consensus.score.v1":
            outcome = str(g("outcome") or "?").upper()
            veto = g("veto_reason")
            line = (
                f"{outcome}  {g('action') or '-'}  confidence {num('confidence', places=3)}  "
                f"size x{num('size_multiplier', places=3)}"
            )
            return f"{line}\n              {RED('veto: ' + str(veto))}" if veto else line
        case "order.intent.v1" | "order.validated.v1":
            return f"{g('side')} {g('volume')} {g('symbol')} stop {g('stop_loss') or '-'}"
        case "order.rejected.v1":
            return RED(f"{g('reason')}: {g('detail') or ''}".strip().rstrip(":"))
        case "fill.v1":
            return GREEN(
                f"filled {g('volume')} @ {g('fill_price')} "
                f"(expected {g('expected_price')}, slip {num('slippage_bps', places=3)}bps)"
            )
        case "market.stale.v1":
            return YELLOW(f"STALE: {g('reason')}")
        case "mode.transition.v1":
            arrow = f"{g('from_mode')} -> {g('to_mode')}"
            return YELLOW(f"{arrow}  {g('trigger') or ''}".strip())
        case _:
            # Unknown event: show the whole payload rather than nothing. A new
            # event type must not become invisible in the forensic view.
            return DIM(json.dumps(p, default=str)[:160])


def render(trace_id: str, rows: list[dict[str, Any]]) -> str:
    if not rows:
        # noqa on the hint below: it is help TEXT that happens to contain SQL,
        # not a query this process runs. The only query here is parameterised.
        hint = "SELECT trace_id, event FROM events ORDER BY ts DESC LIMIT 20;"  # noqa: S608
        return (
            f"no events for trace {BOLD(trace_id)}\n"
            f"  Trace ids are per SYMBOL per tick. Copy one from the dashboard's\n"
            f"  decisions table, or:\n"
            f"    {hint}\n"
        )

    first = _parse(rows[0]["ts"])
    last = _parse(rows[-1]["ts"])
    span = (last - first).total_seconds()
    symbol = next(
        (r["payload"].get("symbol") for r in rows if r["payload"].get("symbol")), "?"
    )

    out = [
        f"{BOLD(str(symbol))} · {len(rows)} events · {span:.0f}s end to end",
        "",
    ]

    previous: datetime | None = None
    for row in rows:
        ts = _parse(row["ts"])
        # Absolute time for the first event, deltas after it: the gap between
        # stages is what you are reading for, and six absolute timestamps make
        # you do the subtraction yourself.
        if previous is None:
            when = ts.strftime("%H:%M:%S")
        else:
            when = f"+{(ts - previous).total_seconds():.0f}s"
        out.append(f"{when:>8}  {row['event']:<22} {DIM(row['producer'])}")
        out.append(f"              {summarise(row['event'], row['payload'])}")
        previous = ts

    # WHERE IT STOPPED, if it stopped early. The most common reason to open
    # this tool is that something did not happen, and "the chain ends at
    # consensus" is the answer - but it is only visible if you know what was
    # supposed to come next.
    seen = {r["event"] for r in rows}
    reached = [s for s in EXPECTED_CHAIN if s in seen]
    if reached:
        idx = EXPECTED_CHAIN.index(reached[-1])
        if idx + 1 < len(EXPECTED_CHAIN) and "order.rejected.v1" not in seen:
            out += [
                "",
                DIM(
                    f"chain stops at {reached[-1]}; next would be "
                    f"{EXPECTED_CHAIN[idx + 1]}"
                ),
            ]
    return "\n".join(out) + "\n"


def _parse(ts: Any) -> datetime:
    return ts if isinstance(ts, datetime) else datetime.fromisoformat(str(ts))


async def fetch(dsn: str, trace_id: str) -> list[dict[str, Any]]:
    """The same query the dashboard's drawer runs, over the same index."""
    import asyncpg

    conn = await asyncpg.connect(dsn)
    try:
        rows = await conn.fetch(
            "SELECT ts, event, producer, payload FROM events WHERE trace_id = $1 ORDER BY ts",
            trace_id,
        )
    finally:
        await conn.close()

    out: list[dict[str, Any]] = []
    for r in rows:
        payload = r["payload"]
        if isinstance(payload, str):
            payload = json.loads(payload)
        out.append(
            {
                "ts": r["ts"],
                "event": r["event"],
                "producer": r["producer"],
                "payload": payload,
            }
        )
    return out


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="danos trace",
        description="Print every event sharing one trace id, in order.",
    )
    parser.add_argument("trace_id", help="from the dashboard, or the events table")
    parser.add_argument(
        "--dsn",
        default=os.environ.get("DANOS_DB_URL", ""),
        help="defaults to $DANOS_DB_URL",
    )
    parser.add_argument("--json", action="store_true", help="raw events, for piping")
    args = parser.parse_args(argv)

    if not args.dsn:
        # Named, not guessed. A default localhost DSN would connect to whatever
        # happens to be on 5432 and report "no events" for a trace that exists.
        print(
            "no database: set DANOS_DB_URL or pass --dsn\n"
            "  see docs/TRACE.md for the one-liner that builds it from .env",
            file=sys.stderr,
        )
        return 2

    rows = asyncio.run(fetch(args.dsn, args.trace_id))

    if args.json:
        print(json.dumps(rows, default=str, indent=2))
        # Still an error exit for an empty trace, so a script can branch on it.
        return 0 if rows else 1

    print(render(args.trace_id, rows), end="")
    return 0 if rows else 1


if __name__ == "__main__":  # pragma: no cover
    sys.exit(main())
