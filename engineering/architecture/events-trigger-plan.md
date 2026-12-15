# Event-driven triggers (`omnicoreagent[events]`)

Status: approved (2026-12-15). Clean-sheet, first-principles event trigger
layer native to `omnicoreagent`. Replaces `omnirexflora-labs/OmniDaemon` (which
will be archived once this merges).

## Why

Unattended agents wake up in three ways:
1. Manual / HTTP (`agent.run`, `omniserve`, `BackgroundAgentManager.run_now`)
2. Schedules (`cron`, `interval`, `once`)
3. External event streams (`incident.created`, `pr.opened`, `dispute.created`)

`omnicoreagent` already solves (1) and (2) with durable task stores, leases,
crash recovery, policies, pre-call dollar budgets, human approvals, and full
traces. Adding a razor-thin, clean-sheet event layer completes (3) with zero
duplicate storage, HTTP server, or legacy baggage.

## Design (two decoupled layers)

### Layer A — Broker-agnostic event intake in core (`omnicoreagent.events` + `background`)

Zero extra dependencies. Works whether events come from Redis Streams, Kafka,
SQS, FastStream, Temporal, Inngest, or an HTTP webhook:

- `EventEnvelope`: strict Pydantic model (`id`, `topic`, `payload`,
  `correlation_id`, `causation_id`, `tenant_id`, `source`, `created_at`,
  `delivery_attempts`).
- `TriggerType.EVENT = "event"` on `BackgroundRun`.
- `BackgroundAgentManager.enqueue_event_run(task_id, event, *, query=None, wait=False, timeout_seconds=None, stream_entry_id=None)`:
  - Authorizes `background.run.start` and verifies the current policy snapshot.
  - Deduplicates idempotently on `(task_id, f"event:{event.id}")` across all
    four stores (`in_memory`, `sql`, `redis`, `mongodb`) via
    `AbstractTaskStore.create_event_run_idempotent(...)`, reusing the existing
    `(task_id, occurrence_id)` index.
  - Attaches structured event metadata to `run.metadata["event"]`.
- `BackgroundSupervisor.run_agent_with_run_context(...)` forwards
  `run.metadata["event"]` into `agent.run(..., provenance=..., tags=...)` so
  every trace and training record links directly back to `event_id`, `topic`,
  `correlation_id`, `causation_id`, `tenant_id`, and `source`.

### Layer B — Batteries-included Redis Streams trigger (`omnicoreagent[events]`)

Optional extra `events = ["redis>=8.1.0"]` (in `pyproject.toml` and `all`):

- `RedisStreamTrigger`: clean native Redis Streams publisher/consumer using
  `omnicoreagent:events:{topic}` and `omnicoreagent:events:dlq:{group}`
  (configurable prefixes), `XREADGROUP` consumer groups, bounded concurrency,
  `XPENDING`/`XCLAIM` reclaim of idle pending entries, retry counter with TTL,
  and per-group DLQ (`DeadLetterRecord`).
- `EventRunBridge`: connects a `RedisStreamTrigger` subscription directly to
  `BackgroundAgentManager.enqueue_event_run(...)` with an optional
  `query_builder(event) -> str`.
- **Clean `XACK` boundary:** `XACK` runs immediately after the durable run is
  enqueued (or deduplicated). Holding a Redis PEL entry un-acked while a run
  waits hours in `awaiting_approval` or `awaiting_budget` would cause spurious
  Redis reclaims; once enqueued, `BackgroundAgentManager` owns durability,
  approvals, budgets, and crash recovery.
- **Permanent vs. transient dispatch errors:** Malformed JSON, invalid
  `EventEnvelope` schema, unknown/disabled `task_id`, `query_builder`
  validation failures, and governance denials route immediately to the DLQ and
  `XACK`. Transient store/network failures stay pending in the PEL, reclaim
  after `reclaim_idle_ms`, and route to DLQ after `max_retries` (default 3).

## Units (failing test first, one commit per unit)

- **E1.** `events = ["redis>=8.1.0"]` extra + `omnicoreagent.events.models`
  (`EventEnvelope`, `DeadLetterRecord`, `TriggerConfig`, `PermanentEventError`).
- **E2.** `TriggerType.EVENT`, `create_event_run_idempotent` across all 4 task
  stores, `BackgroundAgentManager.enqueue_event_run(...)`, and trace
  provenance/tags propagation in `BackgroundSupervisor`.
- **E3.** `RedisStreamTrigger` (publish, consumer groups, bounded concurrency,
  `XPENDING`/`XCLAIM` reclaim, retries, poison & max-retry DLQ, graceful close).
- **E4.** `EventRunBridge` + top-level `omnicoreagent.events` exports + end-to-end
  governed approval/dedupe/DLQ tests.
- **E5.** `cookbook/background_agents/event_triggered_worker.py`, docs updates
  (`README.md`, `docs/getting-started/installation.mdx`,
  `docs/core-concepts/background-agents.mdx`), and full CI verification.
- **E6.** Post-merge: redirect banner on `OmniDaemon/README.md` pointing to
  `omnicoreagent[events]` and archive `omnirexflora-labs/OmniDaemon`.
