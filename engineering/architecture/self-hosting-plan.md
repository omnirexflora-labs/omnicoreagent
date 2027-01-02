# Plan: one command hosts an agent

The maintainer's decision (2027-01-02): everything a developer needs to host an
agent themselves is open source and comes first. This is the setup for it. Tool
sign-ins for MCP servers are separate work, after the next release.

**Goal:** a developer with Docker and a model key runs one command and has their
own agent behind OmniServe, with a durable database, saved files and a login
token. It survives a restart. A guide takes them from there to a server.

## What broke before (main at 350ce90, run in containers)

| Tried | Seen |
|---|---|
| Replace the container | Conversations, runs, tasks and files were gone: no database, no volume |
| A request without a token | Answered, on every address of the machine |
| `OMNICOREAGENT_SERVE_PORT=8100` in `.env` | Connection reset: the host's 8100 went to 8000 inside, and the server had moved to 8100 |
| A PostgreSQL task store | The server did not start: SQLAlchemy was not in the image |
| Auth turned on by the environment | It worked, and the start message said that it was off |
| Grafana | `admin`/`admin`, on every address, with no dashboard |
| An agent file of one's own, or another model | An edit of the Compose file |
| `docker stop` on a container from `generate-dockerfile` | 10.2 s and exit 137. The shell was PID 1 and ignored the signal. With `exec`: 1.1 s and exit 0 |

## Decisions

- **One template, two ways in** (`serve/compose.py`). The repository's
  `docker/docker-compose.yml` and what `generate-dockerfile --compose` writes are
  the same text, held together by a test.
- **The token and the database password are made on the first start**, by a
  container that runs once, and live on a volume. Not defaults (the same on every
  server), and not required settings (a step before the first answer). Not in
  `.env` either: a lost `.env` would have locked people out of their own database.
- **Secrets are read from files** (`OMNICOREAGENT_SERVE_AUTH_TOKEN_FILE`,
  `PGPASSFILE`), so `docker inspect` and the logs hold none but the model key.
- **`OMNICOREAGENT_MEMORY_STORE`.** Most examples build an agent without a
  `memory_router`. Hosted beside a database, such an agent would have kept its runs
  in memory without a word. Code that names a store still wins.
- **PostgreSQL, not SQLite**, as the maintainer asked; one container with SQLite
  stays documented in "Running the agent in a container".
- **The API answers on loopback only**, and HTTPS is a profile (Caddy). Ports that
  Docker publishes go round `ufw`, so "publish it and close it later" is not safe.
- **The workspace's file system is writable** (no `read_only`): an agent file that
  writes somewhere unexpected should work, and only lose that file.
- **No Debian packages in the images.** curl was there for the health check, which
  is now `omnicoreagent._healthcheck`, and takes 0.07 s where importing the server
  took over one.
- **Monitoring is a file of its own**, so the setup stays small.

## Known limits

- One agent container. Two on one database were run: 12 runs, one container killed,
  every run ended and no call was repeated. But two that share one volume share one
  trace log, and the one that came back could read only 6 of the 12 traces. "Stores
  and scale" says how to give each its own.
- `/ready` says nothing of the database once the server has started.
- Behind Caddy the rate limit sees one address, Caddy's, and counts all callers as one.

## Tests

- `tests/test_self_hosting.py`: the files, the settings, the health check. No Docker.
- `tests/test_self_hosting_containers.py`: the setup in real containers, with a
  CI job of its own. Killed in the middle of three calls, replaced, its database
  killed in the middle of a run, and started before its database.
- By hand on 2027-01-02: HTTPS on `localhost`, backup and restore into empty
  volumes, an upgrade from 0.8.2 with a run cut off in the middle, a wrong and a
  missing key, a taken port, Compose 2.24.7.
- Not run: a server on the internet, a certificate for a public name.
