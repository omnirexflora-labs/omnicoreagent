"""Messages that land, whatever the agent is doing.

An app had to find the live run and steer it. ``run_now`` on a busy task was
recorded as skipped and the message was gone, and one that came during a run's
last step was never read (0.8.2, 2026-12-29). ``send_message`` saves the message
first. A run that is under way reads it before its next step, one that waits for
a person reads it when it goes on, and a task that is asleep is woken for it.

A message is only ever words. It is read by the model, as anything a person
types, and nothing here turns one into an approval, a budget or an accepted
result: each of those has a call of its own that records who gave it.

It arrives once. The run that reads a message first puts its id on its own
durable record, and only then is the message marked as read. If the process dies
in between, the record says whether it arrived.
"""

from __future__ import annotations

from datetime import timedelta
from enum import Enum
import time
from typing import Any

from omnicoreagent.background.errors import GoalClosedError, TaskNotFoundError
from omnicoreagent.background.goal_models import GOAL_KEY, Goal, GoalStatus
from omnicoreagent.background.models import (
    TERMINAL_RUN_STATUSES,
    WAITING_RUN_STATUSES,
    BackgroundRun,
    BackgroundTaskSpec,
    Message,
    RunStatus,
    StrictModel,
    ensure_utc,
    utc_now,
)
from omnicoreagent.background.stops import stopped
from omnicoreagent.core.logging import logger

LOOK_EVERY_SECONDS = 1.0
# Kept after they were read, so that a message sent twice with one id is
# recognized.
KEEP_READ_DAYS = 7
# On a run that a message started.
WOKEN_KEY = "woken_by_message"

_AGAIN_SECONDS = 5.0
_AGAIN_AT_MOST = 600.0
# After this many failed runs with it, one run goes without a message, to see
# whether the message is what fails them.
_FAILED_BEFORE_ONE_WITHOUT = 3


class MessageState(str, Enum):
    # A run is under way and reads it before its next step.
    ARRIVING = "arriving"
    # The agent was asleep, and is woken for it.
    WAKING = "waking"
    # Kept until something else is over; ``why`` says what.
    HELD = "held"
    # The prompt-injection check refused it. It was not kept.
    BLOCKED = "blocked"
    # The same ``message_id`` was sent before.
    REPEATED = "repeated"


class SentMessage(StrictModel):
    """What became of a message."""

    message_id: str
    state: MessageState
    task_id: str
    run_id: str | None = None
    why: str | None = None


class Messages:
    """Keeps messages, wakes agents for them, and hands them to runs."""

    def __init__(self, manager: Any) -> None:
        self._manager = manager
        self._next_look = 0.0
        self._next_clean_up = 0.0
        self._store_keeps_messages = True
        # Tasks woken for a message that is still unread: when to try again.
        self._again: dict[str, tuple[int, float]] = {}

    @property
    def _store(self) -> Any:
        return self._manager.task_store

    # --- sending -----------------------------------------------------------

    async def send(self, message: Message) -> SentMessage:
        said = {"message_id": message.message_id, "task_id": message.task_id}
        task = await self._store.get_task(message.task_id)
        if task is None:
            raise TaskNotFoundError(f"Task not found: {message.task_id}")
        goal = await self._goal_of(task)
        if goal is not None and goal.status in {GoalStatus.MET, GoalStatus.EXPIRED}:
            raise GoalClosedError(f"Goal {goal.goal_id} is {goal.status.value}: nobody works on it")
        if await self._refused(message, task.agent_id):
            return SentMessage(state=MessageState.BLOCKED, why="the prompt-injection check refused it", **said)
        if not await self._store.save_message(message):
            return SentMessage(state=MessageState.REPEATED, **said)
        try:
            return await self._deliver(task, goal, said)
        except Exception as exc:  # noqa: BLE001 - it is kept, and the next look tries.
            why = f"{type(exc).__name__}: {exc}"
            logger.warning(f"Could not wake {task.task_id} for a message yet: {why}")
            return SentMessage(state=MessageState.HELD, why=why, **said)

    async def _refused(self, message: Message, agent_id: str) -> bool:
        """The check that ``agent.steer`` makes. Where the agent isn't in this
        process, the run makes it when it reads the message."""
        agent = self._manager._agents.get(agent_id)
        if agent is None or not hasattr(agent, "guardrail"):
            return False
        if not getattr(agent, "_initialized", True):
            await agent.initialize()  # which is what builds the guardrail
        message.checked = True
        return not is_safe(agent, message.text)

    async def _deliver(
        self, task: BackgroundTaskSpec, goal: Goal | None, said: dict[str, Any]
    ) -> SentMessage:
        """Start a run for a waiting message, or say what it waits for."""
        for run in await self._store.list_active_runs(task.task_id):
            if run.status in WAITING_RUN_STATUSES:
                why = f"its run is {run.status.value}, and reads the message when that is decided"
                return SentMessage(state=MessageState.HELD, run_id=run.run_id, why=why, **said)
            return SentMessage(state=MessageState.ARRIVING, run_id=run.run_id, **said)
        why = await self._why_held(task, goal)
        if why is not None:
            return SentMessage(state=MessageState.HELD, why=why, **said)
        run = await self._manager._start_for_message(task, _query(task, goal))
        if run.status in TERMINAL_RUN_STATUSES:
            # Another run took the task just before: it reads the message.
            return SentMessage(state=MessageState.ARRIVING, **said)
        return SentMessage(state=MessageState.WAKING, run_id=run.run_id, **said)

    async def _why_held(self, task: BackgroundTaskSpec, goal: Goal | None) -> str | None:
        stop = await self._store.get_agent_stop(task.agent_id)
        if stop is not None:
            return stopped(stop)
        if not task.enabled:
            return "the task is not enabled"
        if goal is None or goal.status == GoalStatus.ACTIVE:
            return None
        if goal.status == GoalStatus.WAITING:
            return f"{goal.reason}. To send the work back, use goals.reject"
        return f"the goal is {goal.status.value}. {goal.reason}"

    async def _goal_of(self, task: BackgroundTaskSpec) -> Goal | None:
        goal_id = task.metadata.get(GOAL_KEY)
        return await self._store.get_goal(goal_id) if goal_id else None

    # --- the worker --------------------------------------------------------

    async def look(self) -> None:
        """One turn of the worker loop: wake a sleeping agent that has a message."""
        now = time.monotonic()
        if not self._store_keeps_messages or now < self._next_look:
            return
        self._next_look = now + LOOK_EVERY_SECONDS
        try:
            if now >= self._next_clean_up:
                self._next_clean_up = now + 3600
                await self._store.delete_read_messages(utc_now() - timedelta(days=KEEP_READ_DAYS))
            unread = await self._store.list_messages()
        except NotImplementedError:
            self._store_keeps_messages = False  # a store from before messages
            return
        tasks = {message.task_id for message in unread}
        self._again = {key: value for key, value in self._again.items() if key in tasks}
        for task_id in tasks:
            tries, not_before = self._again.get(task_id, (0, 0.0))
            if now < not_before:
                continue
            try:
                if await self._wake(task_id):
                    # One run is enough. Should it end without reading the
                    # message, the next try waits longer each time.
                    wait = min(_AGAIN_SECONDS * 2**tries, _AGAIN_AT_MOST)
                    self._again[task_id] = (tries + 1, now + wait)
            except Exception as exc:  # noqa: BLE001 - one task never stops the others.
                self._again[task_id] = (tries + 1, now + min(_AGAIN_SECONDS * 2**tries, _AGAIN_AT_MOST))
                logger.warning(f"Could not wake {task_id} for a message: {type(exc).__name__}: {exc}")

    async def _wake(self, task_id: str) -> bool:
        if await self._store.list_active_runs(task_id):
            return False
        waiting = await self._unread(task_id, None)
        if not waiting:
            return False
        task = await self._store.get_task(task_id)
        goal = await self._goal_of(task) if task is not None else None
        if task is None or (goal is not None and goal.status in {GoalStatus.MET, GoalStatus.EXPIRED}):
            for message in waiting:
                await self._store.mark_message_read(message.message_id)
            logger.warning(f"{len(waiting)} messages for {task_id} came too late: its work is over")
            return False
        said = {"message_id": waiting[0].message_id, "task_id": task_id}
        return (await self._deliver(task, goal, said)).state == MessageState.WAKING

    # --- a run -------------------------------------------------------------

    def for_run(self, run: BackgroundRun, agent: Any) -> "RunMessages":
        return RunMessages(self, run, agent)

    async def _unread(self, task_id: str, run_id: str | None) -> list[Message]:
        """The task's messages that no run has read. One that another run took
        and then died is looked up on that run's record."""
        unread = []
        for message in await self._store.list_messages(task_id):
            taken_by = message.taken_by
            if taken_by is not None and taken_by != run_id:
                other = await self._store.get_run(taken_by)
                if other is not None and other.status not in TERMINAL_RUN_STATUSES:
                    continue  # a run beside this one is reading it
                if other is not None and await self._arrived(message, other):
                    await self._read(message)
                    continue
            unread.append(message)
        return unread

    async def _read(self, message: Message) -> None:
        task = await self._store.get_task(message.task_id)
        goal_id = task.metadata.get(GOAL_KEY) if task is not None else None
        if goal_id:
            await self._manager.goals._heard(goal_id, message)
        await self._store.mark_message_read(message.message_id)

    async def _arrived(self, message: Message, run: BackgroundRun) -> bool:
        if _on_its_own(run) and run.status != RunStatus.COMPLETED:
            return await self._fails_every_run(message)  # the next has another conversation
        record = await self._manager._supervisor.checkpoint_of(run)
        return any(item.get("id") == message.message_id for item in (record or {}).get("inbox") or [])

    async def _fails_every_run(self, message: Message) -> bool:
        """Whether a message is what ends the runs that read it, and is given
        up: one failed every later run, 13 in a row. A model that is down does
        that too, so it takes a run that went well without it, between two
        failures with it."""
        failed, without = await self._since(message)
        if not (failed and without):
            return False
        logger.warning(
            f"Message {message.message_id} for {message.task_id} is given up: every run that read it "
            "failed, and one without it completed"
        )
        return True

    async def goes_without(self, message: Message) -> bool:
        """Whether the run that starts now leaves this message to the next."""
        failed, without = await self._since(message)
        every = _FAILED_BEFORE_ONE_WITHOUT + 1
        return not without and failed % every == _FAILED_BEFORE_ONE_WITHOUT

    async def _since(self, message: Message) -> tuple[int, bool]:
        """How many runs in a row failed since a message was sent, up to now,
        and whether one before them went without it and completed."""
        ended = sorted(
            (
                run for run in await self._store.list_runs(message.task_id)
                if run.status in {RunStatus.FAILED, RunStatus.TIMEOUT, RunStatus.COMPLETED}
                and run.started_at is not None and ensure_utc(run.started_at) >= ensure_utc(message.sent_at)
                and run.finished_at is not None
            ),
            key=lambda run: ensure_utc(run.finished_at),
        )
        failed, without = 0, False
        for run in ended:
            if run.status != RunStatus.COMPLETED:
                failed += 1
            elif failed >= _FAILED_BEFORE_ONE_WITHOUT:
                failed, without = 0, True
        return failed, without


class RunMessages:
    """The messages of one run's task, for its step boundaries (core/runs.py)."""

    def __init__(self, messages: Messages, run: BackgroundRun, agent: Any) -> None:
        self._messages = messages
        self._run = run
        self._agent = agent
        self._taken: dict[str, Message] = {}

    async def take(self) -> list[dict[str, Any]]:
        store = self._messages._store
        taken = []
        for message in await self._messages._unread(self._run.task_id, self._run.run_id):
            if (
                _on_its_own(self._run) and message.taken_by != self._run.run_id
                and await self._messages.goes_without(message)
            ):
                continue
            if not message.checked and not is_safe(self._agent, message.text):
                logger.warning(f"Message {message.message_id} was refused by the prompt-injection check")
                await store.mark_message_read(message.message_id)
                continue
            if message.taken_by == self._run.run_id or await store.take_message(
                message.message_id, self._run.run_id, message.taken_by
            ):
                self._taken[message.message_id] = message
                taken.append(
                    {
                        "id": message.message_id,
                        "content": _shown(message),
                        "sender": message.sender,
                        "created_at": message.sent_at.isoformat(),
                    }
                )
        return taken

    async def arrived(self, message_ids: list[str]) -> None:
        if _on_its_own(self._run):
            return  # it has read them once it completed: see ``_arrived``
        for message_id in message_ids:
            await self._messages._read(self._taken.pop(message_id))


def _on_its_own(run: BackgroundRun) -> bool:
    """Whether this run has a conversation that no other run reads
    (``session_policy={"mode": "run"}``)."""
    return run.session_id.endswith(run.run_id)


def is_safe(agent: Any, text: str) -> bool:
    """What the agent's own injection check says of a text it is about to read."""
    guardrail = getattr(agent, "guardrail", None)
    return guardrail is None or guardrail.check(text).is_safe


def _shown(message: Message) -> str:
    return f"Message from {message.sender}:\n{message.text}" if message.sender else message.text


def _query(task: BackgroundTaskSpec, goal: Goal | None) -> str:
    if goal is not None:
        return task.query
    return (
        "Someone sent you a message about this task. It follows: answer it, and do what it asks "
        f"where it fits your task.\n\nYour task, which is not due now: {task.query}"
    )
