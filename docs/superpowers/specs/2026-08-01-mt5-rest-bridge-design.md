# MT5 REST bridge: an environment-agnostic broker boundary

**Status:** approved 2026-08-01
**Supersedes:** the RPyC transport in `services/broker/mt5-bridge/rpyc_server.py`

---

## Why

Three things are wrong with the bridge as it stands.

**RPyC is remote code execution.** `allow_all_attrs=True` gives any client full
attribute access on the process holding the broker credentials. It is currently
safe only because the port is never published. The moment the runner lives on a
different host from MT5 — which is the whole point of this work — that port has
to be reachable, and Tailscale does not fix it: every device on the tailnet then
holds RCE on the box that can place orders.

**The transport dictates the client.** RPyC is Python-only and object-graph
shaped. Nothing else can speak to the bridge, and nothing can be inspected with
ordinary tools.

**Nothing feeds `BRIDGE_STALENESS`.** The demotion trigger exists, the desk
accepts `bridge_staleness_seconds`, the threshold is set at 120s — and the
parameter is passed `0.0` at every call site. A bridge that vanishes today
produces no demotion at all.

## What this is not

Not a rewrite of the desk, the mandate, or the account-binding guard. Those stay
exactly where they are. This changes how DanOS talks to MetaTrader, and nothing
about what it is allowed to say.

---

## Decisions, and the evidence behind them

### MT5 goes on the AI VPS, not a Windows box and not the Mac

MT5 runs under Wine on x86_64 Linux with no emulation layer. The container in
this repo failed on Apple Silicon because of `qemu-user`, not because of Wine:
`mt5setup.exe` is a valid amd64 PE that dies in Wine's exception dispatch under
qemu (`err:seh:NtRaiseException Exception frame is not in stack limits`). On a
native x86_64 CPU that failure does not occur.

So the production bridge is the existing container, on the Ubuntu box that
already runs the AI stack. No Windows licence, no second host, ~0.5–1GB RAM
against a machine already sized for torch.

The Mac was rejected as a production host on measured grounds, not preference:

```
sleep         1     # sleeps after one minute idle
womp          0     # wake-on-network disabled
hibernatemode 3
```

FX runs 120 hours continuously, Sunday 17:00 to Friday 17:00 New York. A laptop
that sleeps after a minute, is carried, and changes networks is not that host —
and a 10-day proving clock run on it would measure power settings as much as
strategy.

### An outage costs opportunity, not safety

Stops and targets are sent with the order and enforced by IC Markets:

```python
"sl": float(intent.stop_loss),
"tp": float(intent.take_profit) if intent.take_profit else 0.0,
```

A bridge outage therefore means *no new decisions*, not *unmanaged positions*.
This is what makes cheap hosting defensible, and it is why demotion-on-silence
is a sufficient response rather than an emergency one.

### The Mac keeps a smoke rig

MetaQuotes' own macOS app ships Wine and already has a working
`terminal64.exe` in its prefix, running under Rosetta 2 — which handles the
exception dispatch qemu could not. Installing Windows Python into that prefix
gives a real MT5 to test against before any VPS exists.

Smoke rig only: prove the REST contract, the account guard and one live order
round trip, then shut it down.

---

## Architecture

### The boundary

Exactly the seven operations `BrokerAdapter` already defines. Nothing else
crosses the wire.

```
POST /connect       GET  /health        GET  /account
GET  /positions     POST /place         POST /flatten_all      POST /close
```

`Mt5RestBridge` implements `BrokerAdapter` on the DanOS side and is a drop-in
peer of `ReplayBroker`.

Safety stays on the DanOS side. `AccountBoundBroker` continues to recheck the
login before every send, uncached. The bridge does **not** enforce its own
account binding: two implementations of the rule that matters most would drift,
and the desk is the one holding the mandate. The bridge is a dumb terminal.

### `/place` is idempotent; the others are not

`/place` is the only endpoint that moves money and the only one where a timeout
is ambiguous — "never arrived" and "filled, reply lost" are indistinguishable to
the caller, and retrying blind doubles a position.

Every `OrderValidated` already carries a ULID `trace_id`. The bridge keeps an
in-memory `trace_id → Fill` map with a bounded TTL (24h, cleared on restart) and
replays the recorded fill rather than placing again. A restart loses the map,
which is correct: after a restart the reconciliation gate is closed anyway and
the desk must re-read `positions()` before sending anything.

### Hosting: one source, three homes

```
DEV     MetaQuotes' Wine prefix on the Mac, under Rosetta 2
        ~/Library/Application Support/net.metaquotes.wine.metatrader5/drive_c/

PROD    Wine on the x86_64 Ubuntu VPS, in the existing container

CI      FakeMt5 in-process. No terminal, no network, no Wine.
```

The bridge source is identical in all three. It imports `MetaTrader5` and serves
HTTP; it never learns whether Wine is underneath. Wine is a host detail, not an
API difference — which is where the environment-agnosticism actually comes from.

Install recipe (already debugged, see `services/broker/mt5-bridge/Dockerfile`):
embeddable Python zip rather than the `.exe` installer, `numpy<2` (2.x calls
`ucrtbase.dll.crealf`, unimplemented in Wine 8, and aborts at import), and the
three imports verified before anything starts serving.

### Network topology

In production the bridge is **not on Tailscale at all**.

```
VPS — one box, one compose network
  runner ──http://mt5-bridge:8084──► MT5 container      internal only, unpublished
  timescale · redis · forecast · dashboard

Tailscale carries only:
  Mac Fincept  ──► Postgres read-only views (migration 003)
  Mac browser  ──► Mission Control
  Mac smoke rig ──► dev only, never production
```

Least privilege by topology rather than by policy: there is no ACL to
misconfigure because the port is not exposed.

The bearer token is required **always**, on every deployment, including the
prod path where the bridge is only reachable on the compose network. Making it
conditional on the transport would mean the dev and prod code paths differ in
their auth behaviour, and the untested one would be prod. Where the bridge is
reachable over Tailscale (the smoke rig) it additionally binds to the Tailscale
interface only, never `0.0.0.0`.

Tailscale ACLs are one edit from being wide; a token means an ACL mistake does
not by itself equal order placement.

### Unreachable is a demotion, not a retry

```
runner tick
  └─ bridge age = now - last successful call
        │
        └─ > 120s ──► BRIDGE_STALENESS ──► desk demotes one level
                                            automatic, local, no human
```

`Mt5RestBridge` records the timestamp of its last successful response. The
pipeline passes that age into `desk.handle(bridge_staleness_seconds=...)`. The
parameter, the trigger and the threshold all exist; only the wiring is missing.

Retrying is explicitly wrong. A bridge silent for ten minutes has unknown
position state, so the reconciliation gate must close and re-open against a real
`account()` and `positions()` read before anything is sent.

---

## Configuration

`DANOS_BROKER` selects the adapter and is the only switch that changes
behaviour rather than address. It is `replay` today; both environments below
set it to `mt5`.

| Variable | Dev (smoke rig) | Prod (VPS) |
|---|---|---|
| `DANOS_BROKER` | `mt5` | `mt5` |
| `DANOS_MT5_URL` | `http://100.88.56.80:8084` (Tailscale) | `http://mt5-bridge:8084` (compose) |
| `DANOS_MT5_TOKEN` | vault — required | vault — required |
| `DANOS_MT5_LOGIN` | vault, IC Markets demo | vault |

Everything that differs is an address. Nothing that differs is a rule.

Never a plain environment variable:

- **Execution mode.** `DANOS_MODE` seeds the first run only; thereafter the
  `ModeWAL` on disk is authoritative and the more restrictive of the two wins.
  If `DANOS_MODE=live` in a compose file were sufficient to trade real money,
  the promotion gates would be decorative.
- **The mandate.** Stays a signed file. A typo in compose must not be able to
  widen a risk limit, and nothing would record that it had changed.

---

## Testing

**Contract test.** `FakeMt5`, `Mt5RestBridge` (against a stub HTTP server) and
`ReplayBroker` run through one shared set of `BrokerAdapter` assertions, so the
three cannot drift apart.

**Idempotency.** A replayed `trace_id` returns the recorded fill and does not
reach `order_send` a second time. Asserted on the MT5 call count, not on the
response, because an identical response is exactly what a double-send would also
produce.

**Staleness.** A bridge that stops answering produces `BRIDGE_STALENESS` and a
demotion, not a retry loop. Asserted on the mode transition.

**Auth.** A request without the bearer token is refused; the token never appears
in a URL, a log line or an error body.

**Smoke script.** Run by hand against the Mac rig: place one micro order on IC
Markets demo, confirm the fill, confirm the account guard rejects a deliberately
wrong `expected_login`, then flatten.

---

## Out of scope

- VPS provisioning and the Tailscale ACL file — its own spec.
- The 10-day proving clock — starts after this lands and the VPS exists.
- WebSocket push for fills. Real benefit at sub-second cadence; at a 15-minute
  cadence polling is sufficient and this would be complexity without a payer.
- Removing `rpyc_server.py`. It stays until `Mt5RestBridge` has completed a real
  order round trip, then it goes in the same change that proves the replacement —
  two adapters both claiming to be "the MT5 one" is how the wrong one ships.

## Open risk

The Wine-on-x86_64-Linux path is reasoned from the qemu evidence, not yet
observed: no x86_64 host has run this container. If `mt5setup.exe` fails there
too, the fallback is a Windows VPS at roughly $15–20/month, and the bridge code
does not change — it runs natively on Windows with no Wine at all. The
architecture survives that outcome; only the hosting bill does not.
