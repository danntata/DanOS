#!/usr/bin/env bash
# Smoke the MT5 REST bridge against a REAL terminal.
#
# Run by hand, watched, on the Mac rig. NOT for CI and NOT for the VPS: it
# places a real order on the IC Markets DEMO account and then flattens it.
#
# It checks the three things unit tests cannot: that a live terminal answers,
# that a real order round-trips, and that the account guard actually refuses a
# wrong login rather than merely claiming to.

set -euo pipefail

BRIDGE="${DANOS_MT5_URL:-http://127.0.0.1:8084}"
# Read from .env by default so the common case needs no exports. bootstrap.sh
# generates DANOS_MT5_TOKEN; the earlier message said so without saying WHERE
# it ended up, which sent at least one person to re-run bootstrap looking for it.
ENV_FILE="${DANOS_ENV_FILE:-$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)/.env}"
if [[ -f "$ENV_FILE" ]]; then
  DANOS_MT5_TOKEN="${DANOS_MT5_TOKEN:-$(grep -E '^DANOS_MT5_TOKEN=' "$ENV_FILE" | cut -d= -f2- || true)}"
  DANOS_MT5_LOGIN="${DANOS_MT5_LOGIN:-$(grep -E '^DANOS_MT5_LOGIN=' "$ENV_FILE" | cut -d= -f2- || true)}"
fi
export DANOS_MT5_TOKEN DANOS_MT5_LOGIN

if [[ -z "${DANOS_MT5_TOKEN:-}" ]]; then
  echo "  DANOS_MT5_TOKEN is not set and not in ${ENV_FILE}."
  echo "  Run ./scripts/bootstrap.sh - it writes the token INTO .env."
  exit 1
fi
if [[ -z "${DANOS_MT5_LOGIN:-}" ]]; then
  echo "  DANOS_MT5_LOGIN is not set. It is the account this rig binds to, and"
  echo "  it is deliberately NOT read from the vault: the guard has to be told"
  echo "  which account you EXPECT, not which one the terminal happens to be on."
  echo "  Example:  DANOS_MT5_LOGIN=52983217 ./scripts/mt5-smoke.sh XAUUSD"
  exit 1
fi
SYMBOL="${1:-XAUUSD}"
export SMOKE_SYMBOL="$SYMBOL"

GREEN=$'\033[0;32m'; RED=$'\033[0;31m'; YELLOW=$'\033[0;33m'; NC=$'\033[0m'

say() { printf '  %s\n' "$1"; }
ok()  { printf '  %s✓%s %s\n' "$GREEN" "$NC" "$1"; }
die() { printf '  %s✗%s %s\n' "$RED" "$NC" "$1"; exit 1; }

curl_bridge() {
  curl -sS --max-time 30 -H "Authorization: Bearer ${DANOS_MT5_TOKEN}" "$@"
}

echo ""
echo "MT5 bridge smoke  (${BRIDGE}, ${SYMBOL})"
echo "──────────────────────────────────────"

health=$(curl_bridge "${BRIDGE}/health") || die "bridge unreachable at ${BRIDGE}"
echo "$health" | grep -q '"logged_in":true' \
  || die "terminal is NOT logged in - open noVNC and log in first"
echo "$health" | grep -q '"autotrading":true' \
  || die "AutoTrading is OFF - every order would be rejected with retcode 10027"
ok "terminal logged in, AutoTrading on"

# Auth must actually be ENFORCED, not merely configured.
code=$(curl -sS -o /dev/null -w '%{http_code}' --max-time 10 "${BRIDGE}/health" || true)
[[ "$code" == "401" ]] || die "an unauthenticated request returned ${code}, expected 401"
ok "unauthenticated requests are refused"

# The docs routes must not be public either - they were, once.
for path in /openapi.json /docs; do
  code=$(curl -sS -o /dev/null -w '%{http_code}' --max-time 10 "${BRIDGE}${path}" || true)
  [[ "$code" == "404" ]] || die "${path} returned ${code}; it should not be served at all"
done
ok "no public API docs"

account=$(curl_bridge "${BRIDGE}/account") || die "cannot read the account"
login=$(printf '%s' "$account" | sed -n 's/.*"login":"\([^"]*\)".*/\1/p')
[[ -n "$login" ]] || die "could not parse the account login"
ok "account ${login}"

if [[ "$login" != "$DANOS_MT5_LOGIN" ]]; then
  die "terminal is on ${login}, DANOS_MT5_LOGIN says ${DANOS_MT5_LOGIN}. Refusing."
fi

say ""
printf '  %sAbout to place ONE 0.01-lot %s order on account %s.%s\n' \
  "$YELLOW" "$SYMBOL" "$login" "$NC"
say "This is a REAL order on what should be a DEMO account."
read -r -p "  Continue? [y/N] " reply
[[ "$reply" == "y" ]] || { say "aborted"; exit 0; }

# Driven through the ADAPTER, not curl: that is the code path production uses,
# and the account guard lives there rather than in the bridge.
uv run python - <<'PY' || die "the smoke order failed"
import asyncio
import os
import sys
from decimal import Decimal
from pathlib import Path

root = Path.cwd()
sys.path[:0] = [
    str(root / "services/broker/src"),
    str(root / "packages/contracts/src"),
]

import httpx
from danos_broker import AccountMismatchError, Mt5RestBridge
from danos_contracts import AssetClass, ExecutionMode, OrderType, Side
from danos_contracts.events import OrderIntent, OrderValidated


async def main() -> None:
    url = os.environ["DANOS_MT5_URL"]
    token = os.environ["DANOS_MT5_TOKEN"]
    login = os.environ["DANOS_MT5_LOGIN"]
    symbol = os.environ["SMOKE_SYMBOL"]

    # The guard must REFUSE a wrong account, and refuse it BEFORE sending.
    # This is the failure that is silent when it happens for real: an order
    # filling on someone else's book is found on a statement weeks later.
    wrong = Mt5RestBridge(url, token=token, expected_login="00000000")
    try:
        await wrong.connect()
    except AccountMismatchError:
        print("  guard refused the wrong account")
    else:
        raise SystemExit("  GUARD DID NOT FIRE on a wrong login - STOP")
    finally:
        await wrong.close()

    bridge = Mt5RestBridge(url, token=token, expected_login=login)
    await bridge.connect()

    # A REAL stop, derived from the live market. A placeholder stop is rejected
    # with retcode 10016 "invalid stops", and an order that never reaches the
    # venue proves nothing about the venue.
    async with httpx.AsyncClient(timeout=30) as probe:
        resp = await probe.get(
            f"{url}/tick/{symbol}", headers={"Authorization": f"Bearer {token}"}
        )
    if resp.status_code != 200:
        raise SystemExit(
            f"  no tick for {symbol} (HTTP {resp.status_code}); add it in "
            f"Market Watch: right-click -> Symbols -> Show"
        )
    ask = Decimal(str(resp.json()["ask"]))
    stop = (ask * Decimal("0.99")).quantize(Decimal("0.01"))
    print(f"  ask {ask}, stop {stop}")

    intent = OrderIntent(
        symbol=symbol,
        asset_class=AssetClass.METAL,
        side=Side.BUY,
        order_type=OrderType.MARKET,
        volume=Decimal("0.01"),
        stop_loss=stop,
        take_profit=None,
        mode=ExecutionMode.DEMO,
        strategy="smoke",
        confidence=0.5,
    )
    fill = await bridge.place(
        OrderValidated(intent=intent, mandate_version=1, checks_passed=["smoke"])
    )
    print(
        f"  filled {fill.volume} {fill.symbol} @ {fill.fill_price} "
        f"(order {fill.broker_order_id}, slippage {fill.slippage_bps} bps)"
    )

    closed = await bridge.flatten_all()
    print(f"  flattened {len(closed)} position(s)")
    await bridge.close()


asyncio.run(main())
PY

ok "order placed and flattened"
echo "──────────────────────────────────────"
printf '%sbridge is live%s\n\n' "$GREEN" "$NC"
