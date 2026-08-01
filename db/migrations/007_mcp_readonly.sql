-- DanOS 007: the role behind the agent-reachable surfaces.
--
-- PRD §8.5: "MCP exists to let LLM agents call functions. Anything that moves
-- money or changes execution mode is therefore disqualified from an MCP
-- surface by construction."
--
-- The package enforces that twice already - every tool is annotated read-only
-- and a test walks the registry, and every query passes a SELECT-only check.
-- This is the third lock, and the only one that holds when the other two have
-- a bug: SELECT is all this role can do, so a mutating query fails in the
-- database rather than succeeding in the application.
--
-- WHAT IT DELIBERATELY CANNOT SEE:
--
--   vault_audit        which secrets exist and when they changed. A model
--                      does not need the shape of the credential store, and
--                      an agent-reachable surface is the last place to leak it.
--   control_commands   the operator's own kill and promotion requests. Reading
--                      them is harmless; the row is a short step from a tool
--                      that files them, and this role should make that step
--                      impossible rather than merely unimplemented.
--   candles            hundreds of thousands of rows nothing here queries. A
--                      grant that is not needed is a grant that is not made.

\getenv mcp_pw DANOS_MCP_PASSWORD

\if :{?mcp_pw}
\else
    \echo 'FATAL: DANOS_MCP_PASSWORD is not set. Run scripts/bootstrap.sh.'
    \quit 1
\endif

DO $$
BEGIN
    IF NOT EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'danos_mcp') THEN
        CREATE ROLE danos_mcp WITH LOGIN;
    END IF;
END
$$;

ALTER ROLE danos_mcp WITH PASSWORD :'mcp_pw';

-- Explicitly revoke first: a role that already existed from an earlier run
-- must not silently keep a wider grant than this file describes.
REVOKE ALL ON ALL TABLES IN SCHEMA public FROM danos_mcp;
REVOKE ALL ON SCHEMA public FROM danos_mcp;

GRANT CONNECT ON DATABASE danos TO danos_mcp;
GRANT USAGE  ON SCHEMA public TO danos_mcp;

-- The forensic record, and the projections built from it.
GRANT SELECT ON events           TO danos_mcp;  -- traces, divergences
GRANT SELECT ON forecasts        TO danos_mcp;  -- mcp-forecast
GRANT SELECT ON debates          TO danos_mcp;  -- mcp-council
GRANT SELECT ON token_spend      TO danos_mcp;  -- mcp-governor
GRANT SELECT ON equity           TO danos_mcp;  -- mcp-desk-read: pnl
GRANT SELECT ON fills            TO danos_mcp;  -- mcp-desk-read: slippage, fees
GRANT SELECT ON mandates         TO danos_mcp;  -- mcp-desk-read: the ceilings
GRANT SELECT ON mode_transitions TO danos_mcp;  -- mcp-desk-read: mode history
GRANT SELECT ON desk_assessment  TO danos_mcp;  -- mcp-desk-read: mode status

-- A table added later must not become readable by accident. This is the
-- pattern from 004, and it is the reason 005 had to exist - which is exactly
-- how it is supposed to work.
ALTER DEFAULT PRIVILEGES IN SCHEMA public REVOKE ALL ON TABLES FROM danos_mcp;
