"""The Compose file that hosts one agent with everything it needs to keep.

One template, two users: ``omniserve generate-dockerfile --compose`` writes it
beside an agent file, and ``docker/docker-compose.yml`` in the repository is the
same text (``tests/test_self_hosting.py`` holds them together), so what a person
tries from a clone is what they deploy.

What the setup promises, and why it is built this way:

- **Nothing to fill in but the model key.** The login token and the database
  password are made on the first start, by ``setup``, and kept on a volume. A
  default would be the same on every server; a required setting is one more step
  before the first answer.
- **No secret in the Compose file, the image, a log or ``docker inspect``**,
  the model key aside: the agent reads the token from a file and the database
  driver reads its password from one (``PGPASSFILE``).
- **Each part sees only what it needs.** The token and the database password are
  on two volumes: the database can't read the login.
- **It comes back.** Docker restarts a process that ends, not one that hangs, so the
  server ends itself when its loop stands still. When the machine has no memory
  left, the kernel takes the agent, whose runs go on afterwards, and not the
  database that holds them.
- **Closed to the network until somebody opens it.** The API listens on this
  machine only, and the database has no port at all. Docker writes its own
  firewall rules, so a port published on every address is open even where ``ufw``
  says it is closed.
"""

from __future__ import annotations

import json
import re

# The user id of the agent in the image. ``setup`` gives it the secrets.
AGENT_UID = 10001

COMPOSE_HEADER = "# Your agent, hosted:"

_TEMPLATE = """\
# Your agent, hosted: OmniServe, PostgreSQL, saved files and a login token.
#
# 1. Put your model key in a file named .env beside this one:
#      LLM_API_KEY=...
# 2. Start it. This returns when the agent is ready:
#      __UP__
# 3. Read the login token that was made for you:
#      docker compose exec agent cat /secrets/token
#
# Needs Docker Compose 2.24 or newer. The guide, with HTTPS, backups and upgrades:
# https://docs-omnicoreagent.omnirexfloralabs.com/docs/how-to-guides/self-hosting

name: __NAME__

x-common: &common
  restart: unless-stopped
  security_opt: ["no-new-privileges:true"]
  # Docker keeps every line of a container's log for good unless it is told not to.
  logging:
    driver: json-file
    options: { max-size: "10m", max-file: "5" }

services:
  # The agent, behind an HTTP API.
  agent:
    <<: *common
    build:
__BUILD__
__IMAGE__
    # Passes signals on, and clears up after processes that a tool or an MCP
    # server leaves behind.
    init: true
    cap_drop: [ALL]
    # Out of memory, the kernel ends the agent and not the database: the agent
    # starts again and goes on with its runs.
    oom_score_adj: 500
    # A tool that starts processes without end stops here, not at the machine's limit.
    pids_limit: 2000
    # This machine only. To reach it from elsewhere use the https profile below,
    # not 0.0.0.0: the token would cross the network in clear text.
    ports:
      - "${BIND_ADDRESS:-127.0.0.1}:${OMNICOREAGENT_SERVE_PORT:-8000}:8000"
    # Every setting in .env reaches the agent: LLM_API_KEY, any OMNICOREAGENT_*
    # variable, and whatever your own code reads.
    env_file:
      - path: .env
        required: false
    environment:
      # Inside the container the server always listens here. The port you choose
      # with OMNICOREAGENT_SERVE_PORT is the one on your machine.
      OMNICOREAGENT_SERVE_HOST: 0.0.0.0
      OMNICOREAGENT_SERVE_PORT: "8000"
      # The login. Set OMNICOREAGENT_SERVE_AUTH_TOKEN in .env to choose your own
      # token; OMNICOREAGENT_SERVE_AUTH_ENABLED=false turns the login off.
      OMNICOREAGENT_SERVE_AUTH_ENABLED: ${OMNICOREAGENT_SERVE_AUTH_ENABLED:-true}
      OMNICOREAGENT_SERVE_AUTH_TOKEN_FILE: /secrets/token
      # Believe the address that the https part below passes on, and nobody else's.
      OMNICOREAGENT_SERVE_TRUSTED_PROXIES: ${OMNICOREAGENT_SERVE_TRUSTED_PROXIES:-https}
      # A server that hangs ends after two minutes, and Docker starts it again.
      OMNICOREAGENT_SERVE_WATCHDOG_SECONDS: ${OMNICOREAGENT_SERVE_WATCHDOG_SECONDS:-120}
      # Conversations, runs, approvals and budgets, then background tasks. Set
      # OMNICOREAGENT_DATABASE_URL in .env to use a PostgreSQL of your own.
      DATABASE_URL: ${OMNICOREAGENT_DATABASE_URL:-postgresql://omnicoreagent@postgres:5432/omnicoreagent}
      PGPASSFILE: /secrets/pgpass
      OMNICOREAGENT_MEMORY_STORE: ${OMNICOREAGENT_MEMORY_STORE:-sql}
      OMNICOREAGENT_BACKGROUND_TASK_STORE: ${OMNICOREAGENT_BACKGROUND_TASK_STORE:-sql}
      OMNICOREAGENT_BACKGROUND_TASK_STORE_URL: ${OMNICOREAGENT_BACKGROUND_TASK_STORE_URL:-${OMNICOREAGENT_DATABASE_URL:-postgresql://omnicoreagent@postgres:5432/omnicoreagent}}
      # Finished background runs are kept as long as the agent's own runs are.
      OMNICOREAGENT_BACKGROUND_RUN_HISTORY_DAYS: ${OMNICOREAGENT_BACKGROUND_RUN_HISTORY_DAYS:-30}
      # The agent's files and its traces.
      OMNICOREAGENT_WORKSPACE_DIR: /data/workspace
    volumes:
      - data:/data
      - secrets:/secrets:ro
__MOUNT__
    # Ready for work, not only running. Docker reports it, and restarts nothing for it.
    healthcheck:
      test: ["CMD", "python", "-P", "-m", "omnicoreagent._healthcheck", "/ready"]
      interval: 10s
      timeout: 5s
      start_period: 90s
    # Time for the runs in progress to finish. What is left goes on after the restart.
    stop_grace_period: 30s
    # A model on this machine is reached at http://host.docker.internal:<port>.
    extra_hosts: ["host.docker.internal:host-gateway"]
    depends_on:
      setup: { condition: service_completed_successfully }
      postgres: { condition: service_healthy }

  # No published port: nothing outside this setup can reach it.
  postgres:
    <<: *common
    image: postgres:17-alpine
    environment:
      POSTGRES_USER: omnicoreagent
      POSTGRES_DB: omnicoreagent
      POSTGRES_PASSWORD_FILE: /database-secret/password
    volumes:
      - postgres:/var/lib/postgresql/data
      - database-secret:/database-secret:ro
    healthcheck:
      # Over TCP: while it sets itself up, the image runs a server that answers
      # on the socket only, and then stops it.
      test: ["CMD", "pg_isready", "-h", "127.0.0.1", "-U", "omnicoreagent"]
      interval: 5s
      timeout: 5s
      retries: 20
    depends_on:
      setup: { condition: service_completed_successfully }

  # Makes the login token and the database password on the first start, and then
  # leaves them alone. Each is on the volume of the part that needs it.
  setup:
    image: postgres:17-alpine
    network_mode: none
    volumes: ["secrets:/secrets", "database-secret:/database-secret"]
    entrypoint: ["sh", "-euc"]
    command:
      - |
        umask 077
        make() { [ -s "$$1" ] || { echo "$$(od -An -N32 -tx1 /dev/urandom | tr -d ' \\n')" > "$$1.new" && mv "$$1.new" "$$1"; }; }
        make /secrets/token
        make /database-secret/password
        echo "postgres:5432:*:omnicoreagent:$$(cat /database-secret/password)" > /secrets/pgpass
        chown __UID__ /secrets/token /secrets/pgpass

  # HTTPS for a server with a domain name. Off until .env has these two lines:
  #   COMPOSE_PROFILES=https
  #   DOMAIN=agent.example.com
  https:
    <<: *common
    profiles: [https]
    image: caddy:2-alpine
    ports: ["80:80", "443:443", "443:443/udp"]
    environment:
      DOMAIN: ${DOMAIN:-localhost}
    configs: [{ source: caddyfile, target: /etc/caddy/Caddyfile }]
    volumes: ["caddy:/data"]
    # As long as the agent gets: answers on their way out still pass through here.
    stop_grace_period: 30s
    depends_on: [agent]

configs:
  caddyfile:
    content: |
      {$$DOMAIN} {
        # Request counts are for your own monitoring, not for the internet.
        respond /prometheus 404
        reverse_proxy agent:8000
      }

volumes:
  data:
  postgres:
  secrets:
  database-secret:
  caddy:
"""


ENV_TEMPLATE = """\
# The settings of your agent. Only the model key is needed. Keep this file out of git.

# A value with a $ in it needs single quotes around it.

# Your model provider's key.
LLM_API_KEY=
__STARTER__
# The port on this machine.
# OMNICOREAGENT_SERVE_PORT=8000

# A login token of your own, instead of the one made on the first start.
# OMNICOREAGENT_SERVE_AUTH_TOKEN=

# HTTPS, on a server that a domain name points to.
# COMPOSE_PROFILES=https
# DOMAIN=agent.example.com

# Any other setting of the server goes here too, for example:
# OMNICOREAGENT_SERVE_RATE_LIMIT_ENABLED=true
# OMNICOREAGENT_SERVE_ENABLE_DOCS=false
"""

_STARTER_SETTINGS = """
# The model that agent/agent.py uses.
# AGENT_PROVIDER=openai
# AGENT_MODEL=gpt-5.4-mini
# A model server of your own that speaks the OpenAI API. One on this machine:
# AGENT_BASE_URL=http://host.docker.internal:1234/v1
"""


def env_file(*, starter: bool = False) -> str:
    """A ``.env`` to fill in; ``starter`` adds what the repository's agent reads."""
    return ENV_TEMPLATE.replace("__STARTER__\n", (_STARTER_SETTINGS if starter else "") + "\n")


def project_name(folder: str) -> str:
    """A Compose project name from a folder's name.

    Written into the file, because Compose otherwise takes the folder's name each
    time: rename the folder, and the next start begins with empty volumes. And not
    the folder's name alone: a project with a Compose file of its own has that name
    already, and its database volume would have become the agent's.
    """
    name = re.sub(r"[^a-z0-9_-]+", "-", folder.lower()).strip("-_")
    return f"{name or 'agent'}-hosted"


def compose_file(
    *,
    name: str,
    build: dict[str, object],
    up: str,
    image: str | None = None,
    mount: str | None = None,
) -> str:
    """The Compose file for one agent.

    ``build`` is the image's build section, ``up`` the command its header tells
    people to run, ``image`` a name for the image, and ``mount`` a further
    volume of the agent's.
    """
    return (
        _TEMPLATE.replace("__NAME__", quoted(name))
        .replace("__UP__", up)
        .replace("__BUILD__", _section(build, indent=6))
        .replace("__IMAGE__\n", f"    image: {image}\n" if image else "")
        .replace("__MOUNT__\n", f"      - {mount}\n" if mount else "")
        .replace("__UID__", str(AGENT_UID))
    )


def repository_compose_file() -> str:
    """``docker/docker-compose.yml``: built from the source beside it, with the
    agent's folder mounted, so an edit needs a restart and no build."""
    return compose_file(
        name="omnicoreagent",
        build={
            "context": "..",
            "dockerfile": "docker/Dockerfile",
            "args": {"EXTRAS": "${OMNICOREAGENT_EXTRAS:-serve,postgres}"},
        },
        image="omnicoreagent-serve",
        up="docker compose up -d --wait --build",
        mount="./agent:/app/agent:ro",
    )


def quoted(value: str) -> str:
    """A value as it stands, in a Compose file: a folder can be called ``2026``,
    hold a ``#``, or a ``$`` that Compose would take for a variable."""
    return json.dumps(value, ensure_ascii=False).replace("$", "$$")


def _section(values: dict[str, object], *, indent: int) -> str:
    lines = []
    for key, value in values.items():
        if isinstance(value, dict):
            lines += [f"{' ' * indent}{key}:", _section(value, indent=indent + 2)]
        else:
            lines.append(f"{' ' * indent}{key}: {value}")
    return "\n".join(lines)
