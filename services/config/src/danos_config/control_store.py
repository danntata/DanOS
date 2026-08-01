"""The admin surface's half of the control channel.

INSERT AND SELECT, NOTHING ELSE - and that is enforced by the grant in
migration 006, not merely by the absence of an UPDATE in this file. The web
tier cannot mark its own request applied, cannot retract one the runner has
claimed, and cannot write the assessment it renders. Every one of those would
let the page manufacture the evidence for its own button.

The connection uses the `danos_admin` role, which cannot read `equity`,
`fills`, or `events`. The config container was previously handed the full
`danos` credential in its environment and never used it - a write-everything
password sitting in a process whose job is serving HTML.
"""

from __future__ import annotations

import logging
from typing import Any

from danos_contracts.control import ControlCommand

log = logging.getLogger("danos.config.control")

RECENT_COMMANDS = 20


class PostgresControlQueue:
    def __init__(self, pool: Any) -> None:
        self._pool = pool

    async def enqueue(self, command: ControlCommand) -> int:
        """File a request. It is not applied here and may never be applied.

        The returned id is what the page polls on, so an operator watching the
        log sees `pending -> claimed -> done` or `-> refused` with the runner's
        reason attached. A form that said "killed!" on a successful INSERT
        would be reporting that the database accepted a row.
        """
        row = await self._pool.fetchrow(
            "INSERT INTO control_commands "
            "(action, requested_by, reason, target_mode, acknowledged) "
            "VALUES ($1, $2, $3, $4, $5) RETURNING id",
            command.action.value,
            command.requested_by,
            command.reason,
            command.target_mode.value if command.target_mode else None,
            list(command.acknowledged),
        )
        log.warning(
            "control command filed: %s by %s (%s)",
            command.action.value,
            command.requested_by,
            command.reason,
        )
        return int(row["id"])

    async def recent(self, limit: int = RECENT_COMMANDS) -> list[dict[str, Any]]:
        rows = await self._pool.fetch(
            "SELECT id, requested_at, action, requested_by, reason, target_mode, "
            "acknowledged, status, completed_at, detail "
            "FROM control_commands ORDER BY requested_at DESC LIMIT $1",
            limit,
        )
        return [
            {
                "id": int(r["id"]),
                "requested_at": r["requested_at"].isoformat(),
                "action": r["action"],
                "requested_by": r["requested_by"],
                "reason": r["reason"],
                "target_mode": r["target_mode"],
                "acknowledged": list(r["acknowledged"] or ()),
                "status": r["status"],
                "completed_at": r["completed_at"].isoformat() if r["completed_at"] else None,
                # The runner's own words for why it refused. Rewriting this
                # into something friendlier would hide the one sentence that
                # explains what to fix.
                "detail": r["detail"],
            }
            for r in rows
        ]

    async def assessment(self) -> dict[str, Any] | None:
        """The desk's latest published judgement, or None if it has never
        published one.

        None, not a default. An admin page that renders "shadow, not ready"
        for a desk that has never reported is describing a system it has not
        heard from, in the same words it would use for one it has.
        """
        row = await self._pool.fetchrow(
            "SELECT ts, mode, to_mode, ready, summary, unmet, acks, evidence, "
            "killed, kill_reason FROM desk_assessment ORDER BY ts DESC LIMIT 1"
        )
        if row is None:
            return None
        return {
            "ts": row["ts"].isoformat(),
            "mode": row["mode"],
            "to_mode": row["to_mode"],
            "ready": bool(row["ready"]),
            "summary": row["summary"],
            "unmet": _json(row["unmet"]),
            "acks": _json(row["acks"]),
            "evidence": _json(row["evidence"]),
            "killed": bool(row["killed"]),
            "kill_reason": row["kill_reason"],
        }


def _json(value: Any) -> Any:
    if isinstance(value, str):
        import json

        return json.loads(value)
    return value
