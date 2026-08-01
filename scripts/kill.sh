#!/usr/bin/env bash
# Stop the desk. Works with the database down, the runner wedged and every
# DanOS container stopped, because all it does is create a file.
#
#   ./scripts/kill.sh "spread blew out"
#   ./scripts/kill.sh --clear
#
# It does NOT flatten the book: that needs a broker connection, and this has to
# keep working when there isn't one. It stops the desk opening anything new.
# To close what is already open, use the admin page, or MetaTrader directly.
set -euo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
KILL="${DANOS_KILL_FILE_HOST:-$ROOT/data/runtime/KILL}"
RED=$'\033[0;31m'; GREEN=$'\033[0;32m'; NC=$'\033[0m'

if [[ "${1:-}" == "--clear" ]]; then
    if [[ -f "$KILL" ]]; then
        rm -f "$KILL"
        printf '  %s✓%s cleared %s - the desk may trade again\n' "$GREEN" "$NC" "$KILL"
    else
        printf '  not engaged (no %s)\n' "$KILL"
    fi
    exit 0
fi

mkdir -p "$(dirname "$KILL")"
printf '%s\n' "${1:-halted by $(whoami) at $(date -u +%FT%TZ)}" > "$KILL"
printf '\n  %sDESK HALTED%s\n' "$RED" "$NC"
printf '  %s\n' "$KILL"
printf '  reason: %s\n\n' "$(cat "$KILL")"
printf '  Open positions are UNTOUCHED. Close them on the admin page or in\n'
printf '  MetaTrader. Clear this switch with:  ./scripts/kill.sh --clear\n\n'
