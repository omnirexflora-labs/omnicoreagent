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
- `/ready` says nothing of the database or the key once the server has started. On one
  machine nothing would act on it: Docker restarts a process that ends, not an
  unhealthy one, and a restart does not bring a database back.
- More containers with one setting: left out. Each needs a trace log of its own, and
  Compose gives all copies of a service the same volume.

## The review (2027-01-02)

A fresh reader and a second pass found these, each reproduced first and then fixed:

| Found | Now |
|---|---|
| The sweep recorded the runs it was going on with as `cancelled` when the server stopped | They are let go: `running`, no heartbeat, taken at once by the next server, no recovery counted |
| A run that ate the memory used up the recoveries of the runs beside it | From its second recovery on, a run is taken by itself (for five minutes at most) |
| A tool that blocks the loop left a server that answered nobody, for good | A watchdog ends the process after two minutes and writes where it stood |
| One open event stream held a stop up until Docker killed the server | Streams that follow a session end when the server stops |
| A quiet stream sent nothing for minutes | A comment every 15 seconds |
| PostgreSQL could read the login token | Two volumes, one secret each |
| The rate limit counted everybody behind Caddy as one | Caddy is a trusted proxy, by name |
| A project's own `DATABASE_URL`, or Compose file, was taken over | `OMNICOREAGENT_DATABASE_URL`; the command stops beside another Compose file |
| The image took the newest versions on the day it was built | It is built from `uv.lock` |
| A run that needed PostgreSQL while it was starting again ended `failed` (2 of 3,615 under load with kills) | The store tries to connect for 10 seconds; after that the run is left for the sweep |
| Two processes that opened one new SQLite file together could fail with `database is locked` | The switch to the write-ahead log is asked for again |
| With a full disk, the answer `500` repeated the message that could not be saved | Values are left out of database errors |
| A backup beside the code was built into the image | The guide puts it in the home folder, and `/backup` is ignored |

## What was measured

Four cores, a scripted model that answers in 0.05 s, a run of two model calls and one tool call.

| | Before | After |
|---|---|---|
| Start, until ready | 11.3 to 12.6 s | 5.5 to 6.0 s (bytecode is compiled into the image: 887 MB, was 699 MB) |
| One session's history among 300,000 messages | 36 ms; 40 a second with 200 at once | 2 ms; 372 a second (an index) |
| CPU for a run | 151 ms | 134 to 141 ms (the policy's fingerprint, a record's field names) |

`uvloop` and `httptools` changed nothing that could be told from noise, and were left out. Under that
load the agent held 330 MB and 22 database connections, of the 100 that PostgreSQL allows.

## Tests

- `tests/test_self_hosting.py`: the files, the settings, the health check. No Docker.
- `tests/test_self_hosting_containers.py`: the setup in real containers, with a
  CI job of its own. Killed in the middle of three calls, replaced, its database
  killed in the middle of a run, started before its database, hung by a tool, asked
  over HTTPS, and brought back from a backup into empty volumes.
- By hand on 2027-01-02: every command of the guide, both ways; an upgrade from
  0.8.2 with a run cut off in the middle; a wrong and a missing key; a taken port;
  Compose 2.24.7; the agent out of memory beside another run; a full disk under
  runs in progress, and for 30 seconds under load; streams of over five minutes
  through Caddy.
- Not run: a server on the internet, a certificate for a public name.
