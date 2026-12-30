"""Expired lease recovery for background runs."""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from typing import Any

from omnicoreagent.background.errors import (
    RunCancellationRequestedError,
    RunLeaseError,
)
from omnicoreagent.background.models import (
    AttemptReason,
    AttemptStatus,
    BackgroundRun,
    RunStatus,
    utc_now,
)
from omnicoreagent.background.run_helpers import not_retried, release_lease_patch, retries_spent
from omnicoreagent.background.store.base import AbstractTaskStore
from omnicoreagent.background.transitions import BackgroundRunTransitions
from omnicoreagent.background.waiting import HAS_RECORD_KEY, NO_RECORD, goes_on
from omnicoreagent.core.logging import logger
from omnicoreagent.core.runs import lease_expired, not_resumable, side_effects

# How the agent's own record can say a run ended, other than at a deadline.
_ENDED_FOR_GOOD = frozenset({"completed", "failed", "blocked", "cancelled", "abandoned"})
_DONE_OR_ASKING = frozenset({"completed", "awaiting_approval", "awaiting_budget"})


class BackgroundRunRecovery:
    """Recovers runs whose worker lease expired before terminal completion.

    ``checkpoint`` returns the agent's own durable record of a run (its step,
    tool calls, heartbeat), or None when the agent keeps none. With one, a
    lost run is not a failed one: it goes back to the queue and the next
    attempt continues it from that record, spending no retry.
    """

    def __init__(
        self,
        *,
        task_store: AbstractTaskStore,
        transitions: BackgroundRunTransitions,
        worker_id: str | Callable[[], str],
        lease_seconds: int | Callable[[], int],
        emit_run: Callable[..., Awaitable[None]],
        checkpoint: Callable[[BackgroundRun], Awaitable[dict[str, Any] | None]] | None = None,
        settle: Callable[[BackgroundRun, dict[str, Any]], Awaitable[None]] | None = None,
        damaged: Callable[[BackgroundRun], Awaitable[bool]] | None = None,
    ) -> None:
        self.task_store = task_store
        self.transitions = transitions
        self._worker_id = worker_id if callable(worker_id) else lambda: worker_id
        self._lease_seconds = (
            lease_seconds if callable(lease_seconds) else lambda: lease_seconds
        )
        self.emit_run = emit_run
        self.checkpoint = checkpoint
        self.settle = settle
        self.damaged = damaged

    @property
    def worker_id(self) -> str:
        return self._worker_id()

    @property
    def lease_seconds(self) -> int:
        return self._lease_seconds()

    async def recover_expired_runs(self) -> None:
        expired = await self.task_store.list_expired_leases(utc_now())
        for run in expired:
            try:
                await self.recover_expired_run(run)
            except (RunLeaseError, RunCancellationRequestedError):
                continue
            except Exception as exc:  # noqa: BLE001 - the others don't wait for this one.
                logger.warning(f"Could not take back run {run.run_id}: {type(exc).__name__}: {exc}")

    async def recover_expired_run(self, run: BackgroundRun) -> None:
        stolen = await self.task_store.steal_expired_run(
            run.run_id, self.worker_id, self.lease_seconds
        )
        if await self.task_store.is_cancel_requested(stolen.run_id):
            await self.transitions.mark_terminal(
                stolen, RunStatus.CANCELLED, "cancelled"
            )
            return

        try:
            record = await self.checkpoint_of(stolen)
        except Exception as exc:  # noqa: BLE001 - it says which of the two it is.
            if self.damaged is None or not await self.damaged(stolen):
                raise  # the memory is away: the next look decides, once the lease is over
            # Only this record. It was taken back at each lease, without an end,
            # and its task ran nothing more (a review, 2026-12-30).
            await self.close_abandoned_attempts(stolen, resumable=False)
            await self.transitions.mark_terminal(
                stolen, RunStatus.FAILED,
                f"lease expired. Its record can't be read, so nobody knows how far it came: {type(exc).__name__}: {exc}",
            )
            return
        if record is not None and record.get("status") == "running" and not lease_expired(record):
            # The agent's heartbeat is still fresh: the run may be alive in a
            # process whose worker merely stopped refreshing the lease. Hold it
            # under the stolen lease and decide again when that expires.
            return
        resumable = record is not None and not_resumable(record, stolen.run_id) is None
        if record is not None and not resumable and self.settle and record.get("status") in _DONE_OR_ASKING:
            # The agent finished, or asked a person, and the worker died before
            # it could say so. The run was marked as failed, and with it went the
            # answer, or the question (two reviews, 2026-12-29).
            await self.close_abandoned_attempts(stolen, resumable=True, as_status=AttemptStatus.COMPLETED)
            await self.settle(stolen, record)
            return

        await self.close_abandoned_attempts(stolen, resumable=resumable)
        task = await self.task_store.get_task(stolen.task_id)
        if not task:
            await self.transitions.mark_terminal(stolen, RunStatus.FAILED, "task missing")
            return

        if stolen.status == RunStatus.CLAIMED:
            recovered = await self.transitions.transition_or_cancel_without_attempt(
                run=stolen,
                expected={RunStatus.CLAIMED},
                next_status=RunStatus.QUEUED,
                patch=release_lease_patch(),
            )
            if recovered is None:
                return
            await self.emit_run("background_run_recovered", recovered)
            return

        if resumable:
            await self.requeue_run(stolen, resumed=True)
            return

        if record is None and stolen.status == RunStatus.RUNNING and HAS_RECORD_KEY in stolen.metadata:
            await self.transitions.mark_terminal(stolen, RunStatus.FAILED, f"lease expired. {NO_RECORD}")
            return
        attempts = await self.task_store.list_attempts(stolen.run_id)
        if retries_spent(stolen, attempts) <= task.retry_policy.max_retries:
            # The agent ended the run and the worker died before it could say
            # so. A retry starts it from the first step, so, as for a failed
            # attempt, not after a side effect. (A timed-out run is resumed by
            # its retry, which repeats nothing.)
            ended = record is not None and record.get("status") in _ENDED_FOR_GOOD
            found = side_effects(record) if ended else []
            if found:
                await self.transitions.mark_terminal(
                    stolen,
                    RunStatus.FAILED,
                    not_retried("lease expired.", found),
                    {"side_effects": found},
                )
                return
            await self.requeue_run(stolen, resumed=False)
            return

        await self.transitions.mark_terminal(stolen, RunStatus.FAILED, "lease expired")

    async def checkpoint_of(self, run: BackgroundRun) -> dict[str, Any] | None:
        if self.checkpoint is None or run.status != RunStatus.RUNNING:
            return None
        return await self.checkpoint(run)

    async def close_abandoned_attempts(
        self, run: BackgroundRun, *, resumable: bool, as_status: AttemptStatus | None = None
    ) -> None:
        """Close the attempts the lost worker left running: interrupted when
        the run continues from its checkpoint, failed otherwise."""
        attempts = await self.task_store.list_attempts(run.run_id)
        running = [item for item in attempts if item.status == AttemptStatus.RUNNING]
        for attempt in running:
            await self.task_store.update_attempt(
                attempt.attempt_id,
                {
                    "status": as_status or (AttemptStatus.INTERRUPTED if resumable else AttemptStatus.FAILED),
                    "reason": AttemptReason.LEASE_EXPIRED,
                    "finished_at": utc_now(),
                    "error": None if resumable else "lease expired",
                },
                self.worker_id,
                run.lease_token,
            )

    async def fail_abandoned_attempts(self, run: BackgroundRun) -> None:
        await self.close_abandoned_attempts(run, resumable=False)

    async def requeue_run(self, run: BackgroundRun, *, resumed: bool, marks: dict[str, Any] | None = None) -> None:
        """Queue a lost RUNNING run again. A resumed run keeps a clean error
        and one more attempt to finish in; a retried one records why. ``marks``
        say what a worker has to know of it, instead of that it goes on."""
        retrying = run
        marked = goes_on(run) if marks is None else {**run.metadata, **marks}
        if run.status == RunStatus.RUNNING:
            patch = (
                {"max_attempts": run.max_attempts + 1}
                if resumed
                else {"error": "lease expired"}
            )
            retrying = await self.transitions.transition_or_cancel_without_attempt(
                run=run,
                expected={RunStatus.RUNNING},
                next_status=RunStatus.RETRYING,
                # With the first of the two writes, as in handle_attempt_failure.
                patch={**patch, **({"metadata": marked} if resumed else {})},
            )
            if retrying is None:
                return
        recovered = await self.transitions.transition_or_cancel_without_attempt(
            run=retrying,
            expected={RunStatus.RETRYING},
            next_status=RunStatus.QUEUED,
            patch={**release_lease_patch(), **({"metadata": marked} if resumed else {})},
        )
        if recovered is None:
            return
        await self.emit_run("background_run_recovered", recovered, resumed=resumed)

    async def requeue_retryable_run(self, run: BackgroundRun) -> None:
        await self.requeue_run(run, resumed=False)
