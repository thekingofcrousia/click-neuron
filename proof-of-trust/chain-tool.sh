#!/usr/bin/env bash
# chain — read the proof-of-trust chain without typing a loop.
# Jeremiah reached for jq and a pretty-printer (2026-12-30);
# give the machine the tool it asks for.
#
#   chain        last 20 records, pretty
#   chain 5      last 5 records, pretty
#   chain -f     follow new records live, pretty
set -euo pipefail

CHAIN_FILE="${CHAIN_FILE:-/var/lib/proof-of-trust/chain.jsonl}"
N=20
FOLLOW=0

case "${1:-}" in
  "") ;;
  -f|--follow) FOLLOW=1 ;;
  *[!0-9]*)
    echo "usage: chain [N|-f]" >&2
    exit 2
    ;;
  *) N="$1" ;;
esac

pretty() {
  if command -v jq >/dev/null 2>&1; then
    jq --unbuffered .
  else
    python3 -u -c 'import json,sys
for line in sys.stdin:
    line = line.strip()
    if line:
        print(json.dumps(json.loads(line), indent=2))'
  fi
}

if [ "$FOLLOW" = 1 ]; then
  tail -n "$N" -f "$CHAIN_FILE" | pretty
else
  tail -n "$N" "$CHAIN_FILE" | pretty
fi
