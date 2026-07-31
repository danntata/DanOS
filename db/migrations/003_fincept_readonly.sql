-- DanOS 003: read-only role for Fincept Terminal.
--
-- Fincept is licensed AGPL-3.0 + commercial, and its terms specifically restrict
-- CLONING, FORKING and MODIFYING. So DanOS does none of those three. It does not
-- import Fincept, does not read Fincept's own SQLite files, does not live in the
-- compose file, and is not in CI.
--
-- The integration runs the other way round: Fincept connects to DanOS as a plain
-- Postgres data source, using one of its 100+ connectors, and reads these views.
-- It is a viewer of DanOS, not a component of it.
--
--   DanOS TimescaleDB ──(SELECT only, over Tailscale)──► Fincept Terminal
--
-- This role can read curated views and NOTHING else. No tables directly, no
-- credentials, no writes, no order path. If Fincept is ever compromised or
-- misbehaves, the worst it can do is read numbers it was already shown.

-- ─────────────────────────────────────────────────────────────────────────────
-- Curated views. Deliberately narrow: no vault_audit, no mandates, no debates
-- (transcripts can quote prompts), no token_spend.
-- ─────────────────────────────────────────────────────────────────────────────

CREATE OR REPLACE VIEW v_fincept_candles AS
SELECT ts, symbol, venue, timeframe, open, high, low, close, volume
FROM candles;

CREATE OR REPLACE VIEW v_fincept_forecasts AS
SELECT ts, symbol, model, horizon_bars, p10, p50, p90,
       direction_prob_up, expected_move_pct, dispersion, regime, edge_score
FROM forecasts;

CREATE OR REPLACE VIEW v_fincept_fills AS
SELECT ts, symbol, side, volume, fill_price, expected_price,
       slippage_bps, fee, mode
FROM fills;
-- NOTE: broker_order_id and account_login are excluded. An account number is an
-- identifier worth keeping out of a third-party client's reach.

CREATE OR REPLACE VIEW v_fincept_equity AS
SELECT ts, balance, equity, margin_used, drawdown_pct, mode
FROM equity;

CREATE OR REPLACE VIEW v_fincept_mode AS
SELECT ts, from_mode, to_mode, promoted, trigger, while_orphaned
FROM mode_transitions;
-- human_confirmed_by excluded: it is a person's name, not market data.

-- ─────────────────────────────────────────────────────────────────────────────
-- The role. Password is set by bootstrap.sh from the vault, never hardcoded.
-- ─────────────────────────────────────────────────────────────────────────────
DO $$
BEGIN
    IF NOT EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'fincept_ro') THEN
        CREATE ROLE fincept_ro LOGIN;
    END IF;
END
$$;

-- Explicitly revoke everything first, then grant only the views.
REVOKE ALL ON ALL TABLES IN SCHEMA public FROM fincept_ro;
REVOKE ALL ON SCHEMA public FROM fincept_ro;

GRANT USAGE ON SCHEMA public TO fincept_ro;
GRANT SELECT ON
    v_fincept_candles,
    v_fincept_forecasts,
    v_fincept_fills,
    v_fincept_equity,
    v_fincept_mode
TO fincept_ro;

-- Future tables must NOT be readable by default. New data is opt-in.
ALTER DEFAULT PRIVILEGES IN SCHEMA public REVOKE ALL ON TABLES FROM fincept_ro;
