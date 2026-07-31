-- DanOS 001: schema, hypertables, retention.
--
-- Design note that matters more than the rest of this file:
--
--   `events` is simultaneously (a) the highest-volume write path, (b) the
--   permanent record that is never deleted, and (c) the target of the single
--   most important read query in the system: WHERE trace_id = ?.
--
--   So it gets its OWN indexing and compression policy, different from the bulk
--   time-series tables. compress_segmentby can only be set on the table; changing
--   it later means rewriting every chunk. Get it right here or pay for it forever.

CREATE EXTENSION IF NOT EXISTS timescaledb;

-- ─────────────────────────────────────────────────────────────────────────────
-- events: THE AUDIT LOG. The product. Never delete from this table.
-- Everything else can be rebuilt from it.
-- ─────────────────────────────────────────────────────────────────────────────
CREATE TABLE IF NOT EXISTS events (
    ts          TIMESTAMPTZ NOT NULL,
    id          TEXT        NOT NULL,
    event       TEXT        NOT NULL,
    trace_id    TEXT        NOT NULL,
    producer    TEXT        NOT NULL,
    payload     JSONB       NOT NULL
);

SELECT create_hypertable('events', by_range('ts'), if_not_exists => TRUE);

-- The forensic key. Without this, the trace view scans a table that grows forever.
CREATE INDEX IF NOT EXISTS events_trace_idx ON events (trace_id, ts);
CREATE INDEX IF NOT EXISTS events_event_idx ON events (event, ts DESC);
CREATE UNIQUE INDEX IF NOT EXISTS events_id_idx ON events (id, ts);

ALTER TABLE events SET (
    timescaledb.compress,
    timescaledb.compress_segmentby = 'trace_id',   -- keeps compressed chunks searchable
    timescaledb.compress_orderby   = 'ts DESC'
);

-- 90 days, NOT 7. This is the table you actually query, and you query it about
-- trades from months ago, which is precisely when compression would hurt.
SELECT add_compression_policy('events', INTERVAL '90 days', if_not_exists => TRUE);
-- NO retention policy. Ever.

-- ─────────────────────────────────────────────────────────────────────────────
-- candles: bulk time-series. Aggressive compression is correct here.
-- The bus carries a snapshot_id pointer; the bars live here.
-- ─────────────────────────────────────────────────────────────────────────────
CREATE TABLE IF NOT EXISTS candles (
    ts          TIMESTAMPTZ NOT NULL,
    symbol      TEXT        NOT NULL,
    venue       TEXT        NOT NULL,
    timeframe   TEXT        NOT NULL,
    open        NUMERIC     NOT NULL,
    high        NUMERIC     NOT NULL,
    low         NUMERIC     NOT NULL,
    close       NUMERIC     NOT NULL,
    volume      NUMERIC     NOT NULL,
    snapshot_id TEXT,
    PRIMARY KEY (symbol, timeframe, venue, ts)
);

SELECT create_hypertable('candles', by_range('ts'), if_not_exists => TRUE);
CREATE INDEX IF NOT EXISTS candles_snapshot_idx ON candles (snapshot_id) WHERE snapshot_id IS NOT NULL;

ALTER TABLE candles SET (
    timescaledb.compress,
    timescaledb.compress_segmentby = 'symbol, timeframe',
    timescaledb.compress_orderby   = 'ts DESC'
);
SELECT add_compression_policy('candles', INTERVAL '7 days', if_not_exists => TRUE);

-- ─────────────────────────────────────────────────────────────────────────────
-- forecasts
-- ─────────────────────────────────────────────────────────────────────────────
CREATE TABLE IF NOT EXISTS forecasts (
    ts                  TIMESTAMPTZ NOT NULL,
    trace_id            TEXT        NOT NULL,
    snapshot_id         TEXT        NOT NULL,
    symbol              TEXT        NOT NULL,
    model               TEXT        NOT NULL,
    horizon_bars        INT         NOT NULL,
    sample_count        INT         NOT NULL,
    p10                 NUMERIC     NOT NULL,
    p50                 NUMERIC     NOT NULL,
    p90                 NUMERIC     NOT NULL,
    low_p05             NUMERIC     NOT NULL,
    high_p95            NUMERIC     NOT NULL,
    direction_prob_up   DOUBLE PRECISION NOT NULL,
    expected_move_pct   DOUBLE PRECISION NOT NULL,
    dispersion          DOUBLE PRECISION NOT NULL,
    regime              TEXT,
    edge_score          DOUBLE PRECISION NOT NULL,
    latency_ms          INT         NOT NULL
);

SELECT create_hypertable('forecasts', by_range('ts'), if_not_exists => TRUE);
CREATE INDEX IF NOT EXISTS forecasts_trace_idx  ON forecasts (trace_id);
CREATE INDEX IF NOT EXISTS forecasts_symbol_idx ON forecasts (symbol, ts DESC);

ALTER TABLE forecasts SET (
    timescaledb.compress,
    timescaledb.compress_segmentby = 'symbol',
    timescaledb.compress_orderby   = 'ts DESC'
);
SELECT add_compression_policy('forecasts', INTERVAL '30 days', if_not_exists => TRUE);

-- ─────────────────────────────────────────────────────────────────────────────
-- fills: permanent. Feeds slippage stats and the promotion gates.
-- ─────────────────────────────────────────────────────────────────────────────
CREATE TABLE IF NOT EXISTS fills (
    ts              TIMESTAMPTZ NOT NULL,
    trace_id        TEXT        NOT NULL,
    symbol          TEXT        NOT NULL,
    side            TEXT        NOT NULL,
    volume          NUMERIC     NOT NULL,
    fill_price      NUMERIC     NOT NULL,
    expected_price  NUMERIC     NOT NULL,
    slippage_bps    DOUBLE PRECISION NOT NULL,
    broker_order_id TEXT        NOT NULL,
    broker          TEXT        NOT NULL,
    account_login   TEXT        NOT NULL,
    fee             NUMERIC     NOT NULL,
    mode            TEXT        NOT NULL
);

SELECT create_hypertable('fills', by_range('ts'), if_not_exists => TRUE);
CREATE INDEX IF NOT EXISTS fills_trace_idx ON fills (trace_id);
CREATE INDEX IF NOT EXISTS fills_mode_idx  ON fills (mode, ts DESC);
-- No compression, no retention. Small table, permanently hot.

-- ─────────────────────────────────────────────────────────────────────────────
-- equity curve
-- ─────────────────────────────────────────────────────────────────────────────
CREATE TABLE IF NOT EXISTS equity (
    ts           TIMESTAMPTZ NOT NULL,
    balance      NUMERIC     NOT NULL,
    equity       NUMERIC     NOT NULL,
    margin_used  NUMERIC     NOT NULL,
    drawdown_pct DOUBLE PRECISION NOT NULL,
    mode         TEXT        NOT NULL
);
SELECT create_hypertable('equity', by_range('ts'), if_not_exists => TRUE);

-- ─────────────────────────────────────────────────────────────────────────────
-- token_spend: the governor's ledger. Estimate vs actual drift lives here.
-- ─────────────────────────────────────────────────────────────────────────────
CREATE TABLE IF NOT EXISTS token_spend (
    ts          TIMESTAMPTZ NOT NULL,
    trace_id    TEXT        NOT NULL,
    service     TEXT        NOT NULL,
    model       TEXT        NOT NULL,
    tokens_in   INT         NOT NULL,
    tokens_out  INT         NOT NULL,
    usd_est     NUMERIC     NOT NULL,
    usd_actual  NUMERIC
);
SELECT create_hypertable('token_spend', by_range('ts'), if_not_exists => TRUE);
CREATE INDEX IF NOT EXISTS token_spend_trace_idx ON token_spend (trace_id);

-- ─────────────────────────────────────────────────────────────────────────────
-- Plain tables (not time-series)
-- ─────────────────────────────────────────────────────────────────────────────
CREATE TABLE IF NOT EXISTS mandates (
    version     INT PRIMARY KEY,
    yaml        TEXT        NOT NULL,
    active      BOOLEAN     NOT NULL DEFAULT FALSE,
    expires_at  TIMESTAMPTZ NOT NULL,
    created_at  TIMESTAMPTZ NOT NULL DEFAULT now()
);
-- Versioned, never mutated in place. Exactly one row may be active.
CREATE UNIQUE INDEX IF NOT EXISTS mandates_one_active ON mandates (active) WHERE active;

CREATE TABLE IF NOT EXISTS mode_transitions (
    id                SERIAL PRIMARY KEY,
    ts                TIMESTAMPTZ NOT NULL DEFAULT now(),
    from_mode         TEXT        NOT NULL,
    to_mode           TEXT        NOT NULL,
    promoted          BOOLEAN     NOT NULL,
    trigger           TEXT,
    metrics           JSONB       NOT NULL DEFAULT '{}'::jsonb,
    human_confirmed_by TEXT,
    while_orphaned    BOOLEAN     NOT NULL DEFAULT FALSE
);

-- Promotion REQUIRES a human. Enforced in the schema, not just in code, because
-- this is the constraint that stands between the machine and real money.
ALTER TABLE mode_transitions DROP CONSTRAINT IF EXISTS promotion_needs_human;
ALTER TABLE mode_transitions ADD CONSTRAINT promotion_needs_human
    CHECK (NOT promoted OR human_confirmed_by IS NOT NULL);

CREATE TABLE IF NOT EXISTS debates (
    trace_id    TEXT PRIMARY KEY,
    ts          TIMESTAMPTZ NOT NULL DEFAULT now(),
    symbol      TEXT        NOT NULL,
    transcript  JSONB       NOT NULL,
    verdict     TEXT,
    confidence  DOUBLE PRECISION,
    cost_usd    NUMERIC     NOT NULL
);

CREATE TABLE IF NOT EXISTS strategies (
    id            SERIAL PRIMARY KEY,
    name          TEXT NOT NULL UNIQUE,
    source_nl     TEXT,
    generated_code TEXT,
    backtest      JSONB,
    status        TEXT NOT NULL DEFAULT 'draft',
    created_at    TIMESTAMPTZ NOT NULL DEFAULT now()
);

-- Vault audit. NAMES AND TIMESTAMPS ONLY. There is deliberately no value column,
-- no prefix column, and no hash column - a leaked key in an append-only table
-- that is never deleted would be permanent.
CREATE TABLE IF NOT EXISTS vault_audit (
    id          SERIAL PRIMARY KEY,
    ts          TIMESTAMPTZ NOT NULL DEFAULT now(),
    key_name    TEXT        NOT NULL,
    key_group   TEXT        NOT NULL,
    action      TEXT        NOT NULL CHECK (action IN ('set', 'replaced', 'cleared')),
    validated   BOOLEAN
);
