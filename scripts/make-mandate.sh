#!/usr/bin/env bash
# Write a risk mandate.
#
# The runner refuses to start without one, and told you to "see docs for how to
# write one" - docs that did not exist. This is those docs, executable.
#
# THE MANDATE IS THE L3 RISK BOUNDARY. It is a file on purpose, not a pile of
# environment variables: a typo in a compose file that silently widens a risk
# limit is exactly the failure this design refuses to allow, and a file has a
# version number and a modification time that a `docker compose up` does not.
#
# The defaults below are DELIBERATELY SMALL. They are sized for a first run on
# a demo account, not for the account you eventually want to trade. Read every
# number before you use this in anger; they are yours, not mine.

set -euo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
OUT="${DANOS_MANDATE_FILE:-$ROOT/data/runtime/mandate.json}"

# ── the numbers ──────────────────────────────────────────────────────────────
# Every one of these is a hard ceiling the desk cannot exceed, checked in-path
# on every order by the L3 validator. They are not targets.

DAYS="${DANOS_MANDATE_DAYS:-90}"          # expiry: an expired mandate STOPS trading
RISK_PCT="${DANOS_MANDATE_RISK_PCT:-0.5}" # of equity, per trade
DAILY_LOSS="${DANOS_MANDATE_DAILY_LOSS:-200}"
MAX_EXPOSURE="${DANOS_MANDATE_MAX_EXPOSURE:-5000}"
MAX_POSITIONS="${DANOS_MANDATE_MAX_POSITIONS:-2}"
MAX_ORDERS_HOUR="${DANOS_MANDATE_MAX_ORDERS:-6}"
DRAWDOWN_PCT="${DANOS_MANDATE_DRAWDOWN_PCT:-8}"
MAX_VOLUME="${DANOS_MANDATE_MAX_VOLUME:-0.01}"  # lots, per symbol

GREEN=$'\033[0;32m'; YELLOW=$'\033[0;33m'; RED=$'\033[0;31m'; NC=$'\033[0m'
die() { printf '  %s✗%s %s\n' "$RED" "$NC" "$1"; exit 1; }

echo ""
echo "DanOS mandate"
echo "──────────────────────────────────────"

# The universe comes from .env so the mandate and the runner cannot disagree
# about which symbols exist - a symbol the runner scans and the mandate does
# not name is refused on every order, which looks like a broken strategy.
if [[ -f "$ROOT/.env" ]]; then
    # shellcheck disable=SC1091
    UNIVERSE="$(grep -E '^DANOS_UNIVERSE=' "$ROOT/.env" | cut -d= -f2- || true)"
fi
UNIVERSE="${DANOS_UNIVERSE:-${UNIVERSE:-}}"
[[ -n "$UNIVERSE" ]] || die "DANOS_UNIVERSE is not set in .env (e.g. XAUUSD:5m,EURUSD:5m)"

if [[ -f "$OUT" ]]; then
    printf '  %s!%s %s already exists.\n' "$YELLOW" "$NC" "$OUT"
    printf '    A mandate is versioned and never edited in place. Move it aside\n'
    printf '    first if you mean to replace it:\n\n'
    printf '      mv %s %s.$(date +%%s)\n\n' "$OUT" "$OUT"
    exit 1
fi

mkdir -p "$(dirname "$OUT")"

UNIVERSE="$UNIVERSE" DAYS="$DAYS" RISK_PCT="$RISK_PCT" DAILY_LOSS="$DAILY_LOSS" \
MAX_EXPOSURE="$MAX_EXPOSURE" MAX_POSITIONS="$MAX_POSITIONS" \
MAX_ORDERS_HOUR="$MAX_ORDERS_HOUR" DRAWDOWN_PCT="$DRAWDOWN_PCT" \
MAX_VOLUME="$MAX_VOLUME" OUT="$OUT" \
python3 - <<'PY'
import json, os
from datetime import UTC, datetime, timedelta

# Asset class per symbol. Guessed from the ticker, and NAMED in the output so a
# wrong guess is visible rather than buried - the class drives sizing.
def asset_class(symbol: str) -> str:
    s = symbol.upper()
    if s.startswith(("XAU", "XAG", "XPT", "XPD")):
        return "metal"
    if s.endswith(("USD", "EUR", "GBP", "JPY", "CHF", "AUD", "NZD", "CAD")) and len(s) == 6:
        return "fx"
    return "index"

pairs = [p.strip() for p in os.environ["UNIVERSE"].split(",") if p.strip()]
symbols = []
seen = set()
for pair in pairs:
    sym = pair.split(":")[0].strip().upper()
    if sym in seen:
        continue
    seen.add(sym)
    symbols.append({
        "symbol": sym,
        "asset_class": asset_class(sym),
        "max_volume": os.environ["MAX_VOLUME"],
    })

mandate = {
    "version": 1,
    "expires_at": (
        datetime.now(UTC) + timedelta(days=int(os.environ["DAYS"]))
    ).isoformat(),
    "symbols": symbols,
    "max_risk_pct_per_trade": float(os.environ["RISK_PCT"]),
    "daily_loss_cap": os.environ["DAILY_LOSS"],
    "max_open_exposure": os.environ["MAX_EXPOSURE"],
    "max_open_positions": int(os.environ["MAX_POSITIONS"]),
    "max_orders_per_hour": int(os.environ["MAX_ORDERS_HOUR"]),
    "drawdown_ceiling_pct": float(os.environ["DRAWDOWN_PCT"]),
    # A forecast with no narrative check is half a decision. Left False so the
    # desk stands down when the token governor is exhausted rather than trading
    # on the quantitative half alone.
    "accept_kronos_only": False,
    "slippage_baseline_bps": 3.0,
    "max_forecast_age_seconds": 900.0,
}

# VALIDATE BEFORE WRITING. A mandate that fails validation at runner start is a
# crash loop; one that fails here is a message.
try:
    from danos_contracts.mandate import Mandate
    Mandate.model_validate(mandate)
except ImportError:
    pass  # not in the venv - the runner will validate it

with open(os.environ["OUT"], "w") as fh:
    json.dump(mandate, fh, indent=2)
    fh.write("\n")

print(f"  symbols:            {', '.join(s['symbol'] + ' (' + s['asset_class'] + ')' for s in symbols)}")
print(f"  max volume/symbol:  {os.environ['MAX_VOLUME']} lots")
print(f"  risk per trade:     {os.environ['RISK_PCT']}% of equity")
print(f"  daily loss cap:     {os.environ['DAILY_LOSS']}")
print(f"  max open exposure:  {os.environ['MAX_EXPOSURE']}")
print(f"  max positions:      {os.environ['MAX_POSITIONS']}")
print(f"  max orders/hour:    {os.environ['MAX_ORDERS_HOUR']}")
print(f"  drawdown ceiling:   {os.environ['DRAWDOWN_PCT']}%")
print(f"  expires:            {mandate['expires_at'][:10]} ({os.environ['DAYS']} days)")
PY

chmod 600 "$OUT"
echo "──────────────────────────────────────"
printf '  %s✓%s wrote %s\n' "$GREEN" "$NC" "$OUT"
echo ""
echo "  These are CEILINGS, not targets, and they are deliberately small."
echo "  Read them before trading anything you care about. To change one:"
echo ""
echo "    mv $OUT $OUT.bak"
echo "    DANOS_MANDATE_RISK_PCT=1.0 ./scripts/make-mandate.sh"
echo ""
