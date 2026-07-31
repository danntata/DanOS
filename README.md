# DanOS

A lightweight trading OS. Four open-source engines behind one auditable pipeline,
one operator, FX and metals via MT5.

**Status: M0 complete.** Foundation, contracts, database and credential vault are
built and tested. No trading logic yet. It cannot place an order.

---

## What this is

```
OpenBB ──► Kronos ──► TradingAgents ──► consensus ──► L3 validator ──► MT5 / replay
(data)     (forecast   (debate)         (blend +      (the ONLY        (execution)
            + gate)                      divergence)   enforcement)
```

Kronos runs on every symbol every cycle and ranks by forecast edge. Only the top N
earn an LLM debate, because the token budget is a hard daily cap and the cap sets
how wide the funnel can be. Where the debate and the forecast disagree, the trade
is vetoed rather than averaged.

Nothing reaches a broker without passing L3: pure arithmetic against a YAML
mandate, in the order path, with **no code path that produces an approval**. It
either forwards the intent unmodified or rejects it with a machine-readable reason.

## What it will not do

- **It will not trade real money without you.** Mode goes
  `shadow → paper → demo → micro-live → live`. Promotion needs pre-declared
  statistical thresholds AND a human confirmation, enforced by a database check
  constraint. Demotion is automatic, instant, and works even when the rest of the
  system is down.
- **It will not trade crypto.** Not as an instrument, adapter, connector, or test
  venue. The `AssetClass` enum is the enforcement point.
- **It will not place a naked entry.** Every order carries a broker-side stop at
  submission, so if this whole machine vanishes mid-trade the broker still holds
  the exit.
- **It will not show you a stored secret.** There is no reveal endpoint. Keys can
  be replaced, never read back.

---

## Quick start

```bash
./scripts/bootstrap.sh     # checks docker/RAM/disk/ports, generates .env + master key
docker compose up -d
./scripts/healthcheck.sh   # 16 checks. Green means green.
open http://127.0.0.1:8081/docs
```

Then add your keys through the vault. **Do not put credentials in `.env`, in the
compose file, or in a terminal command.** The vault is the only ingress.

Total time on a clean machine: under 20 minutes, most of it image pulls.

## The master key

`bootstrap.sh` generates `./secrets/master.key` at 0600. It is mounted read-only
into the vault container and is not in the image, the repo, or backups.

**Back it up somewhere off this machine.** Lose it and every stored credential is
unrecoverable and must be reissued at each provider.

Honest scope of what encryption-at-rest buys you here:

| Protects against | Does **not** protect against |
|---|---|
| A leaked container image | Someone with root on this box |
| A stolen database backup | |
| A container escape | |
| An accidental `git add .` | |

The lock and the key live in the same building. That is the price of unattended
restart after a 3am reboot with open positions, and it is a deliberate trade.

---

## Layout

```
packages/contracts/   17 versioned event models, the envelope, the L3 mandate
services/config/      the credential vault
db/migrations/        TimescaleDB schema, indexes, retention, read-only role
scripts/              bootstrap.sh, healthcheck.sh
docs/                 PRD, design system, strategy source
```

## Development

```bash
uv sync              # Python 3.12; uv fetches it if you don't have it
uv run pytest -q     # 78 tests
uv run ruff check .
```

## Fincept Terminal

Fincept is **not** a component of DanOS. It is not cloned, forked, modified,
imported, in the compose file, or in CI, and it never routes an order. Its
licence terms specifically restrict those things, so DanOS does none of them.

The integration runs the other way: Fincept connects to DanOS's Postgres as a
plain data source and reads five curated views (`v_fincept_*`) through a role
that has SELECT on those views and nothing else. It is a viewer of DanOS.

## Operations

| Task | Command |
|---|---|
| Start | `docker compose up -d` |
| Stop | `docker compose down` |
| Health | `./scripts/healthcheck.sh` |
| Load local models | `docker compose --profile local-llm up -d ollama` |
| Free ~3.5GB | `docker compose stop ollama` |
| Logs | `docker compose logs -f config` |

Nothing binds to `0.0.0.0`. Set `DANOS_BIND` to your Tailscale IP to reach it from
another machine; there is no public surface by design.

## Cost

~$20-45/month: one 8-16GB VPS plus governor-capped LLM spend. Every component is
self-hosted open source.

## Licences

| Component | Licence | How DanOS uses it |
|---|---|---|
| OpenBB | AGPL-3.0 | **Out-of-process only.** CI fails the build on `import openbb`. |
| Kronos | MIT | Imported directly |
| TradingAgents | Apache-2.0 | Imported directly |
| HKUDS/Vibe-Trading | MIT | Research only: backtests, alphas. Holds no credentials, places no orders. |
| Fincept Terminal | AGPL-3.0 + commercial | Unmodified, read-only, outside the system. See above. |
