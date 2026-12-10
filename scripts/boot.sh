#!/usr/bin/env bash
set -uo pipefail

mkdir -p data

URL="https://x-access-token:${GH_TOKEN}@github.com/${GITHUB_REPOSITORY}.git"

rm -rf /tmp/state
if git ls-remote --exit-code --heads "$URL" state >/dev/null 2>&1; then
  git clone -q --depth 1 --branch state "$URL" /tmp/state
  find /tmp/state -maxdepth 1 -type f -exec cp -f {} data/ \;
  echo "state restored: $(ls -1 data | wc -l) file(s)"
else
  mkdir -p /tmp/state
  git -C /tmp/state init -q
  git -C /tmp/state remote add origin "$URL"
  git -C /tmp/state checkout -q -b state
  echo "no state branch yet, starting empty"
fi

git -C /tmp/state config user.name "newsab-bot"
git -C /tmp/state config user.email "newsab-bot@users.noreply.github.com"

if [ ! -f data/config.json ]; then
  cat > data/config.json <<'JSON'
{
  "telegram_token": null,
  "admin_ids": [],
  "webhook_url": null,
  "captcha_channel_id": null,
  "bot_enabled": true,
  "credits_enabled": false,
  "credit_cost": 1,
  "expiry_warning_hours": 24,
  "max_captcha_attempts": 3,
  "step_timeout": 300,
  "job_timeout": 1800
}
JSON
fi
