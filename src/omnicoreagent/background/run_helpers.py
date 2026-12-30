"""Run construction and lifecycle helpers for background execution."""

from __future__ import annotations

import asyncio
from collections.abc import Iterable
from datetime import datetime
from typing import Any
from uuid import uuid4

from omnicoreagent.background.models import (
    AttemptStatus,
    BackgroundAttempt,
    BackgroundRun,
    BackgroundTaskSpec,
    BackoffPolicy,
    TriggerType,
    build_session_id,
    build_workspace_path,
    utc_now,
)


def build_run(
    task: BackgroundTaskSpec,
    trigger: TriggerType,
    query: str,
    due_at: datetime | None = None,
    occurrence_id: str | None = None,
) -> BackgroundRun:
    run_id = f"run_{uuid4().hex}"
    return BackgroundRun(
        run_id=run_id,
        task_id=task.task_id,
        agent_id=task.agent_id,
        max_attempts=task.retry_policy.max_retries + 1,
        query_snapshot=query,
        trigger_type=trigger,
        due_at=due_at,
        occurrence_id=occurrence_id,
        session_id=build_session_id(task, run_id),
        workspace_path=build_workspace_path(task, run_id),
        metadata=dict(task.metadata),
    )


def build_run_context(run: BackgroundRun, note: str | None = None) -> str:
    """What the agent is asked: how to work in the background, the wake-up note
    of a task that remembers its runs, and the task's own query."""
    workspace_root = f"/workspace/{run.workspace_path}"
    return (
        "This is a background run.\n"
        f"run_id: {run.run_id}\n"
        f"task_id: {run.task_id}\n"
        f"workspace_path: {workspace_root}\n"
        "Write durable background output inside this workspace.\n"
        f"- final result: {workspace_root}/output.md\n"
        f"- progress, notes, todos, and resumable work: {workspace_root}/scratchpad/\n"
        f"- logs: {workspace_root}/logs/\n"
        f"- generated artifacts and data files: {workspace_root}/artifacts/\n"
        f"- delegated subagent outputs: {workspace_root}/subagents/\n"
        "Keep your final response concise; put durable detail in workspace files.\n\n"
        f"{note + chr(10) * 2 if note else ''}"
        f"{run.query_snapshot}"
    )


def is_run_due(run: BackgroundRun) -> bool:
    return run.queued_at is None or run.queued_at <= utc_now()


def run_until_terminal_sleep_seconds(
    run: BackgroundRun,
    deadline: float | None,
    poll_interval_seconds: float,
) -> float:
    interval = poll_interval_seconds
    if run.queued_at is not None:
        delay = (run.queued_at - utc_now()).total_seconds()
        if delay > 0:
            interval = min(interval, delay)
    if deadline is not None:
        remaining = deadline - asyncio.get_running_loop().time()
        interval = min(interval, max(remaining, 0))
    return max(interval, 0.001)


# On a run: how often a client's ``agent.resume`` of it failed. No worker made an
# attempt of those.
CLIENT_FAILED_KEY = "omnicoreagent.client_failed"


def retries_spent(run: BackgroundRun, attempts: Iterable[BackgroundAttempt]) -> int:
    """How many tries of a run count against its retry policy: the ones that
    failed or timed out, a client's too. An attempt interrupted by a lost worker
    and continued from the agent's checkpoint is neither."""
    return run.metadata.get(CLIENT_FAILED_KEY, 0) + sum(
        1
        for attempt in attempts
        if attempt.status in {AttemptStatus.FAILED, AttemptStatus.TIMEOUT}
    )


def retry_delay_seconds(task: BackgroundTaskSpec, attempt_number: int) -> int:
    policy = task.retry_policy
    if policy.max_retries <= 0:
        return 0
    if policy.backoff == BackoffPolicy.EXPONENTIAL:
        delay = policy.initial_delay_seconds * (2 ** max(attempt_number - 1, 0))
    else:
        delay = policy.initial_delay_seconds
    return min(delay, policy.max_delay_seconds)


def release_lease_patch() -> dict[str, Any]:
    return {
        "lease_owner": None,
        "lease_token": None,
        "lease_expires_at": None,
    }


def result_preview(result: Any) -> str:
    if isinstance(result, dict) and "response" in result:
        return str(result["response"])[:1000]
    return str(result)[:1000]


def last_answer(record: dict[str, Any]) -> str:
    """The answer that an agent's record of a finished run ends with."""
    messages = (record.get("context") or {}).get("messages") or []
    said = (m.get("content") for m in reversed(messages) if m.get("role") == "assistant")
    return str(next((text for text in said if text), ""))[:1000]


def not_retried(cause: str, found: list[dict[str, str]]) -> str:
    """The error of a run left for a person because of what it already did."""
    calls = ", ".join(
        f"{item['tool_name']} {item['tool_call_id']}: {item['outcome']}" for item in found
    )
    return (
        f"{cause} Not retried: the run has side effects "
        f"({calls}); a person decides whether to run it again."
    )
