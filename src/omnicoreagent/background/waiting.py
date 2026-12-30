"""Runs that wait for a person, queued again once the wait is over."""

from __future__ import annotations

import time
from typing import Any

from omnicoreagent.background.errors import (
    AgentNotFoundError,
    RunCancellationRequestedError,
    RunNotFoundError,
    TaskStoreError,
)
from omnicoreagent.background.models import WAITING_RUN_STATUSES, BackgroundRun
from omnicoreagent.core.logging import logger
from omnicoreagent.core.runs import decided_waiting, not_resumable

# How often a worker looks. A wait lasts minutes to days, and each look reads
# the agent's record of every run it checks.
CHECK_EVERY_SECONDS = 2.0
# How long a decision is left to the client that made it, which may be about to
# call ``resume_run`` itself, as every caller had to before 2026-12-29.
GRACE_SECONDS = 5.0
# Runs read in one look; with more waiting, the next look carries on from there.
CHECK_AT_ONCE = 100
# A run whose resume was refused (its policy changed, its record cannot be
# read) is tried again this much later, not on every look.
REFUSED_AGAIN_SECONDS = 300.0

# What a run's metadata says once a worker, not a client, queued it again.
RESUMED_AFTER_KEY = "resumed_after"
# On a run that was queued after its wait, until it starts: what it waited as.
WAITED_KEY = "omnicoreagent.waited_as"
# On one that is queued to go on with its record after a deadline or a lost
# worker, until it starts. A client can have gone on with that record.
GOES_ON_KEY = "omnicoreagent.goes_on"
# Beside it, on a run whose worker shut down before the run had changed anything:
# a server whose agent has no record of it may start it over.
NOTHING_YET_KEY = "omnicoreagent.changed_nothing_yet"
# On a run that has done something, or may have: some server's agent has its
# record. One that finds none doesn't start it over.
HAS_RECORD_KEY = "omnicoreagent.has_record"
NO_RECORD = (
    "It may have changed something, and this server's agent has no record of it, so it isn't started over. An agent "
    "keeps its records with its memory: use a database, the same one for every server"
)
# The questions of its record that a waiting run was parked with.
ASKED_KEY = "omnicoreagent.asked"


class WaitingRuns:
    """Finds the waiting runs whose question is answered or expired.

    Before this, only ``resume_run`` ended a wait. A persistent agent built on
    0.8.2 (2026-12-29) asked one question that nobody answered: the approval
    expired, the run kept its task's slot, and no later wake-up ever ran.
    """

    def __init__(self, manager: Any) -> None:
        self.manager = manager
        self._next_look = 0.0
        self._start_at = 0
        self._refused: dict[str, float] = {}

    async def look(self) -> bool:
        """One turn of the worker loop: a look when one is due. Where every
        wait is left to the app, it still sees what a client has finished."""
        now = time.monotonic()
        if now < self._next_look:
            return False
        self._next_look = now + CHECK_EVERY_SECONDS
        return await self.resume_decided() > 0

    async def resume_decided(self) -> int:
        """Queue every waiting run that is decided; returns how many this
        worker queued. One run that cannot be queued never stops the others."""
        waiting = await self.manager.task_store.list_waiting_runs()
        now = time.monotonic()
        still_waiting = {run.run_id for run in waiting}
        self._refused = {
            run_id: until
            for run_id, until in self._refused.items()
            if run_id in still_waiting and until > now
        }
        queued = 0
        for run in self._this_look(waiting):
            if run.run_id in self._refused:
                continue
            try:
                if await self._resume_if_decided(run):
                    queued += 1
            except RunCancellationRequestedError:
                # Whoever asked for it is gone, or was a worker that is.
                await self.manager._supervisor.cancel_run(run.run_id)
            except AgentNotFoundError:
                continue  # another worker's agent: that worker looks after it
            except (TaskStoreError, RunNotFoundError):
                continue  # a client, another worker or a cancel got there first
            except Exception as exc:
                self._refused[run.run_id] = now + REFUSED_AGAIN_SECONDS
                logger.warning(
                    f"Run {run.run_id} has its answer but could not be queued again "
                    f"({type(exc).__name__}: {exc}); it stays {run.status.value}"
                )
        return queued

    def _this_look(self, waiting: list[BackgroundRun]) -> list[BackgroundRun]:
        if len(waiting) <= CHECK_AT_ONCE:
            self._start_at = 0
            return waiting
        start = self._start_at % len(waiting)
        self._start_at = start + CHECK_AT_ONCE
        return (waiting[start:] + waiting[:start])[:CHECK_AT_ONCE]

    async def _resume_if_decided(self, run: BackgroundRun) -> bool:
        record = await self.manager._supervisor.checkpoint_of(run)
        if record is None:
            return False
        # An expired approval is a no, and the run is told so when it goes on.
        # A budget request never expires.
        decided = decided_waiting(record, grace_seconds=GRACE_SECONDS, include_expired=True)
        if not self.manager.resume_decided_runs:
            return await self.manager._supervisor.as_its_record_says(run, record)
        if decided is not None:
            await self.manager._requeue_waiting(run, resumed_after=decided["decision"])
            return True
        if record["status"] in {"running", "interrupted"} and not_resumable(record, run.run_id) is None:
            # A client went on with it (``agent.resume``), and its process died.
            await self.manager._requeue_waiting(run, resumed_after="interrupted")
            return True
        return await self.manager._supervisor.as_its_record_says(run, record)


def goes_on(run: BackgroundRun) -> dict[str, Any]:
    """The metadata of a run that is queued to go on with its record."""
    return {**run.metadata, GOES_ON_KEY: True}


def went_on_without_the_client(run: BackgroundRun) -> bool:
    """Whether a worker already queued this run after its wait."""
    return RESUMED_AFTER_KEY in run.metadata and run.status not in WAITING_RUN_STATUSES
