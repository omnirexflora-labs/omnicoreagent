"""Removing old tool results from the workspace (``tool_offload.retention_days``).

A large tool result is saved in ``workspace/artifacts/`` and the agent is shown a
preview with its ID. An old one may be removed, but never one that work still in
progress may ask for, and never a file that isn't a tool result. Where that can't
be told, the file stays.
"""

from __future__ import annotations

import asyncio
from datetime import datetime, timedelta, timezone
import json
import time
from typing import Any

from omnicoreagent.core.logging import logger
from omnicoreagent.core.runs import RunStateUnsupported, supports_run_state, which_memory
from omnicoreagent.core.workspace.artifacts import SavedResult, artifact_ids_in, owner_digest

# A run in one of these can still go on, and ask for a result its session saved.
# "running" comes again at the end: a run that was approved while the others were
# read had been in none of them (a review, 2026-12-30).
_OPEN = ("running", "interrupted", "awaiting_approval", "awaiting_budget", "timeout", "interrupted", "running")
_AT_MOST = 1_000_000
# So many are removed at a time, and what is in use is looked at again once that
# was longer ago than this: a session may come back meanwhile. Or than a few
# looks take, where looking is slow.
_BATCH = 20
_LOOK_AGAIN_SECONDS = 1.0


async def remove_old_results(agent: Any, days: float, *, unmarked: bool = False) -> dict[str, Any]:
    """Remove this agent's tool results older than ``days``. Raises when it can't
    tell what is in use."""
    offloader, here = agent.agent.tool_offloader, await which_memory(agent.memory_router)
    before = datetime.now(timezone.utc) - timedelta(days=days)
    old: list[SavedResult] = await asyncio.to_thread(offloader.saved_before, before)
    counts = {"removed": 0, "in_use": 0, "unmarked": 0}
    ours = []
    for result in old:
        if result.agent not in (agent.name, None):
            continue
        # Of another process or server of this agent, with a memory of its own:
        # which of its runs are over can't be told from here.
        if unmarked or (result.agent is not None and result.memory in (here, None)):
            ours.append(result)
        else:
            counts["unmarked"] += 1
    looked, look_again = None, 0.0
    while ours:
        batch, ours = ours[:_BATCH], ours[_BATCH:]
        if looked is None or time.monotonic() - looked > look_again:
            begun = time.monotonic()
            sessions, ids = await _in_use(agent.memory_router)
            over = await _goals_over(agent, before)
            looked = time.monotonic()
            look_again = max(_LOOK_AGAIN_SECONDS, 3 * (looked - begun))
        free = [
            result for result in batch
            if result.owner not in sessions and result.artifact_id not in ids
            and (not result.for_goal or result.owner in over)
        ]
        counts["in_use"] += len(batch) - len(free)
        counts["removed"] += await asyncio.to_thread(_remove, offloader, free)
    return {"before": before.isoformat(), **counts}


def _remove(offloader: Any, results: list[SavedResult]) -> int:
    removed = 0
    for result in results:
        try:
            offloader.remove(result)
            removed += 1
        except Exception as exc:  # noqa: BLE001 - the others don't wait for this one.
            logger.warning(f"Could not remove tool result {result.artifact_id}: {type(exc).__name__}: {exc}")
    return removed


async def _in_use(memory: Any) -> tuple[set[str], set[str]]:
    """The sessions with a run that may still go on (as digests), and every tool
    result that such a run's record names."""
    if not supports_run_state(memory):
        raise RunStateUnsupported("this memory store keeps no run records, so nobody can tell which results are in use")
    sessions, ids = set(), set()
    for status in _OPEN:
        for record in await memory.list_run_states(status=status, limit=_AT_MOST):
            sessions.add(owner_digest(record.get("artifact_session") or record["session_id"]))
            ids |= artifact_ids_in(json.dumps(record, default=str, ensure_ascii=False))
    return sessions, ids


async def _goals_over(agent: Any, before: datetime) -> set[str]:
    """The sessions of goals that were over by then. A process without the
    background manager can't tell, and then none is."""
    ask = agent._goals_over_before
    return {owner_digest(session) for session in await ask(before)} if ask is not None else set()
