#!/usr/bin/env bash
# Run the MT5 REST bridge on this Mac, inside MetaQuotes' OWN Wine prefix.
#
# WHY THIS EXISTS AND THE CONTAINER DOES NOT WORK HERE:
#
# The Docker bridge cannot install MetaTrader on Apple Silicon. mt5setup.exe is
# a valid amd64 PE that dies in Wine's exception dispatch under qemu-user:
#
#   err:seh:NtRaiseException Exception frame is not in stack limits
#
# MetaQuotes' macOS app ships its own Wine and runs under ROSETTA 2, which
# carries that exception handling correctly - so the terminal it installed is
# already working in its prefix. This script installs a Windows Python beside
# it and serves the same bridge_server.py the container would.
#
# SMOKE RIG ONLY. This Mac sleeps after a minute with wake-on-network off; it
# is not a 24/5 host and the 10-day proving clock does not run here.

set -euo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
APP="${DANOS_MT5_APP:-/Applications/MetaTrader 5.app}"
export WINEPREFIX="${DANOS_MT5_PREFIX:-$HOME/Library/Application Support/net.metaquotes.wine.metatrader5}"
WINE="${APP}/Contents/SharedSupport/wine/bin/wine"
WIN_PY="${WINEPREFIX}/drive_c/danos-python/python.exe"
PY_VERSION="3.11.9"
PORT="${DANOS_BRIDGE_PORT:-8084}"

GREEN=$'\033[0;32m'; RED=$'\033[0;31m'; YELLOW=$'\033[0;33m'; NC=$'\033[0m'
log()  { printf '  %s\n' "$1"; }
ok()   { printf '  %s✓%s %s\n' "$GREEN" "$NC" "$1"; }
die()  { printf '  %s✗%s %s\n' "$RED" "$NC" "$1"; exit 1; }

echo ""
echo "DanOS MT5 bridge · macOS rig"
echo "──────────────────────────────────────"

[[ -x "$WINE" ]] || die "no Wine at ${WINE}. Is MetaTrader 5 installed from metaquotes.net?"
[[ -d "$WINEPREFIX/drive_c" ]] || die "no Wine prefix at ${WINEPREFIX}. Launch MT5 once first."
[[ -f "$WINEPREFIX/drive_c/Program Files/MetaTrader 5/terminal64.exe" ]] \
  || die "no terminal64.exe in the prefix. Launch MetaTrader 5 once, then re-run."
ok "MetaQuotes Wine $("$WINE" --version 2>/dev/null) with a real terminal"

# Token: same one the container uses, from .env.
ENV_FILE="${DANOS_ENV_FILE:-$ROOT/.env}"
if [[ -f "$ENV_FILE" && -z "${DANOS_MT5_TOKEN:-}" ]]; then
  DANOS_MT5_TOKEN="$(grep -E '^DANOS_MT5_TOKEN=' "$ENV_FILE" | cut -d= -f2- || true)"
fi
[[ -n "${DANOS_MT5_TOKEN:-}" ]] || die "DANOS_MT5_TOKEN is unset and not in ${ENV_FILE}. Run ./scripts/bootstrap.sh"
export DANOS_MT5_TOKEN
ok "bridge token loaded"

# ── Windows Python, into its OWN directory ───────────────────────────────────
# danos-python, not Python311: this prefix belongs to MetaTrader and a future
# MT5 update should never find our interpreter where it expects its own files.
if [[ ! -f "$WIN_PY" ]]; then
  log "installing Windows Python ${PY_VERSION} into the prefix (once)"
  TMP="$(mktemp -d)"
  trap 'rm -rf "$TMP"' EXIT

  # The EMBEDDABLE ZIP, not the .exe installer. The installer is a bootstrapper
  # that shells out to msiexec; under Wine it exits 1 immediately with no
  # output at all. Unpacking a zip has nothing to fail.
  curl -fsSL "https://www.python.org/ftp/python/${PY_VERSION}/python-${PY_VERSION}-embed-amd64.zip" \
    -o "$TMP/py.zip" || die "could not download the embeddable Python"
  mkdir -p "$(dirname "$WIN_PY")"
  python3 -c "import zipfile,sys; zipfile.ZipFile(sys.argv[1]).extractall(sys.argv[2])" \
    "$TMP/py.zip" "$(dirname "$WIN_PY")"
  [[ -f "$WIN_PY" ]] || die "python.exe missing after unpack"

  # The embeddable build ships with site DISABLED - no pip, no site-packages.
  # Enabling it turns a bundled runtime into a usable interpreter.
  pth="$(ls "$(dirname "$WIN_PY")"/python*._pth 2>/dev/null | head -1)"
  [[ -n "$pth" ]] || die "no ._pth in the embeddable package"
  sed -i '' 's|^#import site|import site|' "$pth"

  curl -fsSL https://bootstrap.pypa.io/get-pip.py -o "$TMP/get-pip.py"
  WINEDEBUG=-all "$WINE" "$WIN_PY" "$TMP/get-pip.py" --no-warn-script-location >/dev/null 2>&1 \
    || die "get-pip failed inside Wine"
  ok "Windows Python installed"
fi

# ── The packages ─────────────────────────────────────────────────────────────
# numpy MUST stay on 1.x: MetaTrader5 pulls numpy in, and numpy >= 2 calls
# ucrtbase.dll.crealf, which Wine does not implement. The abort happens at
# IMPORT time, so every call into MetaTrader5 dies before it does anything.
CHECK="${WINEPREFIX}/drive_c/danos-imports.txt"
if [[ ! -f "$CHECK" ]]; then
  log "installing MetaTrader5 + FastAPI (Windows wheels, inside the prefix)"
  WINEDEBUG=-all "$WINE" "$WIN_PY" -m pip install --no-warn-script-location -q \
      "numpy<2" MetaTrader5 fastapi "uvicorn[standard]" \
    || die "pip install failed inside Wine"

  # Prove the imports NOW rather than discovering it on the first order. Python
  # writes the result itself: Wine cannot initialise its standard streams when
  # stdout is redirected, and that failure reads exactly like an ImportError.
  rm -f "$CHECK"
  WINEDEBUG=-all "$WINE" "$WIN_PY" -c "
import MetaTrader5, fastapi, numpy, pathlib
pathlib.Path(r'C:\\danos-imports.txt').write_text(
    'MetaTrader5 ' + MetaTrader5.__version__ + ' | fastapi ' + fastapi.__version__ +
    ' | numpy ' + numpy.__version__)
" >/dev/null 2>&1 || true
  [[ -f "$CHECK" ]] || die "MetaTrader5/fastapi/numpy do not import under this Wine"
fi
ok "imports ok: $(cat "$CHECK")"

# ── Serve ────────────────────────────────────────────────────────────────────
cp "$ROOT/services/broker/mt5-bridge/bridge_server.py" \
   "$WINEPREFIX/drive_c/danos-bridge_server.py"

# The terminal must be RUNNING, not merely installed. MetaTrader5.initialize()
# attaches to a live process over IPC, and its own error for this - "MetaTrader
# 5 x64 not found" - reads like a missing install rather than a closed app.
if ! pgrep -f "MetaTrader 5" >/dev/null 2>&1; then
  die "MetaTrader 5 is not running.

  The bridge attaches to a LIVE terminal over IPC; installing it is not enough.

    1. open -a 'MetaTrader 5'
    2. log in to your IC Markets demo account
    3. click AutoTrading until it is GREEN
    4. right-click Market Watch -> Symbols -> show XAUUSD
    5. re-run this script"
fi
ok "MetaTrader 5 is running"

printf '  %sAutoTrading must be GREEN, or every order returns retcode 10027.%s\n' "$YELLOW" "$NC"
log "serving on 127.0.0.1:${PORT} - bound to loopback, never the tailnet"
log "smoke it from another terminal:"
log "  DANOS_MT5_LOGIN=<your login> ./scripts/mt5-smoke.sh XAUUSD"
echo "──────────────────────────────────────"

# 127.0.0.1 explicitly. The container binds 0.0.0.0 because its port is never
# published; here there is no such wall, and a bridge that can place orders has
# no business listening on every interface of a laptop that joins cafe wifi.
export DANOS_BRIDGE_HOST=127.0.0.1
export DANOS_BRIDGE_PORT="$PORT"
export DANOS_MT5_SERVER="${DANOS_MT5_SERVER:-ICMarketsSC-Demo}"
exec "$WINE" "$WIN_PY" "$WINEPREFIX/drive_c/danos-bridge_server.py"
