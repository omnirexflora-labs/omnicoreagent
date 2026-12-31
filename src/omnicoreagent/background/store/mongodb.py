"""A durable task store in MongoDB: a document per entity.

Scale plan, S2b. What this replaced was a snapshot store: every mutation took
a lock over the whole store, read all of its state, wrote a complete new
generation of every record, and moved a pointer at it. So one write copied
everything the store had ever kept, and the cost of a write grew with the
history behind it.

A document is an entity now:

    {prefix}_agents {prefix}_tasks {prefix}_schedules {prefix}_runs
    {prefix}_attempts
        _id is the entity's own id; ``data`` is the entity as JSON, beside the
        few fields the store filters, sorts and claims by, and a ``version``.

A write touches the document it writes. MongoDB makes a single document's
update atomic, so a claim is one ``find_one_and_update`` that names the status
and version it expected: exactly one worker wins, with no lock over anything
else. Indexes cover the four questions asked — claim a queued run, a task's
unfinished runs, a scheduled occurrence, and expired leases.

State the snapshot store wrote is imported on first use, so a deployment that
upgrades keeps its agents, tasks, runs and attempts; its collections are left
where they are.
"""

from __future__ import annotations

import asyncio
from datetime import datetime, timedelta, timezone
import random
from typing import Any, Callable, TypeVar
from uuid import uuid4

from omnicoreagent.background.errors import (
    AgentNotFoundError,
    InvalidTaskStoreError,
    RunCancellationRequestedError,
    RunLeaseError,
    RunNotFoundError,
    TaskNotFoundError,
    TaskStoreError,
)
from omnicoreagent.background.goal_models import Goal, GoalStatus
from omnicoreagent.background.lesson_models import LessonBook
from omnicoreagent.background.models import (
    AgentStop,
    ACTIVE_RUN_STATUSES,
    TERMINAL_RUN_STATUSES,
    BackgroundAgentSpec,
    BackgroundAttempt,
    BackgroundRun,
    BackgroundScheduleState,
    BackgroundTaskSpec,
    Message,
    Notice,
    OverlapPolicy,
    RunStatus,
    ScheduleType,
    build_occurrence_id,
    initial_schedule_due,
)
from omnicoreagent.core.logging import logger
from omnicoreagent.background.store.base import (
    AbstractTaskStore,
    ended_before,
    goal_conflict,
    claimed,
    goal_to_save,
    lessons_conflict,
    lessons_to_save,
)

T = TypeVar("T")

# How many queued runs a claim looks at before leaving the rest to the next
# poll, and how many times a contended write is tried again.
_CLAIM_CANDIDATES = 50
# How long one server may queue a run while the others wait, if it dies meanwhile.
HOLD_SECONDS = 5
# Old runs read, or removed, at once by a clean-up.
_CLEANUP_PAGE = 500
_RETRIES = 50

_UNFINISHED = {
    RunStatus.QUEUED,
    RunStatus.CLAIMED,
    RunStatus.RUNNING,
    RunStatus.RETRYING,
}
_LEASED = {RunStatus.CLAIMED, RunStatus.RUNNING, RunStatus.RETRYING}

_ALLOWED_TRANSITIONS: dict[RunStatus, set[RunStatus]] = {
    # Back to its wait when a client went on with it, or it asks again.
    RunStatus.QUEUED: {
        RunStatus.CLAIMED,
        RunStatus.CANCELLED,
        RunStatus.SKIPPED,
        RunStatus.AWAITING_APPROVAL,
        RunStatus.AWAITING_BUDGET,
    },
    RunStatus.CLAIMED: {
        RunStatus.QUEUED,
        RunStatus.RUNNING,
        RunStatus.AWAITING_APPROVAL,
        RunStatus.AWAITING_BUDGET,
        RunStatus.CANCELLED,
        RunStatus.FAILED,
    },
    RunStatus.RUNNING: {
        RunStatus.RETRYING,
        RunStatus.AWAITING_APPROVAL,
        RunStatus.AWAITING_BUDGET,
        RunStatus.COMPLETED,
        RunStatus.FAILED,
        RunStatus.TIMEOUT,
        RunStatus.CANCELLED,
    },
    RunStatus.RETRYING: {RunStatus.QUEUED, RunStatus.CANCELLED},
    # It ends without going back in the queue when a client's own agent.resume ended it.
    RunStatus.AWAITING_APPROVAL: {
        RunStatus.QUEUED,
        # Its next question, when a client's resume brought it there.
        RunStatus.AWAITING_APPROVAL,
        RunStatus.AWAITING_BUDGET,
        RunStatus.COMPLETED,
        RunStatus.FAILED,
        RunStatus.TIMEOUT,
        RunStatus.CANCELLED,
    },
    RunStatus.AWAITING_BUDGET: {
        RunStatus.QUEUED,
        # Its next question, when a client's resume brought it there.
        RunStatus.AWAITING_APPROVAL,
        RunStatus.AWAITING_BUDGET,
        RunStatus.COMPLETED,
        RunStatus.FAILED,
        RunStatus.TIMEOUT,
        RunStatus.CANCELLED,
    },
    RunStatus.COMPLETED: set(),
    RunStatus.FAILED: set(),
    RunStatus.CANCELLED: set(),
    RunStatus.TIMEOUT: set(),
    RunStatus.SKIPPED: set(),
}


def _now() -> datetime:
    return datetime.now(timezone.utc)


def _aware(value: datetime | None) -> datetime | None:
    if value is None:
        return None
    if value.tzinfo is None:
        return value.replace(tzinfo=timezone.utc)
    return value.astimezone(timezone.utc)


def _naive(value: datetime | None) -> datetime | None:
    """UTC without a zone: what MongoDB stores and compares."""
    moment = _aware(value)
    return moment.replace(tzinfo=None) if moment is not None else None


def _run_order_key(run: BackgroundRun) -> tuple[datetime, datetime, str]:
    queued_at = run.queued_at or run.triggered_at
    return (queued_at, run.triggered_at, run.run_id)


class MongoDbTaskStore(AbstractTaskStore):
    """Durable MongoDB task store: a document per entity."""

    def __init__(
        self,
        uri: str,
        database: str,
        *,
        collection_prefix: str | None = None,
        connect_timeout: float | None = None,
        lock_timeout: float = 30.0,
        lock_lease_seconds: float = 30.0,
    ) -> None:
        self.uri = uri
        self.database_name = database
        self.collection_prefix = collection_prefix or "omnicoreagent_background"
        self.connect_timeout = connect_timeout
        # Taken for callers that configured the snapshot store's lock; nothing
        # holds a lock over the whole store any more.
        self.lock_timeout = lock_timeout
        self.lock_lease_seconds = lock_lease_seconds
        self._client: Any = None
        self._db: Any = None
        self._closed = False
        self._backend_init_lock = asyncio.Lock()

    # --- plumbing ---------------------------------------------------------

    async def initialize(self) -> None:
        self._closed = False
        if self._db is not None:
            return
        try:
            from motor.motor_asyncio import AsyncIOMotorClient
            from pymongo.write_concern import WriteConcern
        except ImportError as exc:  # pragma: no cover - exercised without extra
            raise InvalidTaskStoreError(
                "MongoDB task store requires the mongodb extra: "
                "pip install 'omnicoreagent[mongodb]'"
            ) from exc

        kwargs: dict[str, Any] = {}
        if self.connect_timeout is not None:
            kwargs["serverSelectionTimeoutMS"] = int(self.connect_timeout * 1000)
        client = AsyncIOMotorClient(self.uri, **kwargs)
        database = client[self.database_name].with_options(
            write_concern=WriteConcern("majority")
        )
        await database.command("ping")
        self._client, self._db = client, database
        await self._ensure_indexes()
        await self._import_snapshot_state()

    async def close(self) -> None:
        self._closed = True
        client, self._client, self._db = self._client, None, None
        if client is not None:
            client.close()

    def _collection(self, name: str):
        if self._db is None:
            raise TaskStoreError("MongoDB task store is not initialized")
        return self._db[f"{self.collection_prefix}_{name}"]

    async def _ready(self, name: str):
        if self._db is None:
            async with self._backend_init_lock:
                if self._db is None:
                    # A manager is given its store before it is initialized and
                    # uses it straight away, so an operation connects.
                    await self.initialize()
        return self._collection(name)

    async def _ensure_indexes(self) -> None:
        """What the store asks for: the claim order, a task's runs, an
        occurrence, and what has aged out."""
        runs = self._collection("runs")
        await runs.create_index([("status", 1), ("queued_at", 1)])
        await runs.create_index([("task_id", 1), ("status", 1)])
        await runs.create_index([("task_id", 1), ("occurrence_id", 1)])
        await runs.create_index([("lease_expires_at", 1)])
        await self._collection("tasks").create_index([("agent_id", 1)])
        await self._collection("messages").create_index([("read_at", 1), ("task_id", 1)])
        await self._collection("notices").create_index([("due_at", 1)])
        await self._collection("goals").create_index([("status", 1)])
        await self._collection("goals").create_index([("parent_goal_id", 1)])
        await self._collection("attempts").create_index(
            [("run_id", 1), ("attempt_number", 1)]
        )

    @staticmethod
    def _document(model: Any, **fields: Any) -> dict[str, Any]:
        return {"data": model.model_dump_json(), **fields}

    @staticmethod
    def _model(document: dict[str, Any] | None, kind: Any) -> Any | None:
        if not document:
            return None
        return kind.model_validate_json(document["data"])

    async def _put(self, name: str, entity_id: str, document: dict[str, Any]) -> None:
        collection = await self._ready(name)
        await collection.update_one(
            {"_id": entity_id},
            {"$set": document, "$inc": {"version": 1}},
            upsert=True,
        )

    # --- agents -----------------------------------------------------------

    async def save_agent(self, spec: BackgroundAgentSpec) -> None:
        await self._put(
            "agents",
            spec.agent_id,
            self._document(spec, created_at=_naive(getattr(spec, "created_at", None))),
        )

    async def get_agent(self, agent_id: str) -> BackgroundAgentSpec | None:
        agents = await self._ready("agents")
        return self._model(await agents.find_one({"_id": agent_id}), BackgroundAgentSpec)

    async def delete_agent(self, agent_id: str) -> None:
        agents = await self._ready("agents")
        await agents.delete_one({"_id": agent_id})

    async def list_agents(self) -> list[BackgroundAgentSpec]:
        agents = await self._ready("agents")
        found = [
            self._model(document, BackgroundAgentSpec)
            async for document in agents.find().sort("created_at", 1)
        ]
        return self._sorted([agent for agent in found if agent is not None])

    # --- messages ---------------------------------------------------------

    async def save_message(self, message: Message) -> bool:
        from pymongo.errors import DuplicateKeyError

        messages = await self._ready("messages")
        # An insert, not an upsert: of two at the same moment one is refused,
        # and an upsert answers that with an error too, but only sometimes.
        try:
            await messages.insert_one(
                {
                    "_id": message.message_id,
                    **self._document(
                        message,
                        task_id=message.task_id,
                        sent_at=_naive(message.sent_at),
                        taken_by=message.taken_by,
                        read_at=_naive(message.read_at),
                    ),
                }
            )
        except DuplicateKeyError:
            return False
        return True

    async def list_messages(self, task_id: str | None = None) -> list[Message]:
        messages = await self._ready("messages")
        wanted = {"read_at": None, **({"task_id": task_id} if task_id is not None else {})}
        return [
            self._model(document, Message).model_copy(update={"taken_by": document["taken_by"]})
            async for document in messages.find(wanted).sort("sent_at", 1)
        ]

    async def take_message(self, message_id: str, run_id: str, taken_by: str | None) -> bool:
        messages = await self._ready("messages")
        won = await messages.update_one(
            {"_id": message_id, "read_at": None, "taken_by": taken_by}, {"$set": {"taken_by": run_id}}
        )
        return won.matched_count > 0

    async def mark_message_read(self, message_id: str) -> None:
        messages = await self._ready("messages")
        await messages.update_one({"_id": message_id}, {"$set": {"read_at": _naive(_now())}})

    async def delete_read_messages(self, before: datetime) -> None:
        messages = await self._ready("messages")
        await messages.delete_many({"read_at": {"$ne": None, "$lt": _naive(before)}})

    async def delete_messages(self, task_id: str) -> None:
        messages = await self._ready("messages")
        await messages.delete_many({"task_id": task_id})

    # --- notices ----------------------------------------------------------

    async def save_notice(self, notice: Notice) -> None:
        from pymongo.errors import DuplicateKeyError

        notices = await self._ready("notices")
        try:
            await notices.insert_one({"_id": notice.key, **self._notice_document(notice)})
        except DuplicateKeyError:
            pass  # it is kept already, as it was

    def _notice_document(self, notice: Notice) -> dict[str, Any]:
        # What a claim asks for stands beside the data: inside it, no query
        # can see it.
        return self._document(notice, due_at=_naive(notice.due_at), tries=notice.tries)

    async def claim_notice(self) -> Notice | None:
        notices = await self._ready("notices")
        while True:
            now = _now()
            document = await notices.find_one({"due_at": {"$lte": _naive(now)}}, sort=[("due_at", 1)])
            if document is None:
                return None
            before = self._model(document, Notice)
            notice = claimed(before, now)
            won = await notices.update_one(
                {"_id": notice.key, "tries": before.tries}, {"$set": self._notice_document(notice)}
            )
            if won.modified_count:
                return notice
            # Another worker claimed or deleted it first: look for the next.

    async def delete_notice(self, key: str) -> None:
        notices = await self._ready("notices")
        await notices.delete_one({"_id": key})

    # --- stopped agents ---------------------------------------------------

    async def save_agent_stop(self, stop: AgentStop) -> None:
        await self._put("agent_stops", stop.agent_id, self._document(stop))

    async def get_agent_stop(self, agent_id: str) -> AgentStop | None:
        stops = await self._ready("agent_stops")
        return self._model(await stops.find_one({"_id": agent_id}), AgentStop)

    async def delete_agent_stop(self, agent_id: str) -> None:
        stops = await self._ready("agent_stops")
        await stops.delete_one({"_id": agent_id})

    # --- lessons ----------------------------------------------------------

    async def save_lessons(self, book: LessonBook) -> LessonBook:
        from pymongo.errors import DuplicateKeyError

        lessons, saved = await self._ready("lessons"), lessons_to_save(book)
        document = self._document(saved, version=saved.version)
        if book.version == 0:
            try:
                await lessons.insert_one({"_id": saved.agent_id, **document})
            except DuplicateKeyError:
                raise lessons_conflict(book) from None
            return saved
        result = await lessons.update_one({"_id": book.agent_id, "version": book.version}, {"$set": document})
        if result.matched_count == 0:
            raise lessons_conflict(book)
        return saved

    async def get_lessons(self, agent_id: str) -> LessonBook | None:
        lessons = await self._ready("lessons")
        return self._model(await lessons.find_one({"_id": agent_id}), LessonBook)

    async def delete_lessons(self, agent_id: str) -> None:
        lessons = await self._ready("lessons")
        await lessons.delete_one({"_id": agent_id})

    # --- goals ------------------------------------------------------------

    async def save_goal(self, goal: Goal, expected_version: int | None) -> Goal:
        from pymongo.errors import DuplicateKeyError

        goals = await self._ready("goals")
        saved = goal_to_save(goal, expected_version)
        document = self._document(
            saved,
            agent_id=saved.agent_id,
            status=saved.status.value,
            parent_goal_id=saved.parent_goal_id,
            created_at=_naive(saved.created_at),
            version=saved.version,
        )
        if expected_version is None:
            try:
                await goals.insert_one({"_id": saved.goal_id, **document})
            except DuplicateKeyError:
                raise goal_conflict(goal, expected_version) from None
            return saved
        result = await goals.update_one(
            {"_id": goal.goal_id, "version": expected_version}, {"$set": document}
        )
        if result.matched_count == 0:
            raise goal_conflict(goal, expected_version)
        return saved

    async def get_goal(self, goal_id: str) -> Goal | None:
        goals = await self._ready("goals")
        return self._model(await goals.find_one({"_id": goal_id}), Goal)

    async def delete_goal(self, goal_id: str) -> None:
        goals = await self._ready("goals")
        await goals.delete_one({"_id": goal_id})

    async def list_goals(
        self,
        agent_id: str | None = None,
        statuses: set[GoalStatus] | None = None,
        parent_goal_id: str | None = None,
    ) -> list[Goal]:
        goals = await self._ready("goals")
        wanted: dict[str, Any] = {}
        if agent_id is not None:
            wanted["agent_id"] = agent_id
        if statuses is not None:
            wanted["status"] = {"$in": [item.value for item in statuses]}
        if parent_goal_id is not None:
            wanted["parent_goal_id"] = parent_goal_id
        return [
            self._model(document, Goal)
            async for document in goals.find(wanted).sort("created_at", 1)
        ]

    # --- tasks ------------------------------------------------------------

    async def save_task(self, spec: BackgroundTaskSpec) -> None:
        if await self.get_agent(spec.agent_id) is None:
            raise AgentNotFoundError(f"Agent not found: {spec.agent_id}")
        tasks = await self._ready("tasks")
        schedules = await self._ready("schedules")
        existing = self._model(
            await tasks.find_one({"_id": spec.task_id}), BackgroundTaskSpec
        )
        await self._put(
            "tasks",
            spec.task_id,
            self._document(
                spec,
                agent_id=spec.agent_id,
                enabled=bool(spec.enabled),
                created_at=_naive(getattr(spec, "created_at", None)),
            ),
        )
        if existing is not None and existing.schedule == spec.schedule:
            return
        current = self._model(
            await schedules.find_one({"_id": spec.task_id}), BackgroundScheduleState
        )
        revision = (current.schedule_revision + 1) if (existing and current) else 1
        await self._write_schedule(
            BackgroundScheduleState(
                task_id=spec.task_id,
                next_due_at=initial_schedule_due(spec.schedule, _now()),
                schedule_revision=revision,
            )
        )

    async def get_task(self, task_id: str) -> BackgroundTaskSpec | None:
        tasks = await self._ready("tasks")
        return self._model(await tasks.find_one({"_id": task_id}), BackgroundTaskSpec)

    async def delete_task(self, task_id: str) -> None:
        tasks = await self._ready("tasks")
        schedules = await self._ready("schedules")
        await tasks.delete_one({"_id": task_id})
        await schedules.delete_one({"_id": task_id})

    async def delete_runs_for_task(self, task_id: str) -> None:
        runs = await self._ready("runs")
        attempts = await self._ready("attempts")
        run_ids = [document["_id"] async for document in runs.find({"task_id": task_id})]
        if run_ids:
            await attempts.delete_many({"run_id": {"$in": run_ids}})
        await runs.delete_many({"task_id": task_id})

    async def delete_finished_runs(self, before: datetime) -> int:
        runs = await self._ready("runs")
        attempts = await self._ready("attempts")
        removed, ended = 0, []

        async def remove() -> int:
            await attempts.delete_many({"run_id": {"$in": ended}})
            return (await runs.delete_many({"_id": {"$in": ended}})).deleted_count

        # Ended before the cutoff, so queued before it too (or never queued).
        old = {
            "status": {"$in": [status.value for status in TERMINAL_RUN_STATUSES]},
            "$or": [{"queued_at": {"$lt": _naive(before)}}, {"queued_at": None}],
        }
        async for document in runs.find(old):
            run = self._model(document, BackgroundRun)
            if run is not None and ended_before(run, before):
                ended.append(run.run_id)
            if len(ended) >= _CLEANUP_PAGE:
                removed += await remove()
                ended = []
        if ended:
            removed += await remove()
        return removed

    async def list_tasks(
        self, agent_id: str | None = None, enabled: bool | None = None
    ) -> list[BackgroundTaskSpec]:
        tasks = await self._ready("tasks")
        query: dict[str, Any] = {}
        if agent_id is not None:
            query["agent_id"] = agent_id
        if enabled is not None:
            query["enabled"] = bool(enabled)
        found = [
            self._model(document, BackgroundTaskSpec)
            async for document in tasks.find(query).sort("created_at", 1)
        ]
        return self._sorted([task for task in found if task is not None])

    # --- schedules --------------------------------------------------------

    async def _write_schedule(self, state: BackgroundScheduleState) -> None:
        await self._put(
            "schedules",
            state.task_id,
            self._document(
                state,
                next_due_at=_naive(state.next_due_at),
                paused=bool(state.paused),
                schedule_revision=state.schedule_revision,
            ),
        )

    async def save_schedule_state(self, state: BackgroundScheduleState) -> None:
        if await self.get_task(state.task_id) is None:
            raise TaskNotFoundError(f"Task not found: {state.task_id}")
        await self._write_schedule(state)

    async def set_schedule_paused(
        self, task_id: str, paused: bool, *, reason: str | None = None
    ) -> BackgroundScheduleState:
        def change(state: BackgroundScheduleState) -> BackgroundScheduleState:
            return state.model_copy(
                update={
                    "paused": paused,
                    "paused_reason": reason if paused else None,
                    "updated_at": _now(),
                },
                deep=True,
            )

        return await self._change_schedule(task_id, change)

    async def get_schedule_state(self, task_id: str) -> BackgroundScheduleState | None:
        schedules = await self._ready("schedules")
        return self._model(
            await schedules.find_one({"_id": task_id}), BackgroundScheduleState
        )

    async def get_due_schedules(
        self, now: datetime, limit: int
    ) -> list[tuple[BackgroundTaskSpec, BackgroundScheduleState, str]]:
        schedules = await self._ready("schedules")
        due: list[tuple[BackgroundTaskSpec, BackgroundScheduleState, str]] = []
        documents = schedules.find(
            {"paused": False, "next_due_at": {"$ne": None, "$lte": _naive(now)}}
        ).sort("next_due_at", 1)
        async for document in documents:
            if len(due) >= limit:
                break
            state = self._model(document, BackgroundScheduleState)
            task = await self.get_task(state.task_id)
            if task is None or not task.enabled:
                continue
            if task.schedule.type == ScheduleType.MANUAL:
                continue
            due.append(
                (
                    task,
                    state,
                    build_occurrence_id(
                        task.schedule.type, state.schedule_revision, state.next_due_at
                    ),
                )
            )
        return due

    async def advance_schedule(
        self,
        task_id: str,
        expected_revision: int,
        occurrence_id: str,
        next_due_at: datetime | None,
    ) -> BackgroundScheduleState:
        def change(state: BackgroundScheduleState) -> BackgroundScheduleState:
            if state.schedule_revision != expected_revision:
                raise TaskStoreError("Schedule revision mismatch")
            return self._advanced(state, next_due_at)

        return await self._change_schedule(task_id, change)

    async def _change_schedule(
        self,
        task_id: str,
        change: Callable[[BackgroundScheduleState], BackgroundScheduleState],
    ) -> BackgroundScheduleState:
        """Read, decide, and write the document back if nothing else did."""
        schedules = await self._ready("schedules")
        for _ in range(_RETRIES):
            document = await schedules.find_one({"_id": task_id})
            if not document:
                raise TaskNotFoundError(f"Schedule state not found for task: {task_id}")
            state = self._model(document, BackgroundScheduleState)
            updated = change(state)
            result = await schedules.update_one(
                {"_id": task_id, "version": document.get("version")},
                {
                    "$set": self._document(
                        updated,
                        next_due_at=_naive(updated.next_due_at),
                        paused=bool(updated.paused),
                        schedule_revision=updated.schedule_revision,
                    ),
                    "$inc": {"version": 1},
                },
            )
            if result.modified_count == 1:
                return updated
        raise TaskStoreError(f"Schedule for task {task_id} is being changed elsewhere")

    @staticmethod
    def _advanced(
        state: BackgroundScheduleState, next_due_at: datetime | None
    ) -> BackgroundScheduleState:
        return state.model_copy(
            update={
                "last_due_at": state.next_due_at,
                "last_dispatched_at": _now(),
                "next_due_at": _aware(next_due_at),
                "updated_at": _now(),
            },
            deep=True,
        )

    # --- runs -------------------------------------------------------------

    def _run_document(self, run: BackgroundRun) -> dict[str, Any]:
        return self._document(
            run,
            task_id=run.task_id,
            agent_id=run.agent_id,
            status=run.status.value,
            occurrence_id=run.occurrence_id,
            queued_at=_naive(run.queued_at or run.triggered_at),
            triggered_at=_naive(run.triggered_at),
            lease_expires_at=_naive(run.lease_expires_at),
            cancel_requested_at=_naive(run.cancel_requested_at),
            unfinished=run.status not in TERMINAL_RUN_STATUSES,
        )

    async def _run(self, run_id: str) -> BackgroundRun | None:
        runs = await self._ready("runs")
        return self._model(await runs.find_one({"_id": run_id}), BackgroundRun)

    async def _open_runs(self, task_id: str) -> list[BackgroundRun]:
        """A task's unfinished runs: bounded by work in flight, not history."""
        runs = await self._ready("runs")
        found = [
            self._model(document, BackgroundRun)
            async for document in runs.find({"task_id": task_id, "unfinished": True})
        ]
        return [run for run in found if run is not None]

    async def dispatch_scheduled_run(
        self,
        run: BackgroundRun,
        overlap_policy: OverlapPolicy,
        expected_schedule_revision: int,
        next_due_at: datetime | None,
    ) -> BackgroundRun:
        if not run.occurrence_id:
            raise TaskStoreError("Scheduled runs require occurrence_id")
        runs = await self._ready("runs")
        taken = await runs.find_one(
            {"task_id": run.task_id, "occurrence_id": run.occurrence_id}
        )
        state = await self.get_schedule_state(run.task_id)
        if state is None:
            raise TaskNotFoundError(f"Schedule state not found for task: {run.task_id}")
        if state.schedule_revision != expected_schedule_revision:
            raise TaskStoreError("Schedule revision mismatch")
        created = (
            self._model(taken, BackgroundRun) if taken
            else await self.create_run_with_overlap_guard(run, overlap_policy)
        )

        def moved_on(current: BackgroundScheduleState) -> BackgroundScheduleState:
            if current.schedule_revision != expected_schedule_revision:
                return current  # registered again since, with times of its own
            if created.run_id != run.run_id and _aware(current.next_due_at) != _aware(run.due_at):
                return current  # another server has moved it on
            return self._advanced(current, next_due_at)

        # Also when the run was there already: its server's connection dropped
        # before this write, and the schedule stood still for good.
        await self._change_schedule(run.task_id, moved_on)
        return created

    async def create_run_with_overlap_guard(
        self, run: BackgroundRun, overlap_policy: OverlapPolicy
    ) -> BackgroundRun:
        if await self.get_task(run.task_id) is None:
            raise TaskNotFoundError(f"Task not found: {run.task_id}")
        looks = overlap_policy in {OverlapPolicy.SKIP_IF_RUNNING, OverlapPolicy.CANCEL_PREVIOUS}
        if not looks and not run.occurrence_id:
            return await self._create_run(run, overlap_policy)
        # One at a time for a task: a schedule and a message queued a goal's run
        # within 5 ms, and neither saw the other's (PostgreSQL, 2026-12-30).
        tasks, mine = await self._ready("tasks"), uuid4().hex
        while True:
            now = _now()
            held = await tasks.update_one(
                {"_id": run.task_id, "$or": [{"held_until": None}, {"held_until": {"$lt": now}}]},
                {"$set": {"held_until": now + timedelta(seconds=HOLD_SECONDS), "held_by": mine}},
            )
            if held.modified_count:
                break
            if await self.get_task(run.task_id) is None:
                raise TaskNotFoundError(f"Task not found: {run.task_id}")
            await asyncio.sleep(random.uniform(0.005, 0.03))
        try:
            return await self._create_run(run, overlap_policy)
        finally:
            try:
                await tasks.update_one({"_id": run.task_id, "held_by": mine}, {"$set": {"held_until": None}})
            except Exception as exc:  # noqa: BLE001 - the run is saved, and the hold ends by itself.
                logger.warning(f"Could not let go of task {run.task_id}: {type(exc).__name__}: {exc}")

    async def _create_run(self, run: BackgroundRun, overlap_policy: OverlapPolicy) -> BackgroundRun:
        runs = await self._ready("runs")
        if await runs.find_one({"_id": run.run_id}):
            raise TaskStoreError(f"Run already exists: {run.run_id}")
        if run.occurrence_id:
            # Queued by another server since the caller looked.
            taken = await runs.find_one({"task_id": run.task_id, "occurrence_id": run.occurrence_id})
            if taken:
                return self._model(taken, BackgroundRun)
        active: list[BackgroundRun] = []
        if overlap_policy in {
            OverlapPolicy.SKIP_IF_RUNNING,
            OverlapPolicy.CANCEL_PREVIOUS,
        }:
            # Only these consult what else is open, so only they read it.
            active = [
                item
                for item in await self._open_runs(run.task_id)
                if item.status in ACTIVE_RUN_STATUSES
            ]
        if active and overlap_policy == OverlapPolicy.SKIP_IF_RUNNING:
            skipped = run.model_copy(
                update={"status": RunStatus.SKIPPED, "finished_at": _now()}, deep=True
            )
            await self._put("runs", skipped.run_id, self._run_document(skipped))
            return skipped
        if active and overlap_policy == OverlapPolicy.CANCEL_PREVIOUS:
            for item in active:
                await runs.update_one(
                    {"_id": item.run_id},
                    {
                        "$set": self._run_document(
                            item.model_copy(
                                update={"cancel_requested_at": _now()}, deep=True
                            )
                        ),
                        "$inc": {"version": 1},
                    },
                )
        await self._put("runs", run.run_id, self._run_document(run))
        return run

    async def create_event_run_idempotent(
        self, run: BackgroundRun, overlap_policy: OverlapPolicy
    ) -> tuple[BackgroundRun, bool]:
        if not run.occurrence_id:
            raise TaskStoreError("Event runs require occurrence_id")
        runs = await self._ready("runs")
        taken = await runs.find_one(
            {"task_id": run.task_id, "occurrence_id": run.occurrence_id}
        )
        if taken:
            return self._model(taken, BackgroundRun), False
        created = await self.create_run_with_overlap_guard(run, overlap_policy)
        return created, created.run_id == run.run_id

    async def get_run(self, run_id: str) -> BackgroundRun | None:
        return await self._run(run_id)

    async def update_run_metadata(
        self,
        run_id: str,
        patch: dict,
        worker_id: str | None = None,
        lease_token: str | None = None,
    ) -> BackgroundRun:
        def change(run: BackgroundRun) -> BackgroundRun:
            if worker_id is not None or lease_token is not None:
                self._verify_lease(run, worker_id, lease_token)
            return run.model_copy(
                update={"metadata": {**run.metadata, **patch}}, deep=True
            )

        return await self._change_run(run_id, change)

    async def transition_run(
        self,
        run_id: str,
        expected: set[RunStatus],
        next_status: RunStatus,
        patch: dict | None = None,
        worker_id: str | None = None,
        lease_token: str | None = None,
    ) -> BackgroundRun:
        def change(run: BackgroundRun) -> BackgroundRun:
            if run.status not in expected:
                raise TaskStoreError(
                    f"Run {run_id} status {run.status.value} not in expected states"
                )
            if next_status not in _ALLOWED_TRANSITIONS[run.status]:
                raise TaskStoreError(
                    f"Invalid run transition {run.status.value} -> {next_status.value}"
                )
            if run.status in {RunStatus.CLAIMED, RunStatus.RUNNING, RunStatus.RETRYING}:
                self._verify_lease(run, worker_id, lease_token)
            if (
                next_status
                in {RunStatus.COMPLETED, RunStatus.RETRYING, RunStatus.QUEUED}
                and run.cancel_requested_at is not None
            ):
                raise RunCancellationRequestedError(
                    "Run cancellation requested before non-terminal transition"
                )
            update = {**(patch or {}), "status": next_status}
            if next_status in TERMINAL_RUN_STATUSES:
                update.setdefault("finished_at", _now())
                update.setdefault("lease_owner", None)
                update.setdefault("lease_token", None)
                update.setdefault("lease_expires_at", None)
            return run.model_copy(update=update, deep=True)

        return await self._change_run(run_id, change)

    async def _change_run(
        self, run_id: str, change: Callable[[BackgroundRun], BackgroundRun]
    ) -> BackgroundRun:
        """Read one run, decide, and write it back if nothing else did."""
        runs = await self._ready("runs")
        for _ in range(_RETRIES):
            document = await runs.find_one({"_id": run_id})
            if not document:
                raise RunNotFoundError(f"Run not found: {run_id}")
            updated = change(self._model(document, BackgroundRun))
            result = await runs.update_one(
                {"_id": run_id, "version": document.get("version")},
                {"$set": self._run_document(updated), "$inc": {"version": 1}},
            )
            if result.modified_count == 1:
                return updated
        raise TaskStoreError(f"Run {run_id} is being changed elsewhere")

    async def list_runs(
        self, task_id: str | None = None, status: RunStatus | None = None
    ) -> list[BackgroundRun]:
        runs = await self._ready("runs")
        query: dict[str, Any] = {}
        if task_id is not None:
            query["task_id"] = task_id
        if status is not None:
            query["status"] = status.value
        found = [
            self._model(document, BackgroundRun)
            async for document in runs.find(query).sort("queued_at", 1)
        ]
        return self._sorted([run for run in found if run is not None], "queued_at")

    async def list_active_runs(self, task_id: str | None = None) -> list[BackgroundRun]:
        runs = await self._ready("runs")
        query: dict[str, Any] = {
            "status": {"$in": [status.value for status in ACTIVE_RUN_STATUSES]}
        }
        if task_id is not None:
            query["task_id"] = task_id
        found = [
            self._model(document, BackgroundRun)
            async for document in runs.find(query).sort("queued_at", 1)
        ]
        return self._sorted([run for run in found if run is not None], "queued_at")

    async def list_claimable_runs(self, limit: int) -> list[BackgroundRun]:
        return await self._claimable(limit)

    async def _claimable(self, limit: int) -> list[BackgroundRun]:
        """Queued runs whose turn it is, in order."""
        runs = await self._ready("runs")
        documents = (
            runs.find(
                {"status": RunStatus.QUEUED.value, "queued_at": {"$lte": _naive(_now())}}
            )
            .sort([("queued_at", 1), ("_id", 1)])
            .limit(max(limit, 1) + _CLAIM_CANDIDATES)
        )
        claimable: list[BackgroundRun] = []
        policies: dict[str, OverlapPolicy] = {}
        async for document in documents:
            if len(claimable) >= limit:
                break
            run = self._model(document, BackgroundRun)
            if run is None:
                continue
            if run.task_id not in policies:
                task = await self.get_task(run.task_id)
                if task is None:
                    continue
                policies[run.task_id] = task.overlap_policy
            if policies[run.task_id] == OverlapPolicy.QUEUE_NEXT and await self._has_earlier_work(run):
                continue
            claimable.append(run)
        return claimable

    async def _has_earlier_work(self, run: BackgroundRun) -> bool:
        """Is another unfinished run of this task ahead of this one?"""
        order = _run_order_key(run)
        return any(
            item.run_id != run.run_id and item.status in _UNFINISHED and _run_order_key(item) < order
            for item in await self._open_runs(run.task_id)
        )

    async def _its_turn(self, run: BackgroundRun) -> bool:
        """What ``_claimable`` asks of each run, for one of them: a worker can
        want one that is far behind in the queue."""
        task = await self.get_task(run.task_id)
        if task is None or (run.queued_at is not None and _aware(run.queued_at) > _now()):
            return False
        return task.overlap_policy != OverlapPolicy.QUEUE_NEXT or not await self._has_earlier_work(run)

    async def claim_next_run(
        self, worker_id: str, lease_seconds: int
    ) -> BackgroundRun | None:
        for run in await self._claimable(_CLAIM_CANDIDATES):
            try:
                return await self._claim(run.run_id, worker_id, lease_seconds)
            except (RunLeaseError, TaskStoreError):
                continue  # another worker took it; try the next one
        return None

    async def claim_run(
        self, run_id: str, worker_id: str, lease_seconds: int
    ) -> BackgroundRun:
        run = await self._run(run_id)
        if run is None:
            raise RunNotFoundError(f"Run not found: {run_id}")
        if run.status != RunStatus.QUEUED:
            raise RunLeaseError(f"Run {run_id} is not queued")
        if not await self._its_turn(run):
            raise RunLeaseError(f"Run {run_id} is blocked by overlap policy")
        return await self._claim(run_id, worker_id, lease_seconds)

    async def _claim(
        self, run_id: str, worker_id: str, lease_seconds: int
    ) -> BackgroundRun:
        def change(run: BackgroundRun) -> BackgroundRun:
            if run.status != RunStatus.QUEUED:
                raise RunLeaseError(f"Run {run_id} is not queued")
            return self._leased(run, worker_id, lease_seconds, claim=True)

        return await self._change_run(run_id, change)

    async def steal_expired_run(
        self, run_id: str, worker_id: str, lease_seconds: int
    ) -> BackgroundRun:
        def change(run: BackgroundRun) -> BackgroundRun:
            if not run.lease_expires_at or _aware(run.lease_expires_at) > _now():
                raise RunLeaseError(f"Run {run_id} lease has not expired")
            return self._leased(run, worker_id, lease_seconds, claim=False)

        return await self._change_run(run_id, change)

    @staticmethod
    def _leased(
        run: BackgroundRun, worker_id: str, lease_seconds: int, *, claim: bool
    ) -> BackgroundRun:
        update = {
            "lease_owner": worker_id,
            "lease_token": uuid4().hex,
            "lease_generation": run.lease_generation + 1,
            "lease_expires_at": _now() + timedelta(seconds=lease_seconds),
            "heartbeat_at": _now(),
        }
        if claim:
            update["status"] = RunStatus.CLAIMED
            update["claimed_at"] = _now()
        return run.model_copy(update=update, deep=True)

    async def refresh_lease(
        self, run_id: str, worker_id: str, lease_token: str, lease_seconds: int
    ) -> None:
        def change(run: BackgroundRun) -> BackgroundRun:
            self._verify_lease(run, worker_id, lease_token)
            return run.model_copy(
                update={
                    "heartbeat_at": _now(),
                    "lease_expires_at": _now() + timedelta(seconds=lease_seconds),
                },
                deep=True,
            )

        await self._change_run(run_id, change)

    async def release_lease(self, run_id: str, worker_id: str, lease_token: str) -> None:
        def change(run: BackgroundRun) -> BackgroundRun:
            self._verify_lease(run, worker_id, lease_token)
            return run.model_copy(
                update={
                    "lease_owner": None,
                    "lease_token": None,
                    "lease_expires_at": None,
                },
                deep=True,
            )

        await self._change_run(run_id, change)

    async def list_expired_leases(self, now: datetime) -> list[BackgroundRun]:
        runs = await self._ready("runs")
        moment = _aware(now)
        documents = runs.find(
            {
                "status": {"$in": [status.value for status in _LEASED]},
                "lease_expires_at": {"$ne": None, "$lte": _naive(now)},
            }
        ).sort("lease_expires_at", 1)
        found = []
        async for document in documents:
            run = self._model(document, BackgroundRun)
            if (
                run is not None
                and run.lease_expires_at is not None
                and _aware(run.lease_expires_at) <= moment
            ):
                found.append(run)
        return self._sorted(found, "lease_expires_at")

    async def request_cancel(self, run_id: str) -> None:
        def change(run: BackgroundRun) -> BackgroundRun:
            return run.model_copy(update={"cancel_requested_at": _now()}, deep=True)

        await self._change_run(run_id, change)

    async def is_cancel_requested(self, run_id: str) -> bool:
        runs = await self._ready("runs")
        document = await runs.find_one(
            {"_id": run_id}, projection={"cancel_requested_at": 1}
        )
        return bool(document and document.get("cancel_requested_at") is not None)

    # --- attempts ---------------------------------------------------------

    async def create_attempt(self, attempt: BackgroundAttempt) -> None:
        run = await self._run(attempt.run_id)
        if run is None:
            raise RunNotFoundError(f"Run not found: {attempt.run_id}")
        self._verify_lease(run, attempt.worker_id, attempt.lease_token)
        attempts = await self._ready("attempts")
        if await attempts.find_one({"_id": attempt.attempt_id}):
            raise TaskStoreError(f"Attempt already exists: {attempt.attempt_id}")
        await self._put(
            "attempts",
            attempt.attempt_id,
            self._document(
                attempt,
                run_id=attempt.run_id,
                attempt_number=attempt.attempt_number,
            ),
        )

    async def update_attempt(
        self, attempt_id: str, patch: dict, worker_id: str, lease_token: str
    ) -> BackgroundAttempt:
        attempts = await self._ready("attempts")
        document = await attempts.find_one({"_id": attempt_id})
        if not document:
            raise TaskStoreError(f"Attempt not found: {attempt_id}")
        attempt = self._model(document, BackgroundAttempt)
        run = await self._run(attempt.run_id)
        if run is None:
            raise RunNotFoundError(f"Run not found: {attempt.run_id}")
        self._verify_lease(run, worker_id, lease_token)
        updated = attempt.model_copy(update=patch, deep=True)
        await self._put(
            "attempts",
            attempt_id,
            self._document(
                updated, run_id=updated.run_id, attempt_number=updated.attempt_number
            ),
        )
        return updated

    async def list_attempts(self, run_id: str) -> list[BackgroundAttempt]:
        attempts = await self._ready("attempts")
        found = [
            self._model(document, BackgroundAttempt)
            async for document in attempts.find({"run_id": run_id}).sort(
                "attempt_number", 1
            )
        ]
        return [attempt for attempt in found if attempt is not None]

    # --- leases and ordering ----------------------------------------------

    @staticmethod
    def _verify_lease(
        run: BackgroundRun, worker_id: str | None, lease_token: str | None
    ) -> None:
        if not worker_id or not lease_token:
            raise RunLeaseError("worker_id and lease_token are required")
        if run.lease_owner != worker_id or run.lease_token != lease_token:
            raise RunLeaseError("Run lease token mismatch")
        if run.lease_expires_at is not None and _aware(run.lease_expires_at) <= _now():
            raise RunLeaseError("Run lease has expired")

    @staticmethod
    def _sorted(items: list[Any], field: str = "created_at") -> list[Any]:
        return sorted(items, key=lambda item: getattr(item, field, None) or _now())

    # --- the snapshot store's state ---------------------------------------

    async def _import_snapshot_state(self) -> None:
        """Take over what the snapshot store wrote, once.

        It kept a generation of records and a pointer at the live one. If that
        pointer is there and nothing has been written a document at a time yet,
        its records become entities; the old collections are left alone, so a
        downgrade still finds its own state.
        """
        locks = self._collection("locks")
        state = await locks.find_one({"_id": "task_store"})
        generation = (state or {}).get("active_generation")
        if not generation:
            return
        if await self._collection("runs").find_one({}) or await self._collection(
            "tasks"
        ).find_one({}):
            return
        documents = self._collection("snapshots").find({"_generation": generation})
        kept: dict[str, dict[str, Any]] = {
            "agents": {},
            "tasks": {},
            "schedule_states": {},
            "runs": {},
            "attempts": {},
        }
        cancelled: set[str] = set()
        async for document in documents:
            category = document.get("category")
            if category == "cancel_requested":
                cancelled.add(document["record_id"])
            elif category in kept:
                kept[category][document["record_id"]] = document["value"]

        for record in kept["agents"].values():
            await self.save_agent(BackgroundAgentSpec.model_validate(record))
        for record in kept["tasks"].values():
            await self.save_task(BackgroundTaskSpec.model_validate(record))
        for task_id, record in kept["schedule_states"].items():
            if task_id in kept["tasks"]:
                await self._write_schedule(
                    BackgroundScheduleState.model_validate(record)
                )
        for run_id, record in kept["runs"].items():
            run = BackgroundRun.model_validate(record)
            if run_id in cancelled and run.cancel_requested_at is None:
                run = run.model_copy(update={"cancel_requested_at": _now()}, deep=True)
            await self._put("runs", run.run_id, self._run_document(run))
        for record in kept["attempts"].values():
            attempt = BackgroundAttempt.model_validate(record)
            await self._put(
                "attempts",
                attempt.attempt_id,
                self._document(
                    attempt,
                    run_id=attempt.run_id,
                    attempt_number=attempt.attempt_number,
                ),
            )
