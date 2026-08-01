# MT5 bridge: first connection

The riskiest component in DanOS. A Windows GUI app under Wine, driven over a
socket, with no published production track record. It gets **10 days to prove
itself** or FX and metals route through IBKR instead.

This document is what you do once. After this it starts unattended.

---

## Before you start: this needs an x86_64 host

**Not negotiable, and not a performance note.** Verified on Apple Silicon under
Docker's emulation, 2026-08-01:

| Step | ARM host under qemu |
|---|---|
| Xvfb, x11vnc, noVNC | works |
| Wine prefix | works |
| Windows Python 3.11 | works |
| MetaTrader5 + rpyc + numpy import | works |
| Wine GUI apps (winecfg, notepad) | works |
| **MT5 terminal installer** | **crashes instantly** |

`mt5setup.exe` is a genuine amd64 PE. It dies in Wine's exception dispatch:

```
err:seh:segv_handler Got unexpected trap 0
err:seh:NtRaiseException Exception frame is not in stack limits
```

qemu-user's x86-64 emulation does not carry Wine's structured exception
handling, so the installer crashes silently with no output. No flag, no
patience and no retry changes it.

Everything *before* that step succeeding is what makes this trap worth naming:
a container that gets all the way to "starting MT5 terminal" looks like it is
nearly there. It is not. Run the bridge on the x86_64 VPS.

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
noVNC on :6080 (first login and AutoTrading must be done here BY HAND)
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

Green means: terminal connected, account matches the vault, AutoTrading on,
XAUUSD ticking, and DanOS can read the account over RPyC. Nothing is traded.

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

- **RPyC 18812 is never published to the host.** `allow_all_attrs` is effectively
  remote code execution; it stays on the compose network.
- noVNC has no password and binds to `127.0.0.1` only. Reach it from another
  machine over Tailscale or an SSH tunnel, never by binding it wider.
- The Wine prefix persists in the `mt5wine` volume, including your logged-in
  session. Treat that volume as sensitive.

## One container, one account

`mt5.login()` mutates the terminal's active account **globally**. A shared
terminal can fill an order on the wrong account, silently. A second account
means a second container - never a second login in the same one.

`AccountBoundBroker` re-checks the login before every send and every flatten,
and engages the kill switch on a mismatch. That check is not optional and not
cached.
