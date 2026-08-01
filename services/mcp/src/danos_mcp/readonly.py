"""The read-only spine every MCP surface sits on.

THREE INDEPENDENT LOCKS, because this is the one surface an LLM can call.

  1. THE GRANT. `danos_mcp` holds SELECT on a short list of tables and nothing
     else. A bug in this package cannot write, because the database will not
     let it. Migration 007.

  2. THE VERB CHECK. Every query goes through `select_only`, which refuses
     anything that is not a SELECT or a WITH. A grant protects the database;
     this protects against a query that a future grant widening would suddenly
     permit.

  3. THE ANNOTATION. Every tool is registered read-only and a test walks the
     registry to prove it. See guard.py.

WHY SO MUCH. §8.5 of the PRD: "An MCP tool named `set_mode` is exactly the kind
of thing a confused agent calls in the middle of a bad debate." The whole point
of splitting `mcp-desk-read` from `desk-admin` is that one of them is reachable
by a language model and the other is not. That split is only as good as the
guarantee that the reachable half cannot act.
"""

from __future__ import annotations

import logging
import os
import re
from typing import Any

log = logging.getLogger("danos.mcp.readonly")

# Leading comments and whitespace stripped, then the first keyword must be one
# of these. `WITH` is allowed because a CTE is how the more interesting reads
# are written - and PostgreSQL refuses a data-modifying CTE to a role with no
# INSERT anyway, which is lock 1 doing its job underneath lock 2.
_ALLOWED_START = re.compile(r"^\s*(?:--[^\n]*\n|\s)*(select|with)\b", re.IGNORECASE)

# Belt and braces: a statement separator lets a caller append a second
# statement to a query that started out fine. asyncpg does not multiplex
# statements in one call, but the check costs nothing and the failure it
# prevents is unrecoverable.
_FORBIDDEN = re.compile(
    r";\s*\S|\b(insert|update|delete|drop|alter|create|truncate|grant|revoke|copy)\b",
    re.IGNORECASE,
)


class NotReadOnlyError(RuntimeError):
    """A query that is not a plain read. Never reaches the database."""


def select_only(sql: str) -> str:
    """Return `sql`, or refuse it. Called on every query in this package."""
    if not _ALLOWED_START.match(sql):
        msg = f"MCP surfaces issue SELECT only; refusing: {sql.strip()[:60]!r}"
        raise NotReadOnlyError(msg)
    if _FORBIDDEN.search(sql):
        msg = f"refusing a query containing a mutating keyword: {sql.strip()[:60]!r}"
        raise NotReadOnlyError(msg)
    return sql


class ReadOnlyDb:
    """A pool that will only run reads.

    Holds the DSN rather than a live pool at construction so importing a
    server does not require a database - the tool registry must be walkable in
    a test process with nothing running.
    """

    def __init__(self, dsn: str | None = None) -> None:
        self._dsn = dsn if dsn is not None else os.environ.get("DANOS_MCP_DSN", "")
        self._pool: Any = None

    @property
    def configured(self) -> bool:
        return bool(self._dsn)

    async def pool(self) -> Any:
        if not self._dsn:
            # NAMED, not guessed. A default localhost DSN would connect to
            # whatever is listening and answer questions about the wrong
            # database - which for a forensic surface is worse than an error.
            msg = "DANOS_MCP_DSN is not set; the MCP surfaces have no database"
            raise RuntimeError(msg)
        if self._pool is None:
            import asyncpg

            self._pool = await asyncpg.create_pool(self._dsn, min_size=1, max_size=4)
        return self._pool

    async def fetch(self, sql: str, *args: Any) -> list[dict[str, Any]]:
        pool = await self.pool()
        rows = await pool.fetch(select_only(sql), *args)
        return [dict(r) for r in rows]

    async def fetchrow(self, sql: str, *args: Any) -> dict[str, Any] | None:
        pool = await self.pool()
        row = await pool.fetchrow(select_only(sql), *args)
        return dict(row) if row is not None else None

    async def close(self) -> None:
        if self._pool is not None:
            await self._pool.close()
            self._pool = None


def jsonable_dict(value: dict[str, Any]) -> dict[str, Any]:
    """`jsonable` for a mapping, typed as one.

    The tools return dicts and mypy will not take `Any` for that - and a
    `# type: ignore` on fourteen returns would be fourteen places to stop
    reading a real error.
    """
    out = jsonable(value)
    assert isinstance(out, dict)
    return out


def jsonable(value: Any) -> Any:
    """Decimals as STRINGS, datetimes as ISO.

    A model reading `"balance": 10000.1` cannot tell whether the third decimal
    is real. Money crosses this boundary as text for the same reason it crosses
    every other boundary in DanOS as text.
    """
    from datetime import datetime
    from decimal import Decimal

    if isinstance(value, Decimal):
        return str(value)
    if isinstance(value, datetime):
        return value.isoformat()
    if isinstance(value, dict):
        return {k: jsonable(v) for k, v in value.items()}
    if isinstance(value, list | tuple):
        return [jsonable(v) for v in value]
    return value
