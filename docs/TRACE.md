# `danos trace`

Every event DanOS emits carries a trace id. One decision — one symbol, one
tick — has exactly one, from the bars it was made on through to the fill.

```
danos trace 01KYZK0WF34FB052F3EZ275AYB
```

```
XAUUSD · 3 events · 55s end to end

21:17:30  market.snapshot.v1     data@0.1.0
              500 bars of 5m, last close 4046.55
    +18s  forecast.kronos.v1     forecast@0.1.0
              p50 4091.1506  up 100%  dispersion 0.003752  30 samples
    +36s  consensus.score.v1     runner@0.1.0
              AGREEMENT  buy  confidence 0.975  size x0.963

chain stops at consensus.score.v1; next would be order.intent.v1
```

That last line is usually why you opened it. A chain that stops is the
finding — here the desk is in shadow, so no order was ever intended.

## Connecting to the database

The CLI refuses to guess a DSN. A default `localhost:5432` would connect to
whatever happens to be listening and report "no events" for a trace that
exists, which is the most misleading answer available.

From the repo root:

```bash
export DANOS_DB_URL="postgresql://danos:$(grep '^DANOS_DB_PASSWORD=' .env | cut -d= -f2-)@127.0.0.1:5432/danos"
```

Then `danos trace <id>` works for the rest of the shell session.

## Finding a trace id

From the dashboard: **Mission Control → the decisions table → click a row.**
The drawer shows the same chain and the id is in its header.

From the database, most recent first:

```bash
docker compose exec timescale psql -U danos -d danos -c "SELECT ts, trace_id, event, payload->>'symbol' FROM events ORDER BY ts DESC LIMIT 20;"
```

## `--json`

For piping into anything else. Exits non-zero on an empty trace, so a
monitoring check that greps for a stage cannot silently always pass.

```bash
danos trace <id> --json | jq '.[] | select(.event == "order.rejected.v1")'
```

## What the stages mean

| Event | Means |
|---|---|
| `market.snapshot.v1` | bars fetched and stored; everything downstream points at this id |
| `forecast.kronos.v1` | the quantitative half — p50, direction probability, dispersion |
| `market.stale.v1` | no forecast for this symbol. **Not** a neutral forecast |
| `consensus.score.v1` | the decision, including a `DIVERGENCE` veto |
| `order.intent.v1` | what the desk wanted to do |
| `order.validated.v1` | the mandate allowed it |
| `order.rejected.v1` | the mandate refused it, with a machine-readable reason |
| `fill.v1` | the venue executed it, with slippage against the expected price |
| `mode.transition.v1` | a demotion or a confirmed promotion |

A trace that ends at `order.rejected.v1` is **complete**, not truncated — the
system decided not to trade and said why. The CLI does not report those as
stopping short.
