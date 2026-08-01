-- DanOS 006: the operator control channel, and a role that can only use it.
--
-- The admin page runs in the config container; the desk runs inside the runner.
-- They talk through this table rather than over an HTTP port on the trading
-- process, for three reasons:
--
--   THE DESK STAYS THE ONLY MUTATOR. A command is a REQUEST. Nothing here
--   changes a mode; the runner claims a row and applies it through the same
--   DeskService path that every automatic transition goes through, so the
--   promotion gate and the mode WAL cannot be walked around by a web form.
--
--   A COMMAND SURVIVES A RESTART. A kill issued while the runner is cycling
--   is still sitting here when it comes back. An HTTP call to a process that
--   is not listening is simply lost.
--
--   IT IS AUDITABLE BY CONSTRUCTION. Who asked, when, what happened, and why
--   not - in the same database as the mode transitions it caused.
--
-- `status` moves pending -> claimed -> done|refused and never backwards. A
-- refused command is KEPT: "the operator tried to promote and the gate said no"
-- is exactly the history you want when someone asks why nothing happened.

CREATE TABLE IF NOT EXISTS control_commands (
    id             BIGSERIAL PRIMARY KEY,
    requested_at   TIMESTAMPTZ NOT NULL DEFAULT now(),
    action         TEXT        NOT NULL
                   CHECK (action IN ('kill', 'rearm', 'promote', 'demote')),
    requested_by   TEXT        NOT NULL CHECK (length(trim(requested_by)) > 0),
    reason         TEXT        NOT NULL CHECK (length(trim(reason)) > 0),
    target_mode    TEXT,
    -- What the operator ticked. A promotion that crosses from simulated to
    -- real capital is refused unless the crossing is named here - by the
    -- human, not by the page.
    acknowledged   TEXT[]      NOT NULL DEFAULT '{}',
    status         TEXT        NOT NULL DEFAULT 'pending'
                   CHECK (status IN ('pending', 'claimed', 'done', 'refused')),
    claimed_at     TIMESTAMPTZ,
    completed_at   TIMESTAMPTZ,
    detail         TEXT,

    -- A promotion with no target is "one step up from wherever you are", which
    -- is a different instruction by the time it is applied if a demotion landed
    -- in between. The constraint is here as well as in the dataclass because
    -- the dataclass only guards the path that goes through Python.
    CONSTRAINT promote_names_its_target
        CHECK (action <> 'promote' OR target_mode IS NOT NULL)
);

-- The drain claims the oldest pending command first. Partial index: the table
-- is an audit log that only grows, and the queue is the handful of rows at the
-- front of it.
CREATE INDEX IF NOT EXISTS control_pending_idx
    ON control_commands (requested_at)
    WHERE status = 'pending';

CREATE INDEX IF NOT EXISTS control_recent_idx
    ON control_commands (requested_at DESC);


-- ── what the admin page is allowed to know ────────────────────────────────
--
-- The promotion assessment is computed by the DESK and written here. The admin
-- page renders this row; it does NOT recompute the judgement from raw history.
--
-- That is deliberate. If the web tier had its own copy of the gate logic, a
-- promotion could be authorised against one interpretation of the evidence and
-- applied against another - and the operator would have clicked a button that
-- said "ready" on a desk whose own assessment said otherwise. One place decides.
--
-- `killed` lives here too, so the admin page can show a disarmed desk without
-- needing to read the event log.

CREATE TABLE IF NOT EXISTS desk_assessment (
    ts          TIMESTAMPTZ NOT NULL DEFAULT now(),
    mode        TEXT        NOT NULL,
    to_mode     TEXT,
    ready       BOOLEAN     NOT NULL,
    summary     TEXT        NOT NULL,
    unmet       JSONB       NOT NULL DEFAULT '[]'::jsonb,
    -- What a human must name out loud before this step happens. NOT failures:
    -- no amount of clean trading removes "this crosses into real capital".
    -- Kept apart from `unmet` because they were the same list once, and that
    -- made `ready` permanently false for demo -> micro_live - a promotion gate
    -- that read as caution and was really a gate that could never open.
    acks        JSONB       NOT NULL DEFAULT '[]'::jsonb,
    evidence    JSONB       NOT NULL DEFAULT '{}'::jsonb,
    killed      BOOLEAN     NOT NULL DEFAULT false,
    kill_reason TEXT,

    -- `ready` is a summary of `unmet` and must never disagree with it. Without
    -- this, a bug that forgot to clear one of them puts a green "promote"
    -- button next to a list of unmet criteria.
    CONSTRAINT ready_means_nothing_unmet
        CHECK (NOT ready OR (jsonb_array_length(unmet) = 0 AND to_mode IS NOT NULL))
);

CREATE INDEX IF NOT EXISTS desk_assessment_ts_idx ON desk_assessment (ts DESC);


-- ── the admin role ────────────────────────────────────────────────────────
--
-- The config container was already being handed the full `danos` credential in
-- its environment and never using it - a write-everything password sitting in
-- the process that serves a web page. This role replaces it, and it can do
-- exactly two things: file a command, and read back what it filed.
--
-- Notably it CANNOT read `equity`, `fills`, or `events`, and cannot write
-- `desk_assessment`. The web tier renders the desk's judgement and files
-- requests against it. It cannot manufacture the evidence for its own button.

\getenv admin_pw DANOS_ADMIN_PASSWORD

\if :{?admin_pw}
\else
    \echo 'FATAL: DANOS_ADMIN_PASSWORD is not set. Run scripts/bootstrap.sh.'
    \quit 1
\endif

DO $$
BEGIN
    IF NOT EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'danos_admin') THEN
        CREATE ROLE danos_admin WITH LOGIN;
    END IF;
END
$$;

ALTER ROLE danos_admin WITH PASSWORD :'admin_pw';

REVOKE ALL ON ALL TABLES IN SCHEMA public FROM danos_admin;
REVOKE ALL ON SCHEMA public FROM danos_admin;

GRANT CONNECT ON DATABASE danos TO danos_admin;
GRANT USAGE  ON SCHEMA public TO danos_admin;

-- File a command and read the log of commands. No UPDATE: the admin surface
-- cannot mark its own request applied, and cannot retract one the runner has
-- already claimed.
GRANT SELECT, INSERT ON control_commands TO danos_admin;
GRANT USAGE ON SEQUENCE control_commands_id_seq TO danos_admin;

-- The desk's own judgement, and the history of mode changes. SELECT only:
-- the assessment is written by the runner and read by the page, never the
-- other way round.
GRANT SELECT ON desk_assessment  TO danos_admin;
GRANT SELECT ON mode_transitions TO danos_admin;

ALTER DEFAULT PRIVILEGES IN SCHEMA public REVOKE ALL ON TABLES FROM danos_admin;
