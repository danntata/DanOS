-- DanOS 002: continuous aggregates.
--
-- Grafana reads these, never the raw hypertables. Rolling up 5-minute bars into
-- hourly and daily views on every dashboard refresh is how a dashboard becomes
-- the reason your box is slow.

-- ─────────────────────────────────────────────────────────────────────────────
-- candles_1h
-- ─────────────────────────────────────────────────────────────────────────────
CREATE MATERIALIZED VIEW IF NOT EXISTS candles_1h
WITH (timescaledb.continuous) AS
SELECT
    time_bucket('1 hour', ts) AS bucket,
    symbol,
    venue,
    first(open, ts)  AS open,
    max(high)        AS high,
    min(low)         AS low,
    last(close, ts)  AS close,
    sum(volume)      AS volume
FROM candles
WHERE timeframe = '5m'
GROUP BY bucket, symbol, venue
WITH NO DATA;

SELECT add_continuous_aggregate_policy('candles_1h',
    start_offset => INTERVAL '3 days',
    end_offset   => INTERVAL '1 hour',
    schedule_interval => INTERVAL '1 hour',
    if_not_exists => TRUE);

-- ─────────────────────────────────────────────────────────────────────────────
-- equity_daily: the curve the operator actually looks at
-- ─────────────────────────────────────────────────────────────────────────────
CREATE MATERIALIZED VIEW IF NOT EXISTS equity_daily
WITH (timescaledb.continuous) AS
SELECT
    time_bucket('1 day', ts) AS bucket,
    mode,
    first(equity, ts) AS open_equity,
    last(equity, ts)  AS close_equity,
    min(equity)       AS low_equity,
    max(equity)       AS high_equity,
    max(drawdown_pct) AS max_drawdown_pct
FROM equity
GROUP BY bucket, mode
WITH NO DATA;

SELECT add_continuous_aggregate_policy('equity_daily',
    start_offset => INTERVAL '7 days',
    end_offset   => INTERVAL '1 hour',
    schedule_interval => INTERVAL '1 hour',
    if_not_exists => TRUE);

-- ─────────────────────────────────────────────────────────────────────────────
-- spend_daily: feeds the budget gauge and the estimate-vs-actual drift panel.
-- Persistent drift means the estimator is broken, not that setups got complex.
-- ─────────────────────────────────────────────────────────────────────────────
CREATE MATERIALIZED VIEW IF NOT EXISTS spend_daily
WITH (timescaledb.continuous) AS
SELECT
    time_bucket('1 day', ts) AS bucket,
    service,
    model,
    count(*)          AS calls,
    sum(tokens_in)    AS tokens_in,
    sum(tokens_out)   AS tokens_out,
    sum(usd_est)      AS usd_est,
    sum(usd_actual)   AS usd_actual
FROM token_spend
GROUP BY bucket, service, model
WITH NO DATA;

SELECT add_continuous_aggregate_policy('spend_daily',
    start_offset => INTERVAL '7 days',
    end_offset   => INTERVAL '10 minutes',
    schedule_interval => INTERVAL '10 minutes',
    if_not_exists => TRUE);

-- ─────────────────────────────────────────────────────────────────────────────
-- slippage_daily: the demotion trigger's evidence base, and half of the
-- demo -> micro-live promotion gate.
-- ─────────────────────────────────────────────────────────────────────────────
CREATE MATERIALIZED VIEW IF NOT EXISTS slippage_daily
WITH (timescaledb.continuous) AS
SELECT
    time_bucket('1 day', ts) AS bucket,
    mode,
    symbol,
    count(*)          AS fill_count,
    avg(slippage_bps) AS avg_slippage_bps,
    max(slippage_bps) AS max_slippage_bps,
    min(slippage_bps) AS min_slippage_bps,
    stddev(slippage_bps) AS stddev_slippage_bps
-- Deliberately no percentile_agg: that needs timescaledb_toolkit, which is not in
-- the base image. `fills` is small, uncompressed and permanently hot, so median
-- and p95 are computed with percentile_cont against the raw table when needed.
FROM fills
GROUP BY bucket, mode, symbol
WITH NO DATA;

SELECT add_continuous_aggregate_policy('slippage_daily',
    start_offset => INTERVAL '7 days',
    end_offset   => INTERVAL '10 minutes',
    schedule_interval => INTERVAL '10 minutes',
    if_not_exists => TRUE);
