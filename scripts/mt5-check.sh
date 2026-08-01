#!/usr/bin/env bash
# MT5 bridge go/no-go. Reads only - places no orders, changes nothing.
#
# Distinguishes the five ways this can be broken, because "it doesn't work" is
# not a diagnosis:
#
#   container down | RPyC unreachable | terminal not logged in
#   | AutoTrading off | symbol not in Market Watch
#
# The account check is the one that matters most: a bridge pointed at the wrong
# account would fill orders in someone else's book, silently.

set -uo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
cd "$ROOT"

RED=$'\033[0;31m'; GRN=$'\033[0;32m'; YEL=$'\033[0;33m'; NC=$'\033[0m'
PASS=0; FAIL=0

ok()  { printf "  %s✓%s %s\n" "$GRN" "$NC" "$1"; PASS=$((PASS+1)); }
bad() { printf "  %s✗%s %s\n     %s→ %s%s\n" "$RED" "$NC" "$1" "$YEL" "$2" "$NC"; FAIL=$((FAIL+1)); }

# shellcheck disable=SC1091
[[ -f .env ]] && set -a && source .env && set +a
SYMBOL="${1:-XAUUSD}"

echo ""
echo "MT5 bridge check  (symbol: $SYMBOL)"
echo "──────────────────────────────────"

state=$(docker compose ps --format '{{.Service}} {{.State}}' 2>/dev/null | awk '$1=="mt5-bridge"{print $2}')
if [[ "$state" != "running" ]]; then
  bad "container is ${state:-absent}" "docker compose --profile mt5 up -d mt5-bridge"
  echo ""
  printf "%s%d failed%s\n\n" "$RED" "$FAIL" "$NC"
  exit 1
fi
ok "container running"

# IS THE TERMINAL EVEN INSTALLED? Checked before anything else, because every
# check after this one assumes it is, and their remediation advice ("open noVNC
# and log in") is impossible to follow when there is nothing to log into. On an
# ARM host that advice sends you to a black screen to hunt for a window that was
# never installed.
if ! docker compose exec -T mt5-bridge sh -c \
      'find /wine -name terminal64.exe 2>/dev/null | grep -q .'; then
  arch=$(docker compose exec -T mt5-bridge uname -m 2>/dev/null | tr -d '\r\n')
  bad "MT5 terminal is NOT installed" \
      "Nothing to log into yet - do not bother with noVNC."
  echo ""
  echo "     The container can be healthy and RPyC can answer with no terminal"
  echo "     present. That combination cannot trade anything."
  echo ""
  if [[ "$(uname -m)" == "arm64" || "$(uname -m)" == "aarch64" ]]; then
    echo "     This host is $(uname -m). mt5setup.exe crashes in Wine's exception"
    echo "     dispatch under qemu emulation (container reports ${arch:-amd64}, but"
    echo "     the CPU underneath is ARM). It is a hard stop, not a slow step."
    echo "     Run the bridge on an x86_64 host - see docs/MT5-BRIDGE-RUNBOOK.md."
  else
    echo "     Check the install logs: docker compose --profile mt5 logs mt5-bridge"
  fi
  echo ""
  printf "%s%d failed%s\n\n" "$RED" "$FAIL" "$NC"
  exit 1
fi
ok "MT5 terminal installed"

# Everything below runs INSIDE the container: RPyC is not published to the host,
# deliberately, because allow_all_attrs is effectively RCE.
probe=$(docker compose exec -T mt5-bridge wine /wine/drive_c/Python311/python.exe -c "
import json, sys
try:
    import rpyc
    c = rpyc.connect('localhost', 18812, config={'allow_all_attrs': True})
    mt5 = c.root.mt5
    t = mt5.terminal_info()
    a = mt5.account_info()
    tick = mt5.symbol_info_tick('${SYMBOL}')
    print(json.dumps({
        'rpyc': True,
        'connected': bool(getattr(t, 'connected', False)) if t else False,
        'trade_allowed': bool(getattr(t, 'trade_allowed', False)) if t else False,
        'login': str(getattr(a, 'login', '')) if a else '',
        'balance': float(getattr(a, 'balance', 0)) if a else 0.0,
        'currency': str(getattr(a, 'currency', '')) if a else '',
        'tick': (float(tick.bid), float(tick.ask)) if tick else None,
    }))
except Exception as exc:
    print(json.dumps({'rpyc': False, 'error': f'{type(exc).__name__}: {exc}'}))
" 2>/dev/null | tail -1)

if [[ -z "$probe" ]] || ! echo "$probe" | grep -q '"rpyc"'; then
  bad "no answer from inside the container" "docker compose logs mt5-bridge --tail 50"
  echo ""
  printf "%s%d failed%s\n\n" "$RED" "$FAIL" "$NC"
  exit 1
fi

get() { echo "$probe" | python3 -c "import json,sys; print(json.load(sys.stdin).get('$1',''))" 2>/dev/null; }

if [[ "$(get rpyc)" != "True" ]]; then
  bad "RPyC unreachable: $(get error)" "docker compose logs mt5-bridge --tail 50"
else
  ok "RPyC responding"

  [[ "$(get connected)" == "True" ]] \
    && ok "terminal connected to the broker" \
    || bad "terminal NOT logged in" "open http://127.0.0.1:${DANOS_MT5_VNC_PORT:-6080} and log in (runbook step 2)"

  if [[ "$(get trade_allowed)" == "True" ]]; then
    ok "AutoTrading ENABLED"
  else
    bad "AutoTrading is OFF" \
        "click the AutoTrading button in MT5 until it is GREEN. Every order would be rejected with retcode 10027 while everything else looks healthy."
  fi

  login="$(get login)"
  expected="${DANOS_MT5_LOGIN:-}"
  if [[ -z "$expected" ]]; then
    printf "  %s!%s terminal on account %s (DANOS_MT5_LOGIN unset, cannot compare)\n" "$YEL" "$NC" "$login"
  elif [[ "$login" == "$expected" ]]; then
    ok "account matches the vault ($login)"
  else
    bad "WRONG ACCOUNT: terminal is on $login, expected $expected" \
        "one container per account. AccountBoundBroker would refuse every order and engage the kill switch."
  fi

  tick="$(get tick)"
  if [[ -n "$tick" && "$tick" != "None" ]]; then
    ok "$SYMBOL ticking: $tick"
  else
    bad "$SYMBOL has no tick" \
        "add it in Market Watch (right-click → Symbols → Show), or the market is closed"
  fi

  printf "  %s·%s balance %s %s\n" "$YEL" "$NC" "$(get balance)" "$(get currency)"
fi

echo ""
echo "──────────────────────────────────"
if (( FAIL > 0 )); then
  printf "%s%d failed%s, %d passed\n\n" "$RED" "$FAIL" "$NC" "$PASS"
  exit 1
fi
printf "%sBridge is GO%s (%d checks)\n\n" "$GRN" "$NC" "$PASS"
echo "Nothing was traded. Start the 10-day clock at the next Sunday 17:00 NY."
echo ""
exit 0
