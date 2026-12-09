FROM python:3.11-slim-bookworm

ENV PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    PIP_NO_CACHE_DIR=1 \
    DEBIAN_FRONTEND=noninteractive \
    CHROME_BIN=/usr/local/bin/google-chrome \
    CHROMEDRIVER_PATH=/usr/local/bin/chromedriver \
    SE_OFFLINE=true \
    SE_AVOID_STATS=true \
    SE_CACHE_PATH=/tmp/selenium \
    DATA_DIR=/var/data

RUN apt-get update && apt-get install -y --no-install-recommends \
      ca-certificates curl unzip procps tzdata \
      libnss3 libnspr4 libatk1.0-0 libatk-bridge2.0-0 libcups2 libdrm2 \
      libxkbcommon0 libxcomposite1 libxdamage1 libxfixes3 libxrandr2 \
      libgbm1 libasound2 libpango-1.0-0 libcairo2 libx11-6 libxcb1 \
      libxext6 libxi6 libxtst6 libglib2.0-0 libvulkan1 \
      fonts-liberation fonts-dejavu-core \
    && rm -rf /var/lib/apt/lists/*

RUN set -eux; \
    VER="$(curl -fsSL https://googlechromelabs.github.io/chrome-for-testing/last-known-good-versions.json \
           | python -c "import sys,json;print(json.load(sys.stdin)['channels']['Stable']['version'])")"; \
    echo "chrome-for-testing ${VER}"; \
    curl -fsSL -o /tmp/chrome.zip "https://storage.googleapis.com/chrome-for-testing-public/${VER}/linux64/chrome-linux64.zip"; \
    curl -fsSL -o /tmp/cd.zip "https://storage.googleapis.com/chrome-for-testing-public/${VER}/linux64/chromedriver-linux64.zip"; \
    mkdir -p /opt/chrome /opt/chromedriver; \
    unzip -q /tmp/chrome.zip -d /opt/chrome; \
    unzip -q /tmp/cd.zip -d /opt/chromedriver; \
    ln -sf /opt/chrome/chrome-linux64/chrome /usr/local/bin/google-chrome; \
    install -m 0755 /opt/chromedriver/chromedriver-linux64/chromedriver /usr/local/bin/chromedriver; \
    rm -f /tmp/chrome.zip /tmp/cd.zip; \
    google-chrome --version; \
    chromedriver --version; \
    test -x /opt/chrome/chrome-linux64/chrome; \
    test -x /usr/local/bin/chromedriver

RUN useradd -m -u 10001 app \
    && mkdir -p /app /var/data \
    && chown -R app:app /app /var/data

WORKDIR /app
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

COPY --chown=app:app . .
USER app

CMD ["python", "-u", "main.py"]
