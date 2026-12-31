"""Task-store interface for durable background execution."""

from __future__ import annotations

from abc import ABC, abstractmethod
from datetime import datetime, timedelta

from omnicoreagent.background.errors import GoalConflictError, LessonConflictError
from omnicoreagent.background.goal_models import Goal, GoalStatus
from omnicoreagent.background.lesson_models import LessonBook
from omnicoreagent.background.models import (
    AgentStop,
    BackgroundAgentSpec,
    BackgroundAttempt,
    BackgroundRun,
    BackgroundScheduleState,
    BackgroundTaskSpec,
    Message,
    Notice,
    OverlapPolicy,
    RunStatus,
    TERMINAL_RUN_STATUSES,
    ensure_utc,
    utc_now,
)


class AbstractTaskStore(ABC):
    """Operational source of truth for background agents, tasks, and runs."""

    @abstractmethod
    async def initialize(self) -> None: ...

    @abstractmethod
    async def close(self) -> None: ...

    @abstractmethod
    async def save_agent(self, spec: BackgroundAgentSpec) -> None: ...

    @abstractmethod
    async def get_agent(self, agent_id: str) -> BackgroundAgentSpec | None: ...

    @abstractmethod
    async def delete_agent(self, agent_id: str) -> None: ...

    @abstractmethod
    async def list_agents(self) -> list[BackgroundAgentSpec]: ...

    @abstractmethod
    async def save_task(self, spec: BackgroundTaskSpec) -> None: ...

    @abstractmethod
    async def get_task(self, task_id: str) -> BackgroundTaskSpec | None: ...

    @abstractmethod
    async def delete_task(self, task_id: str) -> None: ...

    @abstractmethod
    async def delete_runs_for_task(self, task_id: str) -> None: ...

    async def delete_finished_runs(self, before: datetime) -> int:
        """Remove the runs that ended before ``before``, with their attempts,
        and return how many. A run that is queued, running or waiting is never
        removed. Not abstract: a store written before this existed still
        works, and is only never cleaned."""
        raise NotImplementedError(
            f"{type(self).__name__} cannot remove old runs: it has no delete_finished_runs"
        )

    # Messages to whoever works on a task. Not abstract, as goals are not.

    async def save_message(self, message: Message) -> bool:
        """Keep a message. False when its id is known: it was sent before."""
        raise NotImplementedError(f"{type(self).__name__} cannot keep messages")

    async def list_messages(self, task_id: str | None = None) -> list[Message]:
        """The messages that nobody has read, the oldest first."""
        raise NotImplementedError(f"{type(self).__name__} cannot keep messages")

    async def take_message(self, message_id: str, run_id: str, taken_by: str | None) -> bool:
        """Put a message in a run's hands, if it is still in those of ``taken_by``."""
        raise NotImplementedError(f"{type(self).__name__} cannot keep messages")

    async def mark_message_read(self, message_id: str) -> None:
        raise NotImplementedError(f"{type(self).__name__} cannot keep messages")

    async def delete_read_messages(self, before: datetime) -> None:
        raise NotImplementedError(f"{type(self).__name__} cannot keep messages")

    async def delete_messages(self, task_id: str) -> None:
        """Remove every message of a task, read or not."""
        raise NotImplementedError(f"{type(self).__name__} cannot keep messages")

    # What the app is to be told. Not abstract, as goals are not.

    async def save_notice(self, notice: Notice) -> None:
        """Keep a notice; one with the same key stays as it is."""
        raise NotImplementedError(f"{type(self).__name__} cannot keep notices")

    async def claim_notice(self) -> Notice | None:
        """The next notice that is due, for this caller only: it is not due
        again until its claim ends (``claimed``)."""
        return None

    async def delete_notice(self, key: str) -> None:
        raise NotImplementedError(f"{type(self).__name__} cannot keep notices")

    # Agents whose background work was stopped. Not abstract, as goals are not.

    async def save_agent_stop(self, stop: AgentStop) -> None:
        raise NotImplementedError(f"{type(self).__name__} cannot keep a stop")

    async def get_agent_stop(self, agent_id: str) -> AgentStop | None:
        """The stop an agent is under, or None. A store from before stops has
        none to give."""
        return None

    async def delete_agent_stop(self, agent_id: str) -> None:
        raise NotImplementedError(f"{type(self).__name__} cannot keep a stop")

    # What an agent learned. Not abstract, as goals are not.

    async def save_lessons(self, book: LessonBook) -> LessonBook:
        """Save an agent's lessons if they are still at ``book.version`` (0: only
        if it has none yet), and return them as saved, one version on.
        ``LessonConflictError`` otherwise."""
        raise NotImplementedError(f"{type(self).__name__} cannot keep lessons")

    async def get_lessons(self, agent_id: str) -> LessonBook | None:
        raise NotImplementedError(f"{type(self).__name__} cannot keep lessons")

    async def delete_lessons(self, agent_id: str) -> None:
        raise NotImplementedError(f"{type(self).__name__} cannot keep lessons")

    # Goals. Not abstract: a store written before they existed still runs
    # tasks, and only refuses a goal.

    async def save_goal(self, goal: Goal, expected_version: int | None) -> Goal:
        """Save a goal if it is still at ``expected_version`` (None: only if it
        is new), and return it as saved. ``GoalConflictError`` otherwise: two
        workers never overwrite each other's progress."""
        raise NotImplementedError(f"{type(self).__name__} cannot keep goals")

    async def get_goal(self, goal_id: str) -> Goal | None:
        raise NotImplementedError(f"{type(self).__name__} cannot keep goals")

    async def list_goals(
        self,
        agent_id: str | None = None,
        statuses: set[GoalStatus] | None = None,
        parent_goal_id: str | None = None,
    ) -> list[Goal]:
        """Goals, the oldest first."""
        raise NotImplementedError(f"{type(self).__name__} cannot keep goals")

    async def delete_goal(self, goal_id: str) -> None:
        raise NotImplementedError(f"{type(self).__name__} cannot keep goals")

    @abstractmethod
    async def list_tasks(
        self, agent_id: str | None = None, enabled: bool | None = None
    ) -> list[BackgroundTaskSpec]: ...

    @abstractmethod
    async def save_schedule_state(self, state: BackgroundScheduleState) -> None: ...

    @abstractmethod
    async def set_schedule_paused(
        self, task_id: str, paused: bool, *, reason: str | None = None
    ) -> BackgroundScheduleState: ...

    @abstractmethod
    async def get_schedule_state(
        self, task_id: str
    ) -> BackgroundScheduleState | None: ...

    @abstractmethod
    async def get_due_schedules(
        self, now: datetime, limit: int
    ) -> list[tuple[BackgroundTaskSpec, BackgroundScheduleState, str]]: ...

    @abstractmethod
    async def advance_schedule(
        self,
        task_id: str,
        expected_revision: int,
        occurrence_id: str,
        next_due_at: datetime | None,
    ) -> BackgroundScheduleState: ...

    @abstractmethod
    async def dispatch_scheduled_run(
        self,
        run: BackgroundRun,
        overlap_policy: OverlapPolicy,
        expected_schedule_revision: int,
        next_due_at: datetime | None,
    ) -> BackgroundRun: ...

    @abstractmethod
    async def create_run_with_overlap_guard(
        self, run: BackgroundRun, overlap_policy: OverlapPolicy
    ) -> BackgroundRun: ...

    @abstractmethod
    async def create_event_run_idempotent(
        self, run: BackgroundRun, overlap_policy: OverlapPolicy
    ) -> tuple[BackgroundRun, bool]:
        """Create an event-triggered run once per ``(task_id, occurrence_id)``.

        Returns ``(run, created)`` where ``created`` is ``False`` when an
        earlier delivery of the same event already created a run.
        """
        ...

    @abstractmethod
    async def get_run(self, run_id: str) -> BackgroundRun | None: ...

    @abstractmethod
    async def update_run_metadata(
        self,
        run_id: str,
        patch: dict,
        worker_id: str | None = None,
        lease_token: str | None = None,
    ) -> BackgroundRun: ...

    @abstractmethod
    async def transition_run(
        self,
        run_id: str,
        expected: set[RunStatus],
        next_status: RunStatus,
        patch: dict | None = None,
        worker_id: str | None = None,
        lease_token: str | None = None,
    ) -> BackgroundRun: ...

    @abstractmethod
    async def list_runs(
        self, task_id: str | None = None, status: RunStatus | None = None
    ) -> list[BackgroundRun]: ...

    @abstractmethod
    async def list_active_runs(self, task_id: str | None = None) -> list[BackgroundRun]: ...

    async def list_waiting_runs(self) -> list[BackgroundRun]:
        """Runs parked until a person answers. A worker asks every few seconds,
        so a store whose ``list_runs`` reads its whole history overrides this."""
        waiting: list[BackgroundRun] = []
        for status in (RunStatus.AWAITING_APPROVAL, RunStatus.AWAITING_BUDGET):
            waiting += await self.list_runs(status=status)
        return waiting

    @abstractmethod
    async def list_claimable_runs(self, limit: int) -> list[BackgroundRun]: ...

    @abstractmethod
    async def claim_next_run(
        self, worker_id: str, lease_seconds: int
    ) -> BackgroundRun | None: ...

    @abstractmethod
    async def create_attempt(self, attempt: BackgroundAttempt) -> None: ...

    @abstractmethod
    async def update_attempt(
        self, attempt_id: str, patch: dict, worker_id: str, lease_token: str
    ) -> BackgroundAttempt: ...

    @abstractmethod
    async def list_attempts(self, run_id: str) -> list[BackgroundAttempt]: ...

    @abstractmethod
    async def claim_run(
        self, run_id: str, worker_id: str, lease_seconds: int
    ) -> BackgroundRun: ...

    @abstractmethod
    async def steal_expired_run(
        self, run_id: str, worker_id: str, lease_seconds: int
    ) -> BackgroundRun: ...

    @abstractmethod
    async def refresh_lease(
        self, run_id: str, worker_id: str, lease_token: str, lease_seconds: int
    ) -> None: ...

    @abstractmethod
    async def release_lease(
        self, run_id: str, worker_id: str, lease_token: str
    ) -> None: ...

    @abstractmethod
    async def list_expired_leases(self, now: datetime) -> list[BackgroundRun]: ...

    @abstractmethod
    async def request_cancel(self, run_id: str) -> None: ...

    @abstractmethod
    async def is_cancel_requested(self, run_id: str) -> bool: ...


def goal_conflict(goal: Goal, expected_version: int | None) -> GoalConflictError:
    if expected_version is None:
        return GoalConflictError(f"Goal {goal.goal_id} already exists")
    return GoalConflictError(f"Goal {goal.goal_id} changed since version {expected_version}")


def lessons_to_save(book: LessonBook) -> LessonBook:
    saved = book.model_copy(update={"version": book.version + 1}, deep=True)
    saved.trim()
    return saved


def lessons_conflict(book: LessonBook) -> LessonConflictError:
    return LessonConflictError(f"The lessons of {book.agent_id} changed since version {book.version}")


# How long one delivery of a notice has before it is due again, doubled with each
# try and an hour at most.
_NOTICE_CLAIM_SECONDS = 60


def claimed(notice: Notice, now: datetime) -> Notice:
    wait = min(_NOTICE_CLAIM_SECONDS * 2**notice.tries, 3600)
    return notice.model_copy(
        update={"due_at": now + timedelta(seconds=wait), "tries": notice.tries + 1}
    )


def goal_to_save(goal: Goal, expected_version: int | None) -> Goal:
    return goal.model_copy(
        update={"version": (expected_version or 0) + 1, "updated_at": utc_now()}, deep=True
    )


def ended_before(run: BackgroundRun, before: datetime) -> bool:
    """Whether a run is over, and was by then."""
    if run.status not in TERMINAL_RUN_STATUSES:
        return False
    ended = run.finished_at or run.queued_at or run.triggered_at
    return ensure_utc(ended) < ensure_utc(before)
