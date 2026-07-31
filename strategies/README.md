# strategies/

Pluggable strategies. **Nothing in `packages/` or `services/` may import from here.**

That rule is the point of this directory existing. A strategy is an input to
DanOS, not a part of it. The system's job is to ingest a strategy, express it as
detectors and rules, measure it honestly, and refuse to size it beyond the
mandate. If core code ever imports a specific strategy, the system has quietly
become that strategy's implementation and can no longer be neutral about whether
it works.

The dependency direction is one-way and enforced by a test:

```
strategies/*  ──may import──►  packages/contracts
packages/*    ──MUST NOT────►  strategies/*
services/*    ──MUST NOT────►  strategies/*
```

## What lives here

| Strategy | Source | Status |
|---|---|---|
| `slk/` | `docs/Trading strats.md` | Reference ingestion |

## `slk` — the reference ingestion

SLK (Structure, Liquidity, Key level) is the **first worked example of strategy
ingestion**, not the system's trading logic. It exists to answer three questions
that every later strategy will also have to answer:

1. Can a discretionary written system be expressed as deterministic detectors?
2. Do those detectors survive contact with real bars?
3. Does the replay harness produce numbers that either support or refute the
   source's claims?

It doubles as a test fixture for the backtest engine, because it is a strategy
whose expected behaviour is documented in prose and can be checked by hand.

### What was deliberately left out

The source makes eight probability claims: 70-80% win rates (stated four
separate times), ~90% wick-sweep rotation, ~70% open-close return. **Not one has
a sample size, a period, a pair list, or a trade log behind it.** Every example
in the source is a winner narrated after the fact.

None of those numbers are encoded anywhere in the code. Doing so would launder a
guess into a constant. `KeyLevel.validity` counts the source's three binary
validity factors and returns 0-3; it does not weight them, because the source
gives no weights and inventing them would be fabrication.

The replay harness is what turns those claims into measurements on your
instruments. Until it has, they are hypotheses, and the L3 mandate governs
position size regardless of what any detector says.

## Adding a strategy

1. Create `strategies/<name>/` with its own `pyproject.toml`.
2. Add it to `[tool.uv.workspace] members` and the `dev` dependency group.
   **Not** to the root `dependencies` - core must not require it.
3. Depend on `danos-contracts` only.
4. Detectors are pure functions over `Series`. No I/O, no global state, no
   network. That is what makes them replayable and testable.
5. Encode no probability you have not measured yourself.
