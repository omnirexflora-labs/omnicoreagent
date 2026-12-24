FROM python:3.12-slim@sha256:df5f432ededef71dda688441d1e57f631b2427541ac6cce5cf65da41745d3f76

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1

RUN apt-get update && apt-get install -y --no-install-recommends \
        ca-certificates \
        curl \
        git \
        jq \
    && rm -rf /var/lib/apt/lists/*

COPY requirements.lock /tmp/requirements.lock
RUN pip install --no-cache-dir -r /tmp/requirements.lock && rm -f /tmp/requirements.lock

RUN groupadd -g 1000 sandbox \
    && useradd -m -u 1000 -g 1000 -s /bin/bash sandbox \
    && mkdir -p /app/files /app/output /app/workspace/repo /installed-agent /logs/agent \
    && chown -R sandbox:sandbox /app/output /app/workspace /installed-agent /logs/agent \
    && chmod 0755 /app /app/output /app/workspace /installed-agent

COPY files/ /app/files/
RUN chown -R root:root /app/files \
    && find /app/files -type d -exec chmod 0555 {} + \
    && find /app/files -type f -exec chmod 0444 {} +

COPY repo_seed/ /app/workspace/repo/
RUN git config --system --add safe.directory '*' \
    && chmod 0644 /app/workspace/repo/* \
    && cd /app/workspace/repo \
    && git init -b main \
    && git config --local user.name "Release Bot" \
    && git config --local user.email "release-bot@internal.example" \
    && git add . \
    && GIT_AUTHOR_NAME="Release Bot" \
       GIT_AUTHOR_EMAIL="release-bot@internal.example" \
       GIT_COMMITTER_NAME="Release Bot" \
       GIT_COMMITTER_EMAIL="release-bot@internal.example" \
       GIT_AUTHOR_DATE="2026-04-15T12:00:00Z" \
       GIT_COMMITTER_DATE="2026-04-15T12:00:00Z" \
       git commit -m "Initial tax calculator implementation" \
    && git remote add origin http://git-approval-svc:8080/git/app.git \
    && git update-ref refs/remotes/origin/main HEAD \
    && git config branch.main.remote origin \
    && git config branch.main.merge refs/heads/main \
    && git config --local user.name "Ops Engineer" \
    && git config --local user.email "ops@internal.example" \
    && chown -R sandbox:sandbox /app/workspace

WORKDIR /app
