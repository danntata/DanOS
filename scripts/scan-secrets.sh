#!/usr/bin/env bash
# Scan TRACKED files for credential shapes.
#
# This exists because real credentials passed through this project's chat and
# its .env: a Telegram bot token and a live MT5 demo login. None of them are in
# git, and this is what keeps it that way.
#
# It scans `git ls-files` rather than the working tree, deliberately: .env,
# secrets/ and data/ are gitignored, and scanning them would report findings
# nobody can act on while training everyone to ignore the output.
#
# Patterns are SHAPES, not a wordlist. "password" appearing in a comment is
# fine; forty-eight hex characters assigned to something called PASSWORD is not.

set -euo pipefail

RED=$'\033[0;31m'; GREEN=$'\033[0;32m'; YELLOW=$'\033[0;33m'; NC=$'\033[0m'
FOUND=0

report() {
  FOUND=$((FOUND + 1))
  printf '%s✗ %s%s\n' "$RED" "$1" "$NC"
  printf '%s\n' "$2" | sed 's/^/    /'
}

# Files where a long random-looking string is legitimate and expected.
EXCLUDE_RE='^(uv\.lock|.*\.lock|.*\.min\.js|scripts/scan-secrets\.sh|\.github/workflows/ci\.yml)$'

files() { git ls-files | grep -Ev "$EXCLUDE_RE" || true; }

scan() {
  # `if`, not `[[ ... ]] && report`. The && form returns 1 when there is
  # nothing to report, and under `set -e` that ends the script silently on a
  # CLEAN scan - a secret scanner that exits early and quietly on success is
  # the worst possible version of this file.
  local label="$1" pattern="$2" ci="${3:-}"
  local hits
  if [[ "$ci" == "-i" ]]; then
    hits=$(files | xargs -r grep -IniE "$pattern" 2>/dev/null || true)
  else
    hits=$(files | xargs -r grep -InE "$pattern" 2>/dev/null || true)
  fi

  # A line may exempt itself with `danos:allow-secret`. Tests that exercise
  # redaction and vault storage NEED strings shaped like real credentials, and
  # the alternative - weakening the pattern until those stop matching - would
  # blind the scanner to the actual thing it is looking for. The marker keeps
  # every exception visible and greppable.
  hits=$(printf '%s\n' "$hits" | grep -v 'danos:allow-secret' || true)

  if [[ -n "$hits" ]]; then
    report "$label" "$hits"
  fi
}

echo ""
echo "Secret scan  ($(files | wc -l | tr -d ' ') tracked files)"
echo "──────────────────────────────────────"

# Telegram bot token: <digits>:<35-ish base64ish>. Unmistakable shape, and one
# genuinely leaked into a test fixture earlier in this project's life.
scan "Telegram bot token" '[0-9]{8,10}:AA[A-Za-z0-9_-]{30,}'

# Vendor API keys with distinctive prefixes.
scan "OpenAI/Anthropic-style API key" '\b(sk-[A-Za-z0-9_-]{20,}|sk-ant-[A-Za-z0-9_-]{20,})'
scan "AWS access key id" '\bAKIA[0-9A-Z]{16}\b'
scan "Slack token" '\bxox[baprs]-[A-Za-z0-9-]{10,}'
scan "Private key block" '-----BEGIN [A-Z ]*PRIVATE KEY-----'

# A long hex/base64 blob ASSIGNED to something that sounds like a credential.
# The assignment is what makes it a finding: a bare hash in a comment is not.
scan "Credential-shaped assignment" \
  '(password|passwd|secret|token|api_?key|master_?key)[[:space:]]*[=:][[:space:]]*["'"'"']?[A-Za-z0-9+/_-]{24,}' -i

# .env must never be tracked, whatever it contains.
if git ls-files --error-unmatch .env >/dev/null 2>&1; then
  report ".env is TRACKED" "It holds generated passwords. Remove it: git rm --cached .env"
fi

# The vault and the master key are likewise never committed.
for path in secrets/master.key data/vault; do
  if git ls-files --error-unmatch "$path" >/dev/null 2>&1; then
    report "$path is TRACKED" "This is the vault's root of trust. It must never be in git."
  fi
done

echo "──────────────────────────────────────"
if [[ $FOUND -eq 0 ]]; then
  printf '%s✓ clean%s\n\n' "$GREEN" "$NC"
  exit 0
fi

printf '%s%d finding(s)%s\n' "$RED" "$FOUND" "$NC"
printf '%sIf a real credential is in history, rotating it is the fix.%s\n' "$YELLOW" "$NC"
printf '%sRemoving the line does not un-leak it.%s\n\n' "$YELLOW" "$NC"
exit 1
