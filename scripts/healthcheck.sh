#!/usr/bin/env bash
# DanOS healthcheck. Green must mean green.
#
# Every check either passes for a verifiable reason or fails with the remediation.
# A healthcheck that reports OK while something is quietly broken is worse than
# no healthcheck, because it is the thing you trust at 3am.

set -uo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
cd "$ROOT"

RED=$'\033[0;31m'; GRN=$'\033[0;32m'; YEL=$'\033[0;33m'; NC=$'\033[0m'
PASS=0; FAIL=0; WARN=0

ok()   { printf "  %s✓%s %s\n" "$GRN" "$NC" "$1"; PASS=$((PASS+1)); }
bad()  { printf "  %s✗%s %s\n     %s→ %s%s\n" "$RED" "$NC" "$1" "$YEL" "$2" "$NC"; FAIL=$((FAIL+1)); }
warn() { printf "  %s!%s %s\n" "$YEL" "$NC" "$1"; WARN=$((WARN+1)); }

# shellcheck disable=SC1091
[[ -f .env ]] && set -a && source .env && set +a
BIND="${DANOS_BIND:-127.0.0.1}"
DB_USER="${DANOS_DB_USER:-danos}"
DB_NAME="${DANOS_DB_NAME:-danos}"
COMPOSE="docker compose"

echo ""
echo "DanOS healthcheck"
echo "─────────────────"

echo ""
echo "Containers"
for svc in timescale redis config; do
  state=$($COMPOSE ps --format '{{.Service}} {{.State}}' 2>/dev/null | awk -v s="$svc" '$1==s{print $2}')
  health=$($COMPOSE ps --format '{{.Service}} {{.Health}}' 2>/dev/null | awk -v s="$svc" '$1==s{print $2}')
  if [[ "$state" == "running" && ( "$health" == "healthy" || -z "$health" ) ]]; then
    ok "$svc running${health:+ ($health)}"
  elif [[ "$state" == "running" ]]; then
    bad "$svc running but $health" "docker compose logs $svc --tail 50"
  else
    bad "$svc is ${state:-absent}" "docker compose up -d $svc"
  fi
done

echo ""
echo "Database"
if $COMPOSE exec -T timescale pg_isready -U "$DB_USER" -d "$DB_NAME" >/dev/null 2>&1; then
  ok "accepting connections"

  q() { $COMPOSE exec -T timescale psql -U "$DB_USER" -d "$DB_NAME" -tAc "$1" 2>/dev/null | tr -d '[:space:]'; }

  [[ "$(q "SELECT 1 FROM pg_extension WHERE extname='timescaledb'")" == "1" ]] \
    && ok "timescaledb extension" \
    || bad "timescaledb extension missing" "migrations did not run; docker compose down -v && up -d"

  tables=$(q "SELECT count(*) FROM information_schema.tables WHERE table_schema='public' AND table_type='BASE TABLE'")
  [[ "${tables:-0}" -ge 10 ]] \
    && ok "schema present ($tables tables)" \
    || bad "only ${tables:-0} tables" "migrations incomplete; check docker compose logs timescale"

  # The irreversible one. segmentby cannot be changed later without rewriting
  # every chunk, so it is checked explicitly rather than assumed.
  [[ "$(q "SELECT attname FROM timescaledb_information.compression_settings WHERE hypertable_name='events' AND segmentby_column_index=1")" == "trace_id" ]] \
    && ok "events compress_segmentby = trace_id" \
    || bad "events segmentby is NOT trace_id" "the trace view will degrade permanently; recreate the events hypertable"

  [[ "$(q "SELECT count(*) FROM pg_indexes WHERE tablename='events' AND indexname='events_trace_idx'")" == "1" ]] \
    && ok "events trace_id index" \
    || bad "events_trace_idx missing" "CREATE INDEX events_trace_idx ON events (trace_id, ts);"

  # events must never have a retention policy.
  [[ "$(q "SELECT count(*) FROM timescaledb_information.jobs WHERE proc_name='policy_retention'")" == "0" ]] \
    && ok "no retention policies (events kept forever)" \
    || bad "a retention policy exists" "DROP it. The events table is the audit log and is never deleted."

  # The constraint that stands between the machine and real money.
  if $COMPOSE exec -T timescale psql -U "$DB_USER" -d "$DB_NAME" -q \
      -c "INSERT INTO mode_transitions (from_mode,to_mode,promoted,human_confirmed_by) VALUES ('demo','micro_live',true,NULL);" >/dev/null 2>&1; then
    bad "a promotion with NO human was accepted" "the promotion_needs_human constraint is missing; re-apply 001_init.sql"
  else
    ok "promotion without a human is rejected by the schema"
  fi
else
  bad "database not accepting connections" "docker compose logs timescale --tail 50"
fi

echo ""
echo "Redis"
if $COMPOSE exec -T redis redis-cli ping 2>/dev/null | grep -q PONG; then
  ok "responding"
  policy=$($COMPOSE exec -T redis redis-cli CONFIG GET maxmemory-policy 2>/dev/null | tail -1 | tr -d '[:space:]')
  [[ "$policy" == "noeviction" ]] \
    && ok "maxmemory-policy = noeviction (events are never silently dropped)" \
    || bad "maxmemory-policy is '$policy'" "must be noeviction; a full bus must reject writes, not discard audit events"
else
  bad "redis not responding" "docker compose logs redis --tail 50"
fi

echo ""
echo "Vault"
CONFIG_URL="http://${BIND}:${DANOS_CONFIG_PORT:-8081}"
if health_json=$(curl -fsS --max-time 5 "$CONFIG_URL/health" 2>/dev/null); then
  if echo "$health_json" | grep -q '"vault_locked":true'; then
    bad "vault is LOCKED" "master key missing or unreadable; check DANOS_MASTER_KEY_PATH and chmod 600"
  else
    ok "vault unlocked"
    tracked=$(echo "$health_json" | sed -n 's/.*"secrets_tracked_for_redaction":\([0-9]*\).*/\1/p')
    ok "redaction tracking ${tracked:-0} secret(s)"
  fi

  # Staleness: a `docker compose build` can FAIL while `up -d` happily starts
  # the previous image, giving a green deploy that serves last week's code.
  # Comparing the running registry fingerprint against the source catches it.
  running_fp=$(echo "$health_json" | sed -n 's/.*"registry_fingerprint":"\([^"]*\)".*/\1/p')
  source_fp=$(uv run --quiet python -c \
    'from danos_config.registry import registry_fingerprint; print(registry_fingerprint())' \
    2>/dev/null || echo "")
  if [[ -n "$running_fp" && -n "$source_fp" ]]; then
    if [[ "$running_fp" == "$source_fp" ]]; then
      ok "container matches source (registry $running_fp)"
    else
      bad "container is running STALE code (running $running_fp, source $source_fp)" \
          "docker compose build config && docker compose up -d --force-recreate config"
    fi
  fi

  if ready_json=$(curl -fsS --max-time 5 "$CONFIG_URL/readiness" 2>/dev/null); then
    if echo "$ready_json" | grep -q '"ready":true'; then
      ok "all required keys present"
    else
      missing=$(echo "$ready_json" | sed -n 's/.*"missing_required":\[\([^]]*\)\].*/\1/p' | tr -d '"')
      warn "keys still needed: ${missing:-unknown}"
      warn "add them at $CONFIG_URL/docs  (never paste them into a terminal or chat)"
    fi
  fi
else
  bad "vault not reachable at $CONFIG_URL" "docker compose logs config --tail 50"
fi

echo ""
echo "Security posture"
if $COMPOSE ps --format '{{.Ports}}' 2>/dev/null | grep -q '0\.0\.0\.0'; then
  bad "a service is bound to 0.0.0.0" "set DANOS_BIND to 127.0.0.1 or your Tailscale IP in .env, then recreate"
else
  ok "nothing bound to 0.0.0.0"
fi

if git rev-parse --git-dir >/dev/null 2>&1; then
  if git ls-files 2>/dev/null | grep -qE '(^|/)(\.env$|secrets/|.*\.key$|.*\.sealed$)'; then
    bad "secrets are tracked by git" "git rm --cached the offending paths immediately"
  else
    ok "no secrets tracked by git"
  fi
fi

echo ""
echo "─────────────────"
if (( FAIL > 0 )); then
  printf "%s%d failed%s, %d passed, %d warnings\n\n" "$RED" "$FAIL" "$NC" "$PASS" "$WARN"
  exit 1
fi
printf "%sAll %d checks passed%s%s\n\n" "$GRN" "$PASS" "$NC" "$( ((WARN>0)) && echo " ($WARN warnings)")"
exit 0
