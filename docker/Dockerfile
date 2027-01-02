# OmniServe, from this repository: the server, and the drivers for SQL stores.
#
# docker/docker-compose.yml builds it and runs it with everything it needs. Alone:
#   docker build -t omnicoreagent-serve -f docker/Dockerfile .
#   docker run -p 127.0.0.1:8000:8000 -e LLM_API_KEY omnicoreagent-serve

FROM python:3.12-slim AS builder
RUN pip install --no-cache-dir uv
WORKDIR /build
# The package version comes from git tags (uv-dynamic-versioning); there is
# no git history in an image, so the version is given here instead.
ARG PACKAGE_VERSION=0.0.0+docker
ENV UV_DYNAMIC_VERSIONING_BYPASS=$PACKAGE_VERSION \
    UV_PROJECT_ENVIRONMENT=/opt/venv UV_LINK_MODE=copy UV_COMPILE_BYTECODE=1
# postgres is for every SQL store, SQLite too. Add redis, mongodb or s3 for those.
ARG EXTRAS=serve,postgres
# The versions in uv.lock, so that the image built today is the one built next
# month. They are a layer of their own: a change to the source installs only that.
COPY pyproject.toml uv.lock README.md LICENSE ./
RUN extras="--extra $(echo "$EXTRAS" | sed 's/,/ --extra /g')" \
    && uv sync --no-cache --locked --no-dev --no-install-project $extras
COPY cookbook/ cookbook/
COPY src/ src/
RUN extras="--extra $(echo "$EXTRAS" | sed 's/,/ --extra /g')" \
    && uv sync --no-cache --locked --no-dev --no-editable $extras

FROM python:3.12-slim
LABEL description="OmniServe: an API server for an OmniCoreAgent agent"

WORKDIR /app
# /data is for everything that must outlive the container: mount a volume there.
RUN useradd --create-home --uid 10001 --shell /usr/sbin/nologin appuser \
    && mkdir /data && chown appuser:appuser /data /app
COPY --from=builder /opt/venv /opt/venv
ENV PATH=/opt/venv/bin:$PATH \
    PYTHONUNBUFFERED=1 \
    OMNICOREAGENT_WORKSPACE_DIR=/data/workspace

COPY --chown=appuser:appuser docker/agent/ /app/agent/
USER appuser
EXPOSE 8000

HEALTHCHECK --interval=30s --timeout=5s --start-period=90s --retries=3 \
    CMD ["python", "-P", "-m", "omnicoreagent._healthcheck", "/health"]

CMD ["omniserve", "run", "--agent", "/app/agent/agent.py"]
