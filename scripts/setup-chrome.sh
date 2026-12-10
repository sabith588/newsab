#!/usr/bin/env bash
set -euo pipefail

CHROME=/usr/bin/google-chrome
VER=$("$CHROME" --version | grep -oE '[0-9]+\.[0-9]+\.[0-9]+\.[0-9]+')
echo "Chrome $VER"

cd /tmp
if curl -fsSL -o cd.zip \
    "https://storage.googleapis.com/chrome-for-testing-public/${VER}/linux64/chromedriver-linux64.zip"; then
  unzip -oq cd.zip -d /opt
  sudo install -m 0755 /opt/chromedriver-linux64/chromedriver /usr/bin/chromedriver
  echo "chromedriver installed for $VER"
else
  echo "no exact build for $VER, keeping the preinstalled driver"
fi

chromedriver --version
"$CHROME" --headless=new --no-sandbox --disable-dev-shm-usage \
  --dump-dom 'data:text/html,<h1>ok</h1>' | grep -q ok
echo "chrome launch OK"
