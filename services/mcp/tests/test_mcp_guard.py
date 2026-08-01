"""The one property these surfaces exist to have: they cannot act.

PRD §8.5 splits `mcp-desk-read` from `desk-admin` precisely because one is
reachable by a language model and the other is not. That split is worth exactly
as much as the guarantee that the reachable half is inert - so this file tries
to break it rather than confirming it.
"""

from __future__ import annotations

import pytest
from danos_mcp import ReadOnlyDb, assert_read_only, build_all
from danos_mcp.guard import FORBIDDEN_VERBS, ForbiddenToolError
from danos_mcp.readonly import NotReadOnlyError, select_only
from mcp.server.mcpserver import MCPServer
from mcp.types import ToolAnnotations

DB = ReadOnlyDb("")


class TestEverySurfaceIsInert:
    async def test_all_four_surfaces_pass(self) -> None:
        for name, server in build_all(DB).items():
            tools = await assert_read_only(server)
            assert tools, f"{name} registered no tools"

    async def test_the_surfaces_are_not_accidentally_empty(self) -> None:
        """A guard that passes because there is nothing to guard is the exact
        failure this codebase keeps finding. Named counts, so deleting a tool
        is a decision rather than an accident."""
        counts = {name: len(await assert_read_only(s)) for name, s in build_all(DB).items()}
        assert counts == {
            "desk-read": 4,
            "governor": 3,
            "forecast": 3,
            "council": 4,
        }

    async def test_every_tool_carries_a_description(self) -> None:
        """The description is what the model reads to decide whether to call
        it. An undocumented tool on a financial surface gets called wrongly."""
        for server in build_all(DB).values():
            for tool in await server.list_tools():
                assert tool.description, f"{tool.name} has no description"


class TestTheGuardActuallyBites:
    """Each of these registers a tool that SHOULD be refused. Without them the
    guard is a function nobody has watched fail."""

    async def test_an_unannotated_tool_is_refused(self) -> None:
        server = MCPServer("probe")

        @server.tool()
        async def innocent_looking() -> str:
            """No annotation at all."""
            return "x"

        with pytest.raises(ForbiddenToolError, match="not declared read-only"):
            await assert_read_only(server)

    async def test_a_tool_declaring_itself_destructive_is_refused(self) -> None:
        server = MCPServer("probe")

        @server.tool(annotations=ToolAnnotations(read_only_hint=True, destructive_hint=True))
        async def honest_but_dangerous() -> str:
            """Declares both, which is a contradiction worth catching."""
            return "x"

        with pytest.raises(ForbiddenToolError):
            await assert_read_only(server)

    @pytest.mark.parametrize("verb", ["set_mode", "flatten", "kill", "place", "edit_mandate"])
    async def test_an_admin_verb_is_refused_even_when_honestly_annotated(
        self, verb: str
    ) -> None:
        """THE CASE THAT MATTERS. A tool that only READS the kill switch but is
        called `kill_status` is one rename away from a tool that pulls it, on a
        surface a confused agent reaches mid-debate. The name is part of the
        contract with the model."""
        server = MCPServer("probe")

        async def handler() -> str:
            return "x"

        server.add_tool(
            handler,
            name=f"desk_{verb}",
            description="reads only, honestly",
            annotations=ToolAnnotations(read_only_hint=True, destructive_hint=False),
        )
        with pytest.raises(ForbiddenToolError, match=verb):
            await assert_read_only(server)

    def test_the_forbidden_list_covers_the_PRD_verbs(self) -> None:
        """§8.5 names them: set_mode | flatten_all | kill | edit_mandate |
        set_quota. If the PRD list and this list drift, the guard is checking
        something else."""
        for verb in ("set_mode", "flatten", "kill", "edit_mandate", "set_quota"):
            assert verb in FORBIDDEN_VERBS


class TestQueriesCannotMutate:
    @pytest.mark.parametrize(
        "sql",
        [
            "UPDATE equity SET balance = 0",
            "DELETE FROM fills",
            "INSERT INTO control_commands (action) VALUES ('kill')",
            "DROP TABLE events",
            "TRUNCATE fills",
            "GRANT ALL ON events TO danos_mcp",
        ],
    )
    def test_a_mutating_statement_never_reaches_the_database(self, sql: str) -> None:
        with pytest.raises(NotReadOnlyError):
            select_only(sql)

    def test_a_statement_smuggled_after_a_semicolon_is_refused(self) -> None:
        """asyncpg does not multiplex statements, so this is belt and braces -
        but the failure it prevents is unrecoverable and the check is free."""
        with pytest.raises(NotReadOnlyError):
            select_only("SELECT 1; DROP TABLE events")

    @pytest.mark.parametrize(
        "sql",
        [
            "CALL some_procedure()",
            "SET ROLE postgres",
            "VACUUM events",
            "NOTIFY channel, 'payload'",
            "DO $$ BEGIN PERFORM 1; END $$",
        ],
    )
    def test_a_statement_THE_KEYWORD_LIST_DOES_NOT_KNOW_is_still_refused(
        self, sql: str
    ) -> None:
        """The two checks must not overlap completely, or one of them is
        decoration.

        Every obvious mutation - UPDATE, DELETE, DROP - trips the keyword list,
        so disabling the "must start with SELECT" check passed the whole suite.
        These trip only that check: CALL runs arbitrary procedure code, SET
        ROLE is a privilege escalation, and neither word is a mutation keyword.
        An allowlist of what IS permitted is the lock; a denylist of what is
        not is the second opinion.
        """
        with pytest.raises(NotReadOnlyError):
            select_only(sql)

    def test_a_plain_select_passes(self) -> None:
        assert select_only("SELECT ts FROM equity ORDER BY ts DESC LIMIT 1")

    def test_a_cte_passes(self) -> None:
        """WITH is how the more interesting reads are written."""
        assert select_only("WITH x AS (SELECT 1) SELECT * FROM x")

    def test_a_leading_comment_does_not_smuggle_anything_past(self) -> None:
        assert select_only("-- a comment\nSELECT 1")
        with pytest.raises(NotReadOnlyError):
            select_only("-- a comment\nDELETE FROM fills")


class TestTheDatabaseIsNamedNotGuessed:
    async def test_an_unconfigured_db_refuses_rather_than_defaulting(self) -> None:
        """A default localhost DSN would connect to whatever is listening and
        answer questions about the wrong database - which on a forensic surface
        is worse than an error."""
        db = ReadOnlyDb("")
        assert db.configured is False
        with pytest.raises(RuntimeError, match="DANOS_MCP_DSN"):
            await db.pool()


class TestSerialisation:
    def test_money_crosses_as_a_string(self) -> None:
        """A model reading 10000.1 cannot tell whether the third decimal is
        real. Money crosses this boundary as text like every other."""
        from decimal import Decimal

        from danos_mcp.readonly import jsonable

        assert jsonable({"balance": Decimal("10000.10")}) == {"balance": "10000.10"}

    def test_nested_values_are_converted_too(self) -> None:
        from decimal import Decimal

        from danos_mcp.readonly import jsonable

        out = jsonable({"rows": [{"usd": Decimal("0.05")}]})
        assert out == {"rows": [{"usd": "0.05"}]}
