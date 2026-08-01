-- DanOS 004: read-only role for Mission Control.
--
-- The dashboard reads the audit log directly, so it needs SELECT on `events` -
-- which the Fincept role in 003 deliberately does NOT have. Two different
-- viewers with two different needs get two different roles rather than one
-- role widened until it satisfies both. A grant that is convenient for
-- everybody is a grant that protects nobody.
--
-- What this role can do:      SELECT on events, and the curated views.
-- What it cannot do:          INSERT, UPDATE, DELETE, anything at all to
--                             mandates, vault_audit, or the order path.
--
-- The route table in services/dashboard has no mutating verb and a test
-- enforces that. THIS FILE IS THE SECOND LOCK. Application-level read-only is
-- a promise; a database grant is a guarantee, and the pane that shows the
-- operator everything is exactly where you want both.

-- The password comes from the ENVIRONMENT, never from this file. A password
-- committed to a migration is a password in git, in every clone, and in every
-- backup of the repo. \getenv needs psql 16+, which the pinned image provides.
\getenv dashboard_pw DANOS_DASHBOARD_PASSWORD

\if :{?dashboard_pw}
\else
    \echo 'FATAL: DANOS_DASHBOARD_PASSWORD is not set. Run scripts/bootstrap.sh.'
    \quit 1
\endif

DO $$
BEGIN
    IF NOT EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'danos_dashboard') THEN
        CREATE ROLE danos_dashboard WITH LOGIN;
    END IF;
END
$$;

ALTER ROLE danos_dashboard WITH PASSWORD :'dashboard_pw';

-- Explicitly revoke first. A role that already existed from an earlier run must
-- not silently keep a wider grant than this file describes.
REVOKE ALL ON ALL TABLES IN SCHEMA public FROM danos_dashboard;
REVOKE ALL ON SCHEMA public FROM danos_dashboard;

GRANT CONNECT ON DATABASE danos TO danos_dashboard;
GRANT USAGE ON SCHEMA public TO danos_dashboard;

-- The audit log. This is the whole point of the role.
GRANT SELECT ON events TO danos_dashboard;

-- Curated views are safe to share with a second reader.
GRANT SELECT ON v_fincept_candles TO danos_dashboard;
GRANT SELECT ON v_fincept_forecasts TO danos_dashboard;

-- A table added later must not become readable by accident. New tables default
-- to no access for this role, and adding one here is a deliberate act.
ALTER DEFAULT PRIVILEGES IN SCHEMA public REVOKE ALL ON TABLES FROM danos_dashboard;
