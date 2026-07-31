# DanOS — TODOS

Deferred work, captured with enough context to pick up cold months from now.
Source: `/plan-eng-review` 2026-07-30 (REV2 of the PRD).

---

## T-001 — Systematic chaos / fault-injection suite

**Status:** deferred, revisit after M6
**Depends on:** M3 (desk + degraded paths), M5 (MT5 bridge)
**Files:** `tests/chaos/`

**What:** a fault-injection suite that deliberately breaks running components and asserts
the documented degraded behaviour actually happens.

**Why:** PRD §11.1 specifies seven degraded behaviours — orphan state, kronos-only
degradation, spool-then-halt, forecast-staleness demotion, consumer-lag backpressure,
bridge-staleness demotion, and desk-down isolation. Every one of those code paths runs
*only* during an incident. That makes them the least exercised code in the system and the
most likely to be broken, and they are exactly the code you are relying on when things have
already gone wrong. The failure compounds: the mechanism meant to contain an incident
becomes part of it.

**Already covered without this** (required success criteria, ship regardless):
- Brain-kill drill with an open position → M3, criterion 7
- Restore-from-backup drill → M6, criterion 8

**Still uncovered, and what this TODO adds:**
- Redis killed mid-cycle → desks see orphan, no duplicate orders on recovery
- TimescaleDB spool saturated → pipeline HALTS rather than dropping audit events
- Wine terminal crash → MT5 bridge reconnect, staleness demotion fires
- `council` stalled (slow debates) → consumer-lag backpressure sheds cycles, no stall
- Data-provider rate-limit storm → failover, no silent data loss
- Governor exhausted mid-debate → clean degrade, no half-spent budget state

**Pros:** converts seven written assertions into seven exercised paths; finds these bugs on
a quiet Tuesday instead of during a drawdown.

**Cons:** real work (~1 week human / ~1 day CC); fault injection needs careful teardown or
it leaves the test environment dirty; a few scenarios are fiddly to trigger deterministically.

**Where to start:** the spool-saturation case. It is the one where the failure mode is
silent data loss in the table the PRD calls "the product," and it is the easiest to trigger
(shrink the spool limit in test config and flood it).

---

## Resolved during review — not TODOs, do not re-open

These came up as candidates and were folded into the plan instead of deferred:

- **Local mode WAL for orphaned demotions** → built in M3 alongside `desk/reconcile.py`.
  Desk writes mode to a local JSON file first, Timescale second; on recovery the more
  restrictive of the two wins.
- **Kronos latency fallback ladder** → written into PRD §22. Ordered dials: narrow
  watchlist → lengthen cadence → tier the universe → Kronos-mini. Never cut `sample_count`
  below ~20 first.
