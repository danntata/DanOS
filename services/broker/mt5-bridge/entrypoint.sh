#!/usr/bin/env bash
# MT5 bridge entrypoint. Xvfb -> Wine -> MT5 terminal -> REST bridge.
#
# First run is NOT unattended, and pretending otherwise wastes a day. MT5 shows
# a login dialog and AutoTrading must be enabled by hand once. Open noVNC on
# :6080, do it, and the state persists in the /wine volume from then on.

set -euo pipefail

WINEPREFIX="${WINEPREFIX:-/wine}"
export WINEPREFIX
export DISPLAY="${DISPLAY:-:99}"

MT5_URL="https://download.mql5.com/cdn/web/metaquotes.software.corp/mt5/mt5setup.exe"
PY_EMBED_ZIP="/tmp/python-embed.zip"
WIN_PY="${WINEPREFIX}/drive_c/Python311/python.exe"
TERMINAL="${WINEPREFIX}/drive_c/Program Files/MetaTrader 5/terminal64.exe"

log() { printf '%s [entrypoint] %s\n' "$(date -u +%H:%M:%S)" "$1"; }

start_xvfb() {
  if pgrep -x Xvfb >/dev/null 2>&1; then
    log "Xvfb already running"
    return
  fi
  # A crashed run leaves a stale lock behind, and the next start dies with
  # "Server is already active for display 99" - which then looks like an X
  # problem rather than the restart loop it actually is.
  rm -f "/tmp/.X${DISPLAY#:}-lock" "/tmp/.X11-unix/X${DISPLAY#:}" 2>/dev/null || true
  log "starting Xvfb on ${DISPLAY}"
  Xvfb "${DISPLAY}" -screen 0 1280x900x24 -nolisten tcp &
  local xvfb_pid=$!

  # Readiness = the X socket exists AND the server is still alive.
  #
  # This used to probe with `xdpyinfo`, which is in x11-utils and IS NOT
  # INSTALLED in this image. The check could therefore never pass: Xvfb came up
  # perfectly, the probe failed 20 times, the entrypoint exited, restart:
  # unless-stopped brought it back, and the previous run's lock file made the
  # NEXT start fail for real. The logs blamed X for a missing package.
  #
  # Testing the socket needs no extra binary and checks the thing that actually
  # matters - that a client could connect.
  local sock="/tmp/.X11-unix/X${DISPLAY#:}"
  for _ in $(seq 1 30); do
    if [[ -S "${sock}" ]]; then
      log "Xvfb ready (${sock})"
      return
    fi
    if ! kill -0 "${xvfb_pid}" 2>/dev/null; then
      log "FAILED: Xvfb exited during startup. Re-run with: docker compose --profile mt5 logs mt5-bridge"
      exit 1
    fi
    sleep 1
  done
  log "FAILED: Xvfb did not create ${sock} after 30s"; exit 1
}

start_vnc() {
  # The one-time manual login surface, and the single most dangerous port in
  # the stack: it is a full desktop onto the terminal that holds the broker
  # credentials. Anyone who reaches it can place orders, read the account, and
  # change terminal settings - everything 8084 is locked down to prevent.
  #
  # This used to run with -nopw and a comment claiming compose did not publish
  # it. Compose DID publish it, and README/.env.example invite binding it to a
  # Tailscale address - which would have put an unauthenticated remote desktop
  # on a live trading account onto the whole tailnet.
  if [[ -z "${DANOS_MT5_TOKEN:-}" ]]; then
    log "FAILED: DANOS_MT5_TOKEN is not set; refusing to start an unauthenticated VNC"
    exit 1
  fi
  local pwfile="${WINEPREFIX}/.vncpasswd"
  # The bridge token doubles as the VNC password: one secret, already generated
  # by bootstrap.sh and already required. VNC passwords truncate at 8 chars, so
  # this is weak auth - it is a speed bump in front of a port that should also
  # not be exposed, not a substitute for not exposing it.
  x11vnc -storepasswd "${DANOS_MT5_TOKEN:0:8}" "${pwfile}" >/dev/null 2>&1
  chmod 600 "${pwfile}"
  x11vnc -display "${DISPLAY}" -forever -shared -rfbauth "${pwfile}" \
      -quiet -bg >/dev/null 2>&1 || true
  websockify --web=/usr/share/novnc 6080 localhost:5900 >/dev/null 2>&1 &
  log "noVNC on :6080 - password is the FIRST 8 CHARS of DANOS_MT5_TOKEN"
  log "  (first login and AutoTrading must be done here BY HAND)"
}

bootstrap_wine() {
  if [[ -f "${WINEPREFIX}/.danos-prefix-ready" ]]; then
    log "wine prefix already initialised"
    return
  fi
  log "initialising wine prefix (first run, several minutes - do not interrupt)"
  # wineboot --init does the real work; winecfg returns long before the prefix
  # is usable, which is what made the Python installer fail 6 seconds later.
  wineboot --init >/dev/null 2>&1 || true
  # wineserver -w BLOCKS until the prefix is fully built. This is the wait that
  # was missing.
  wineserver -w || true
  [[ -d "${WINEPREFIX}/drive_c/windows" ]] || { log "FAILED: wine prefix not built"; exit 1; }
  touch "${WINEPREFIX}/.danos-prefix-ready"
  log "wine prefix ready"
}

install_python() {
  if [[ -f "${WIN_PY}" ]] && [[ -f "${WINEPREFIX}/.danos-python-ready" ]]; then
    log "windows python already installed"
    return
  fi

  # THE EMBEDDABLE ZIP, NOT THE .exe INSTALLER. See the Dockerfile: the
  # official installer is a bootstrapper that shells out to msiexec, and under
  # Wine it exits 1 immediately with NO output whatsoever. Unpacking a zip has
  # nothing to fail.
  log "unpacking Python for Windows into the wine prefix"
  mkdir -p "$(dirname "${WIN_PY}")"
  python3 -c "import zipfile,sys; zipfile.ZipFile(sys.argv[1]).extractall(sys.argv[2])" \
      "${PY_EMBED_ZIP}" "$(dirname "${WIN_PY}")" \
    || { log "FAILED: could not unpack ${PY_EMBED_ZIP}"; exit 1; }
  [[ -f "${WIN_PY}" ]] || { log "FAILED: ${WIN_PY} missing after unpack"; exit 1; }

  # The embeddable build ships with site DISABLED, which means no pip and no
  # site-packages. Enabling it is what turns it from a bundled runtime into a
  # usable interpreter.
  local pth
  pth="$(ls "$(dirname "${WIN_PY}")"/python*._pth 2>/dev/null | head -1)"
  [[ -n "${pth}" ]] || { log "FAILED: no ._pth file in the embeddable package"; exit 1; }
  sed -i 's|^#import site|import site|' "${pth}"
  log "enabled site in $(basename "${pth}")"

  log "installing pip"
  wine "${WIN_PY}" /tmp/get-pip.py --no-warn-script-location \
    || { log "FAILED: get-pip.py inside wine"; exit 1; }

  # NUMPY MUST STAY ON 1.x. MetaTrader5 pulls numpy in, and numpy >= 2 calls
  # ucrtbase.dll.crealf, which Wine 8 does not implement:
  #
  #   wine: Call from ... to unimplemented function ucrtbase.dll.crealf, aborting
  #
  # The abort happens at IMPORT time, so every single call into MetaTrader5
  # dies before it does anything. Pinning here rather than hoping pip resolves
  # a compatible version on its own.
  log "installing MetaTrader5 + FastAPI (WINDOWS wheels, inside the prefix)"
  wine "${WIN_PY}" -m pip install --no-warn-script-location \
      "numpy<2" MetaTrader5 fastapi "uvicorn[standard]" \
    || { log "FAILED: pip install inside wine"; exit 1; }

  # Prove the three imports work NOW, at install time, rather than discovering
  # it when the first order is sent. Python writes the result itself: wine
  # cannot initialise its standard streams when stdout is redirected to a file,
  # which fails in a way that looks exactly like an import error.
  log "verifying the imports"
  rm -f "${WINEPREFIX}/drive_c/danos-import-check.txt"
  wine "${WIN_PY}" -c "
import MetaTrader5, fastapi, uvicorn, numpy, pathlib
pathlib.Path(r'C:\\danos-import-check.txt').write_text(
    'MetaTrader5 ' + MetaTrader5.__version__ + ' | fastapi ' + fastapi.__version__ +
    ' | numpy ' + numpy.__version__)
" || true
  if [[ ! -f "${WINEPREFIX}/drive_c/danos-import-check.txt" ]]; then
    log "FAILED: MetaTrader5/fastapi/uvicorn/numpy do not import under wine"
    log "  this is the check that exists so a broken prefix cannot look healthy"
    exit 1
  fi
  log "imports ok: $(cat "${WINEPREFIX}/drive_c/danos-import-check.txt")"
  touch "${WINEPREFIX}/.danos-python-ready"
}

install_terminal() {
  if [[ -f "${TERMINAL}" ]]; then
    log "MT5 terminal already installed"
    return
  fi
  log "downloading MT5 terminal"
  wget -q "${MT5_URL}" -O /tmp/mt5setup.exe
  log "installing MT5 terminal (silent)"
  wine /tmp/mt5setup.exe /auto >/dev/null 2>&1 || true
  sleep 30

  if [[ -f "${TERMINAL}" ]]; then
    return
  fi

  # THIS IS WHERE AN ARM HOST ACTUALLY STOPS, and it is worth being precise
  # because everything BEFORE it succeeds and invites the wrong conclusion:
  # Xvfb, the Wine prefix, Windows Python, MetaTrader5, FastAPI, numpy, and even
  # Wine GUI apps (winecfg, notepad) all run fine under emulation.
  #
  # mt5setup.exe is a genuine amd64 PE, and it dies in Wine's exception
  # dispatch under qemu-user:
  #
  #   err:seh:segv_handler Got unexpected trap 0
  #   err:seh:NtRaiseException Exception frame is not in stack limits
  #
  # qemu's x86-64 emulation does not carry Wine's SEH correctly, so anything
  # that relies on structured exception handling crashes instantly and
  # silently. No flag, no patience and no retry fixes it.
  log "FAILED: the MT5 terminal did not install"
  log ""
  log "  If this host is ARM (Apple Silicon), that is the reason, and it is a"
  log "  hard stop rather than something to wait out. Everything up to this"
  log "  point works under emulation - the terminal installer specifically"
  log "  crashes in Wine's exception dispatch under qemu."
  log ""
  log "  The bridge's supported target is an x86_64 host. Run it there."
  log ""
  # Exiting rather than starting RPyC. A bridge with no terminal answers its
  # port, passes its healthcheck, and cannot trade - which is precisely the
  # "everything is green and nothing works" state this codebase exists to
  # refuse.
  exit 1
}

start_terminal() {
  if pgrep -f terminal64.exe >/dev/null 2>&1; then
    log "terminal already running"
    return
  fi
  log "starting MT5 terminal"
  wine "${TERMINAL}" >/dev/null 2>&1 &
  sleep 20
}

serve() {
  start_xvfb
  start_vnc
  bootstrap_wine
  install_python
  install_terminal
  start_terminal

  log "starting the REST bridge on :${DANOS_BRIDGE_PORT:-8084}"
  log ""
  log "  IF THIS IS THE FIRST RUN: open noVNC, log into account"
  log "  ${DANOS_MT5_LOGIN:-<login>} on ${DANOS_MT5_SERVER:-<server>}, then"
  log "  ENABLE THE AUTOTRADING BUTTON. Without it every order is rejected"
  log "  with retcode 10027 while everything else looks perfectly healthy."
  log ""
  exec wine "${WIN_PY}" /opt/bridge_server.py
}

healthcheck() {
  # HEALTHY MEANS THE TERMINAL COULD ACTUALLY TRADE, not that a port answers.
  #
  # This used to pgrep rpyc_server.py and probe 18812 - both stale after the
  # REST rewrite, so a plain `docker run` reported permanently unhealthy while
  # the bridge worked perfectly. Compose overrides the healthcheck, which is
  # why it went unnoticed.
  #
  # It also used to accept "the port answers" as healthy. A terminal that is
  # logged out answers its port and rejects every order, which is the exact
  # green-while-broken state this project keeps having to dig out of. So
  # /health is asked for logged_in AND autotrading.
  [[ -n "${DANOS_MT5_TOKEN:-}" ]] || exit 1
  pgrep -f bridge_server.py >/dev/null 2>&1 || exit 1
  wine "${WIN_PY}" -c "
import json, os, sys, urllib.request
port = os.environ.get('DANOS_BRIDGE_PORT', '8084')
req = urllib.request.Request(
    'http://127.0.0.1:' + port + '/health',
    headers={'Authorization': 'Bearer ' + os.environ['DANOS_MT5_TOKEN']})
d = json.load(urllib.request.urlopen(req, timeout=10))
sys.exit(0 if d['logged_in'] and d['autotrading'] else 1)
" >/dev/null 2>&1 || exit 1
  exit 0
}

case "${1:-serve}" in
  serve)       serve ;;
  healthcheck) healthcheck ;;
  shell)       exec /bin/bash ;;
  *)           log "unknown command: $1"; exit 1 ;;
esac
