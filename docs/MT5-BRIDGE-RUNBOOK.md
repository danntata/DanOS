# MT5 bridge: first connection

The riskiest component in DanOS. A Windows GUI app under Wine, driven over a
socket, with no published production track record. It gets **10 days to prove
itself** or FX and metals route through IBKR instead.

This document is what you do once. After this it starts unattended.

---

## Before you start: where this runs

**Production is the x86_64 Ubuntu VPS**, in the container in this repo. MT5
runs under Wine on native x86_64 with no emulation, so no Windows licence and
no second host is needed - it sits on the same box as the AI stack.

**The Mac is a smoke rig only.** `pmset` reports `sleep 1` and `womp 0`: it
sleeps after a minute and will not wake for network traffic. FX runs 120 hours
continuously, Sunday 17:00 to Friday 17:00 New York, so a 10-day proving clock
run there would measure power settings as much as strategy.

### The ARM finding, corrected

An earlier version of this document blamed "ARM". That was imprecise and it
cost real time. Measured on Apple Silicon, 2026-08-01:

| Step | Under Docker + qemu | Under Rosetta 2 |
|---|---|---|
| Xvfb, x11vnc, noVNC | works | works |
| Wine prefix | works | works |
| Windows Python 3.11 | works | works |
| MetaTrader5 + numpy import | works | works |
| Wine GUI apps (winecfg, notepad) | works | works |
| **MT5 terminal installer** | **crashes** | **works** |

`mt5setup.exe` is a genuine amd64 PE. Under `qemu-user` it dies in Wine's
exception dispatch:

```
err:seh:segv_handler Got unexpected trap 0
err:seh:NtRaiseException Exception frame is not in stack limits
```

qemu's x86-64 emulation does not carry Wine's structured exception handling.
**Rosetta 2 does** - which is why MetaQuotes' own macOS app has a working
`terminal64.exe` in its prefix at:

```
~/Library/Application Support/net.metaquotes.wine.metatrader5/drive_c/
```

So the blocker was qemu specifically, not the architecture. On a native
x86_64 Linux CPU the installer gets a real x86 and the crash does not occur.

**This is reasoned from the qemu evidence and not yet observed on x86_64.** If
it fails there too, the fallback is a Windows VPS at roughly $15-20/month and
the bridge code does not change at all - it runs natively on Windows with no
Wine. Only the hosting bill changes.

---

## Two moments, deliberately separated

| | When | Why |
|---|---|---|
| **Prove it connects** | While the market is OPEN | You need live ticks to tell "working" from "market is shut" |
| **Start the 10-day clock** | Sunday 17:00 NY | A weekend measures nothing; the clock should count real trading days |

FX runs Sunday 17:00 → Friday 17:00 New York. Connecting on a Friday evening
and counting from then burns two of the ten days on a closed market.

---

## Step 1 — bring it up (~45 min, unattended)

```bash
docker compose --profile mt5 up -d mt5-bridge
docker compose logs -f mt5-bridge
```

First run installs Wine, a Windows Python, MetaTrader5 and the terminal. Slow
and noisy. Wait for:

```
noVNC on :6080 - password is the FIRST 8 CHARS of DANOS_MT5_TOKEN
```

## Step 2 — log in (~90 seconds, yours)

Open **http://127.0.0.1:6080**

1. In the MT5 window: **File → Login to Trade Account**
2. Login `52983217`, your password, server exactly as MT5 lists it
3. Bottom-right should read **connected** with a live tick count

**Type the password. Do not paste it from any chat window.** DanOS itself cannot
retrieve it - the vault has no reveal endpoint - which is deliberate.

## Step 3 — enable AutoTrading (the step everyone forgets)

**Click the AutoTrading button in the toolbar. It must be GREEN.**

Without it the terminal connects, reports a healthy account, and rejects every
single order with retcode 10027 while looking perfectly fine. `Mt5Bridge.connect()`
refuses to start when it is off, so you will get a clear error rather than a
mystery - but it is still the single most common way a day gets lost.

## Step 4 — add XAUUSD to Market Watch

Right-click Market Watch → **Symbols** → find `XAUUSD` → **Show**.

A symbol that is not in Market Watch returns no tick, and the bridge raises
`no tick for XAUUSD; is the symbol in Market Watch?`

## Step 5 — verify

```bash
./scripts/mt5-check.sh
```

Green means: terminal installed and connected, account matches the vault,
AutoTrading on, XAUUSD ticking, and DanOS can read the account over the REST
bridge. Nothing is traded.

Then run `scripts/mt5-smoke.sh` (below), which DOES place one order.

---

## Starting the clock

Once step 5 is green, note the date. **The clock starts the following Sunday
17:00 NY**, not the day you first connected.

Record daily, one line: date, bridge reachable Y/N, reconnects, any
`BRIDGE_STALENESS` demotions.

### What ends it early

Any of these means stop and pivot to IBKR rather than nursing it:

- More than one unexplained disconnect per day
- Any wrong-account event (`AccountMismatchError`) - this is the one that would
  have cost real money
- Wine crashes needing manual restarts
- Order rejections that turn out to be bridge artefacts rather than broker decisions

### What "passed" means

10 consecutive trading days, unattended, with no manual intervention and no
staleness demotions. Not "it worked when I watched it."

---

## If it fails

The pivot is cheap on purpose. Everything above the bridge speaks
`BrokerAdapter`; nothing upstream names a venue. Switching to IBKR is one new
implementation of that Protocol, and `services/broker/mt5-bridge/` gets deleted
rather than kept on life support.

Forward-testing is **not** blocked either way - `ReplayBroker` runs recorded
tape at CPU speed and does not care whether MT5 exists.

---

## Security notes

- **RPyC is gone.** `allow_all_attrs` was effectively remote code execution on
  the process holding the broker credentials. The bridge now exposes seven REST
  endpoints and nothing else: an attacker who owns that wire can place an order,
  which is bad, but cannot read the vault or pivot to the host.
- **Port 8084 is never published.** The runner reaches the bridge at
  `http://mt5-bridge:8084` on the compose network. Least privilege by topology:
  an unpublished port has no ACL to misconfigure.
- **Every request needs a bearer token**, including on the compose-internal
  path. Auth that differs between dev and prod means the untested one is prod.
- **noVNC is the exception, and the weak point.** See "The noVNC port" below.
- The Wine prefix persists in the `mt5wine` volume, including your logged-in
  session. Treat that volume as sensitive.

## One container, one account

`mt5.login()` mutates the terminal's active account **globally**. A shared
terminal can fill an order on the wrong account, silently. A second account
means a second container - never a second login in the same one.

`AccountBoundBroker` re-checks the login before every send and every flatten,
and engages the kill switch on a mismatch. That check is not optional and not
cached.

It lives on the **DanOS side**, not in the bridge. Two implementations of the
rule that matters most would drift, and only one of them holds the mandate.
`scripts/mt5-smoke.sh` proves it fires by deliberately connecting with a wrong
login and requiring the refusal.

---

## Smoke the bridge

Before trusting it with anything, run the rig. It places ONE 0.01-lot order on
the demo account and flattens it.

```bash
export DANOS_MT5_URL=http://127.0.0.1:8084
export DANOS_MT5_TOKEN="$(grep '^DANOS_MT5_TOKEN=' .env | cut -d= -f2)"
export DANOS_MT5_LOGIN=<your demo login>
bash scripts/mt5-smoke.sh XAUUSD
```

It checks, in order:

1. the terminal is logged in **and** AutoTrading is on
2. an unauthenticated request is refused with 401
3. `/openapi.json` and `/docs` are not served at all
4. the terminal is on the account you said it was
5. **the account guard refuses a deliberately wrong login** — this is the one
   that matters. An order filling on the wrong book is silent and is found on
   a statement weeks later.
6. a real order round-trips, and flattens

It prompts before placing. Nothing is sent until you type `y`.

## The noVNC port

`:6080` is a **full desktop onto the terminal holding your broker
credentials**. Anyone who reaches it can place orders and read the account —
everything port 8084 is locked down to prevent.

It is password-protected (the first 8 characters of `DANOS_MT5_TOKEN`), but
VNC passwords truncate at 8 characters, so treat that as a speed bump rather
than a control. Keep it on `127.0.0.1` and reach it with:

```bash
ssh -L 6080:localhost:6080 <host>
```

Do not bind it to a Tailscale address. Once the first login is done, comment
the port mapping out of `docker-compose.yml` — it is not needed again.
