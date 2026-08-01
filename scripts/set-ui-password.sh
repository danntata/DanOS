#!/usr/bin/env bash
# Set the operator password for the vault and Mission Control.
#
# ONE OPERATOR, ONE PASSWORD. There is no reset link and no recovery email -
# this is the only way to set or change it, and it needs shell access to the
# host, which is itself part of the control.
#
# The plaintext never leaves this process: it is hashed with scrypt here and
# only the hash goes into .env.

set -euo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
cd "$ROOT"

GREEN=$'\033[0;32m'; RED=$'\033[0;31m'; YELLOW=$'\033[0;33m'; NC=$'\033[0m'
die() { printf '  %s✗%s %s\n' "$RED" "$NC" "$1"; exit 1; }

[[ -f .env ]] || die "no .env. Run ./scripts/bootstrap.sh first."

echo ""
echo "DanOS operator password"
echo "──────────────────────────────────────"
echo "  Guards the vault (writes broker credentials) and Mission Control."
echo "  Minimum 12 characters. Length beats symbols."
echo ""

# -s so it never appears on screen or in scrollback.
read -r -s -p "  New password: " pw1; echo ""
read -r -s -p "  Again:        " pw2; echo ""
[[ "$pw1" == "$pw2" ]] || die "they do not match"

HASH="$(DANOS_NEW_PW="$pw1" uv run python -c '
import os, sys
from danos_webauth import AuthError, hash_password
try:
    print(hash_password(os.environ["DANOS_NEW_PW"]))
except AuthError as e:
    print(f"ERR {e}", file=sys.stderr); sys.exit(1)
')" || die "refused (see above)"
unset pw1 pw2

# A signing secret too, if there is not one already. Rotating it logs everyone
# out, which is why it is only generated when missing.
if ! grep -qE '^DANOS_UI_SESSION_SECRET=.{32,}' .env; then
  SECRET="$(openssl rand -hex 32)"
  if grep -qE '^DANOS_UI_SESSION_SECRET=' .env; then
    sed -i '' "s|^DANOS_UI_SESSION_SECRET=.*|DANOS_UI_SESSION_SECRET=${SECRET}|" .env
  else
    printf 'DANOS_UI_SESSION_SECRET=%s\n' "$SECRET" >> .env
  fi
fi

# The hash contains $ and / and +, so sed would mangle it. Rewrite the line in
# Python instead of trying to escape it.
DANOS_NEW_HASH="$HASH" uv run python - <<'PY'
import os, pathlib, re
env = pathlib.Path(".env")
lines = env.read_text().splitlines()
value = "DANOS_UI_PASSWORD_HASH=" + os.environ["DANOS_NEW_HASH"]
out, replaced = [], False
for line in lines:
    if re.match(r"^DANOS_UI_PASSWORD_HASH=", line):
        out.append(value); replaced = True
    else:
        out.append(line)
if not replaced:
    out.append(value)
env.write_text("\n".join(out) + "\n")
PY
chmod 600 .env

printf '  %s✓%s password set (scrypt hash in .env, plaintext never written)\n' "$GREEN" "$NC"
echo "──────────────────────────────────────"
printf '  %sRestart the surfaces to pick it up:%s\n' "$YELLOW" "$NC"
echo "    docker compose up -d --force-recreate config dashboard"
echo ""
