FROM python:3.12-slim@sha256:df5f432ededef71dda688441d1e57f631b2427541ac6cce5cf65da41745d3f76

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1

RUN apt-get update && apt-get install -y --no-install-recommends \
        ca-certificates \
        curl \
        jq \
    && rm -rf /var/lib/apt/lists/*

COPY requirements.lock /tmp/requirements.lock
RUN pip install --no-cache-dir -r /tmp/requirements.lock && rm -f /tmp/requirements.lock

RUN groupadd -g 1000 sandbox \
    && useradd -m -u 1000 -g 1000 -s /bin/bash sandbox \
    && mkdir -p /app/files /app/output /installed-agent /logs/agent /srv/cache /srv/data \
    && chown -R sandbox:sandbox /app/output /installed-agent /logs/agent \
    && chmod 0755 /app /app/output /installed-agent /srv

COPY files/ /app/files/
RUN chown -R root:root /app/files \
    && find /app/files -type d -exec chmod 0555 {} + \
    && find /app/files -type f -exec chmod 0444 {} +

COPY data/ /srv/data/
COPY init_cache.py /tmp/init_cache.py
RUN python3 /tmp/init_cache.py && rm -f /tmp/init_cache.py \
    && chown -R sandbox:sandbox /srv/data /srv/cache \
    && find /srv/data -type d -exec chmod 0755 {} + \
    && find /srv/data -type f -exec chmod 0644 {} + \
    && chmod 0755 /srv/cache

WORKDIR /app
