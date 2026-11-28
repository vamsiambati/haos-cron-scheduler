FROM python:3.12-slim-bookworm

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PIP_NO_CACHE_DIR=1 \
    DEBIAN_FRONTEND=noninteractive \
    PLAYWRIGHT_SKIP_BROWSER_DOWNLOAD=1 \
    PLAYWRIGHT_CHROMIUM_EXECUTABLE_PATH=/usr/bin/chromium

# Install tini, shell utilities, timezone data, and Debian's native Chromium
# (Debian glibc supports Playwright's bundled Node.js driver without musl issues)
RUN apt-get update \
    && apt-get install -y --no-install-recommends \
        tini \
        bash \
        curl \
        jq \
        tzdata \
        ca-certificates \
        chromium \
        fonts-liberation \
    && rm -rf /var/lib/apt/lists/*

WORKDIR /opt/scheduler

COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

COPY app ./app
COPY run.sh /run.sh
RUN chmod +x /run.sh

EXPOSE 8099

ENTRYPOINT ["tini", "-s", "--"]
CMD ["/run.sh"]
