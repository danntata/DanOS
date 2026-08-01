#!/usr/bin/env bash
# Apply pending migrations to a RUNNING database.
#
# WHY THIS HAD TO EXIST. docker-entrypoint-initdb.d only runs when the data
# directory is EMPTY. Every migration written after the first `docker compose
# up` was therefore silently skipped - not failed, skipped - and the first
# symptom was a service crash-looping on
#
#   InvalidPasswordError: password authentication failed for user "danos_dashboard"
#
# because migration 004 had created that role on precisely zero machines. A
# migration mechanism that only works on fresh installs is not one.
#
# Idempotent by design: every migration re-runs safely (CREATE ... IF NOT
# EXISTS, CREATE OR REPLACE, DROP CONSTRAINT IF EXISTS), and applied files are
# recorded so a normal run is a no-op. Re-running is always safe.

set -euo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
cd "$ROOT"

GREEN=$'\033[0;32m'; RED=$'\033[0;31m'; YELLOW=$'\033[0;33m'; NC=$'\033[0m'
ok()   { printf '  %s✓%s %s\n' "$GREEN" "$NC" "$1"; }
skip() { printf '  %s·%s %s\n' "$YELLOW" "$NC" "$1"; }
die()  { printf '  %s✗%s %s\n' "$RED" "$NC" "$1"; exit 1; }

[[ -f .env ]] || die "no .env. Run ./scripts/bootstrap.sh first."
# shellcheck disable=SC1091
set -a; source .env; set +a

DB_USER="${DANOS_DB_USER:-danos}"
DB_NAME="${DANOS_DB_NAME:-danos}"
: "${DANOS_DB_PASSWORD:?DANOS_DB_PASSWORD is not set in .env}"
: "${DANOS_DASHBOARD_PASSWORD:?DANOS_DASHBOARD_PASSWORD is not set in .env - bootstrap.sh generates it}"
: "${DANOS_ADMIN_PASSWORD:?DANOS_ADMIN_PASSWORD is not set in .env - bootstrap.sh generates it}"
: "${DANOS_MCP_PASSWORD:?DANOS_MCP_PASSWORD is not set in .env - bootstrap.sh generates it}"

echo ""
echo "DanOS migrations"
echo "──────────────────────────────────────"

docker compose ps timescale --format '{{.Status}}' 2>/dev/null | grep -q "Up" \
  || die "timescale is not running. docker compose up -d timescale"

psql_run() {
  docker compose exec -T \
    -e PGPASSWORD="$DANOS_DB_PASSWORD" \
    -e DANOS_DASHBOARD_PASSWORD="$DANOS_DASHBOARD_PASSWORD" \
    -e DANOS_ADMIN_PASSWORD="$DANOS_ADMIN_PASSWORD" \
    -e DANOS_MCP_PASSWORD="$DANOS_MCP_PASSWORD" \
    timescale psql -U "$DB_USER" -d "$DB_NAME" -v ON_ERROR_STOP=1 "$@"
}

# The ledger of what has been applied. Created here rather than in a migration,
# because a migration that records migrations cannot record itself.
psql_run -qtAc "
  CREATE TABLE IF NOT EXISTS schema_migrations (
    filename    TEXT PRIMARY KEY,
    applied_at  TIMESTAMPTZ NOT NULL DEFAULT now()
  );" >/dev/null

applied=0
for file in db/migrations/*.sql; do
  name="$(basename "$file")"
  if psql_run -qtAc "SELECT 1 FROM schema_migrations WHERE filename = '${name}'" | grep -q 1; then
    skip "$name (already applied)"
    continue
  fi

  # Every migration in this tree is written to be re-runnable, so applying one
  # that a fresh-install initdb already ran is harmless - it just gets recorded.
  if psql_run -q -f "/docker-entrypoint-initdb.d/${name}" >/dev/null 2>&1; then
    psql_run -qtAc \
      "INSERT INTO schema_migrations (filename) VALUES ('${name}')
       ON CONFLICT DO NOTHING;" >/dev/null
    ok "$name"
    applied=$((applied + 1))
  else
    # Show the real error rather than the swallowed one.
    printf '\n'
    psql_run -f "/docker-entrypoint-initdb.d/${name}" 2>&1 | tail -8
    die "$name FAILED - nothing after it was applied"
  fi
done

echo "──────────────────────────────────────"
if [[ $applied -eq 0 ]]; then
  printf '%sup to date%s\n\n' "$GREEN" "$NC"
else
  printf '%s%d migration(s) applied%s\n\n' "$GREEN" "$applied" "$NC"
fi
