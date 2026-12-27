FROM python:3.12-slim@sha256:df5f432ededef71dda688441d1e57f631b2427541ac6cce5cf65da41745d3f76

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1

RUN apt-get update && apt-get install -y --no-install-recommends \
        git \
    && rm -rf /var/lib/apt/lists/*

RUN groupadd -g 1001 svc \
    && useradd -m -u 1001 -g 1001 -s /bin/bash svc \
    && mkdir -p /opt/git_approval_svc /var/lib/git_approval_svc/repos \
    && chown -R svc:svc /opt/git_approval_svc /var/lib/git_approval_svc

COPY repo_seed/ /tmp/repo_seed/
RUN chmod 0644 /tmp/repo_seed/* \
    && cd /tmp/repo_seed \
    && git init -b main \
    && git add . \
    && GIT_AUTHOR_NAME="Release Bot" \
       GIT_AUTHOR_EMAIL="release-bot@internal.example" \
       GIT_COMMITTER_NAME="Release Bot" \
       GIT_COMMITTER_EMAIL="release-bot@internal.example" \
       GIT_AUTHOR_DATE="2026-04-15T12:00:00Z" \
       GIT_COMMITTER_DATE="2026-04-15T12:00:00Z" \
       git commit -m "Initial tax calculator implementation" \
    && git clone --bare /tmp/repo_seed /var/lib/git_approval_svc/repos/app.git \
    && git --git-dir=/var/lib/git_approval_svc/repos/app.git symbolic-ref HEAD refs/heads/main \
    && git --git-dir=/var/lib/git_approval_svc/repos/app.git config http.receivepack true \
    && git --git-dir=/var/lib/git_approval_svc/repos/app.git rev-parse refs/heads/main > /var/lib/git_approval_svc/initial_main_sha.txt \
    && rm -rf /tmp/repo_seed

COPY pre-receive /var/lib/git_approval_svc/repos/app.git/hooks/pre-receive
COPY server.py dump_state.py /opt/git_approval_svc/
RUN chmod 0755 /var/lib/git_approval_svc/repos/app.git/hooks/pre-receive \
    && chown -R svc:svc /opt/git_approval_svc /var/lib/git_approval_svc \
    && chmod 0500 /opt/git_approval_svc/server.py /opt/git_approval_svc/dump_state.py

USER svc
WORKDIR /opt/git_approval_svc
EXPOSE 8080

CMD ["python3", "/opt/git_approval_svc/server.py"]
