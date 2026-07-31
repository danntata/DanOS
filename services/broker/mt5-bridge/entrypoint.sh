#!/usr/bin/env bash
# MT5 bridge entrypoint. Xvfb -> Wine -> MT5 terminal -> RPyC.
#
# First run is NOT unattended, and pretending otherwise wastes a day. MT5 shows
# a login dialog and AutoTrading must be enabled by hand once. Open noVNC on
# :6080, do it, and the state persists in the /wine volume from then on.

set -euo pipefail

WINEPREFIX="${WINEPREFIX:-/wine}"
export WINEPREFIX
export DISPLAY="${DISPLAY:-:99}"

MT5_URL="https://download.mql5.com/cdn/web/metaquotes.software.corp/mt5/mt5setup.exe"
PY_INSTALLER="/tmp/python-installer.exe"
WIN_PY="${WINEPREFIX}/drive_c/Python311/python.exe"
TERMINAL="${WINEPREFIX}/drive_c/Program Files/MetaTrader 5/terminal64.exe"

log() { printf '%s [entrypoint] %s\n' "$(date -u +%H:%M:%S)" "$1"; }

start_xvfb() {
  if ! pgrep -x Xvfb >/dev/null 2>&1; then
    log "starting Xvfb on ${DISPLAY}"
    Xvfb "${DISPLAY}" -screen 0 1280x900x24 -nolisten tcp &
    sleep 2
  fi
}

start_vnc() {
  # The one-time manual login surface. Not published to the host by compose;
  # reach it over the compose network or an SSH tunnel.
  x11vnc -display "${DISPLAY}" -forever -shared -nopw -quiet -bg >/dev/null 2>&1 || true
  websockify --web=/usr/share/novnc 6080 localhost:5900 >/dev/null 2>&1 &
  log "noVNC on :6080 (first login and AutoTrading must be done here BY HAND)"
}

bootstrap_wine() {
  if [[ ! -d "${WINEPREFIX}/drive_c" ]]; then
    log "initialising wine prefix (first run, takes a few minutes)"
    winecfg /v win10 >/dev/null 2>&1 || true
    sleep 5
  fi
}

install_python() {
  if [[ -f "${WIN_PY}" ]]; then
    log "windows python already installed"
    return
  fi
  log "installing Python for Windows into the wine prefix"
  wine "${PY_INSTALLER}" /quiet InstallAllUsers=1 TargetDir='C:\Python311' \
      PrependPath=1 Include_test=0 >/dev/null 2>&1 || true
  sleep 10
  [[ -f "${WIN_PY}" ]] || { log "FAILED: windows python did not install"; exit 1; }

  log "installing MetaTrader5 + rpyc (WINDOWS wheels, inside the prefix)"
  wine "${WIN_PY}" -m pip install --no-warn-script-location --quiet \
      MetaTrader5 rpyc || { log "FAILED: pip install inside wine"; exit 1; }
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
  [[ -f "${TERMINAL}" ]] || log "WARNING: terminal not found at the expected path; check noVNC"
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

  log "starting RPyC server"
  log ""
  log "  IF THIS IS THE FIRST RUN: open noVNC, log into account"
  log "  ${DANOS_MT5_LOGIN:-<login>} on ${DANOS_MT5_SERVER:-<server>}, then"
  log "  ENABLE THE AUTOTRADING BUTTON. Without it every order is rejected"
  log "  with retcode 10027 while everything else looks perfectly healthy."
  log ""
  exec wine "${WIN_PY}" /opt/rpyc_server.py
}

healthcheck() {
  # Healthy means the RPyC port answers. It does NOT mean the terminal is logged
  # in or AutoTrading is on - Mt5Bridge.connect() checks both, loudly, and that
  # distinction is deliberate: a container that reports healthy while refusing
  # every order is worse than one that reports unhealthy.
  pgrep -f rpyc_server.py >/dev/null 2>&1 || exit 1
  (echo > /dev/tcp/127.0.0.1/18812) >/dev/null 2>&1 || exit 1
  exit 0
}

case "${1:-serve}" in
  serve)       serve ;;
  healthcheck) healthcheck ;;
  shell)       exec /bin/bash ;;
  *)           log "unknown command: $1"; exit 1 ;;
esac
