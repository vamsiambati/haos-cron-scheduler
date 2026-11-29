FROM mcr.microsoft.com/playwright/python:v1.57.0-noble

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PIP_NO_CACHE_DIR=1 \
    DEBIAN_FRONTEND=noninteractive

# Install tini and lightweight CLI utilities for run.sh and shell/bash jobs
RUN apt-get update \
    && apt-get install -y --no-install-recommends \
        tini \
        bash \
        curl \
        jq \
        tzdata \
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
