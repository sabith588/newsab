#!/usr/bin/env bash
set -uo pipefail

[ -d /tmp/state ] || exit 0
[ -d data ] || exit 0

find data -maxdepth 1 -type f \( -name '*.json' -o -name 'heartbeat' \) \
  -exec cp -f {} /tmp/state/ \; 2>/dev/null

git -C /tmp/state add -A
if git -C /tmp/state diff --cached --quiet; then
  exit 0
fi

if git -C /tmp/state log -1 --format=%s 2>/dev/null | grep -q '^state'; then
  git -C /tmp/state commit -q --amend --no-edit
else
  git -C /tmp/state commit -q -m "state $(date -u +%FT%TZ)"
fi

git -C /tmp/state push -q -f origin state 2>/dev/null || echo "push failed"
