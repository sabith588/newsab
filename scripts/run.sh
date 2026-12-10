#!/usr/bin/env bash
set -uo pipefail

python -u main.py &
BOT=$!

for _ in $(seq 1 68); do
  sleep 300
  bash scripts/save.sh
  kill -0 "$BOT" 2>/dev/null || break
done

kill -TERM "$BOT" 2>/dev/null || true
wait "$BOT" 2>/dev/null || true
