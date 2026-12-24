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
    && mkdir -p /app/files /app/output /app/workspace /installed-agent /logs/agent \
    && chown -R sandbox:sandbox /app/output /app/workspace /installed-agent /logs/agent \
    && chmod 0755 /app /app/output /app/workspace /installed-agent

COPY files/ /app/files/
RUN chown -R root:root /app/files \
    && chmod 0555 /app/files \
    && chmod 0444 /app/files/*

COPY workspace/ /app/workspace/
COPY seed_broken_venv.py /tmp/seed_broken_venv.py

RUN python3 -m venv --copies /app/workspace/venv \
    && /app/workspace/venv/bin/pip install --no-cache-dir pytest==8.3.5 \
    && python3 /tmp/seed_broken_venv.py /app/workspace/venv \
    && rm -f /tmp/seed_broken_venv.py \
    && chown -R sandbox:sandbox /app/workspace

WORKDIR /app
