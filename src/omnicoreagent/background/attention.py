"""Tell the app when a person is needed.

The news was on the telemetry stream, and every app had to write a listener for
it. ``on_attention`` is one function your app gives the manager. It is called
when a run waits for an approval or a budget, when a goal waits to be accepted
or is over, and when a schedule stopped because of failures or a policy.

Nothing is lost in a crash. A notice is saved before the state it is about, and
deleted once your function returned; whoever delivers it reads the state again,
so a notice about something that never happened is dropped. A process that dies
in between leaves it to be delivered again: once more, never not at all.
"""

from __future__ import annotations

import asyncio
from collections.abc import Callable
from datetime import timedelta
from enum import Enum
import hashlib
import json
from typing import Any

from pydantic import Field

from omnicoreagent.background.goal_models import GOAL_KEY, Goal, GoalStatus
from omnicoreagent.background.models import (
    WAITING_RUN_STATUSES,
    BackgroundRun,
    Notice,
    RunStatus,
    StrictModel,
    utc_now,
)
from omnicoreagent.background.waiting import ASKED_KEY
from omnicoreagent.core.logging import logger
from omnicoreagent.core.own_thread import call_theirs

LOOK_EVERY_SECONDS = 0.5
# Your function's time. The claim on a notice lasts longer, so it isn't
# delivered by a second worker while the first one still waits.
TELL_SECONDS = 30.0
# One that hangs doesn't keep the other notices from you; this many do.
CALLS_THAT_MAY_HANG = 10
# A notice whose state isn't there after this long is about nothing: the
# process died before the state was saved, or somebody has answered since.
NOTHING_AFTER_SECONDS = 60.0
# It is saved just before its state. A look that came in between left it to the
# end of its claim, and a question reached nobody for a minute.
_SOON = (0.05, 0.2, 0.75, 2.0)
# A notice whose save failed is saved again after so many seconds. The database had
# restarted, the first query met the old connection, and the goal was saved by the
# next one: the app never heard that it was met (a long run, 2026-12-30).
_SAVE_AGAIN_AFTER = (0.05, 0.25, 1.0)
# A task's ID can be as long as a store's key, and a notice's key holds it.
_KEY_AT_MOST = 255


class AttentionKind(str, Enum):
    # A run asks whether it may make a tool call.
    APPROVAL = "approval"
    # A run needs more than its budget has left.
    BUDGET = "budget"
    # The agent claims a goal's results; the person who set it says yes or no.
    ACCEPT = "accept"
    # A goal is met, or ran out of time.
    GOAL_OVER = "goal_over"
    # A task's schedule, or a goal, stopped by itself: its runs failed, or the
    # policy is another one. Somebody has to have it go on.
    PAUSED = "paused"
    # An agent learned something, and its test says that it helps. A person says
    # yes or no with ``manager.lessons``.
    LESSON = "lesson"
    # A lesson made real runs worse, and was taken back.
    LESSON_UNDONE = "lesson_undone"


class Attention(StrictModel):
    """What ``on_attention`` is given."""

    # The same each time one thing is told, so an app can leave out a repeat.
    id: str
    kind: AttentionKind
    # One or two sentences to show a person.
    question: str
    agent_id: str
    task_id: str
    run_id: str | None = None
    goal_id: str | None = None
    # Who set the goal, or judges it: the person to tell.
    person: str | None = None
    # For an approval, of each: ``approval_id``, ``tool_name``, ``arguments``,
    # ``expires_at``, the ``reason`` it is asked, and a ``warning`` when an
    # earlier call may already have done it (``earlier_calls`` says which).
    approvals: list[dict[str, Any]] = Field(default_factory=list)
    # For a lesson: its ``name``, ``version``, ``description`` and ``instructions``,
    # and what its test found (``without``, ``with_it``, ``practice_runs``, ``cost_usd``).
    lesson: dict[str, Any] | None = None


class Attendant:
    """Saves notices and delivers them to the app's function."""

    def __init__(self, manager: Any, function: Callable | None) -> None:
        if function is not None and not callable(function):
            raise TypeError("on_attention must be a function")
        self._manager = manager
        self._function = function
        self._delivering: asyncio.Task | None = None
        self._said_so = False

    @property
    def _store(self) -> Any:
        return self._manager.task_store

    # --- what happens ------------------------------------------------------

    async def about_run(self, run: BackgroundRun, status: RunStatus) -> None:
        await self._save(
            Notice(
                key=_key_of(run), agent_id=run.agent_id, task_id=run.task_id,
                run_id=run.run_id, goal_id=run.metadata.get(GOAL_KEY), state=status.value,
            )
        )

    async def about_goal(self, goal: Goal, version: int) -> str | None:
        key = f"goal:{goal.goal_id}:{goal.status.value}:{version}"
        return await self._save(
            Notice(
                key=key, agent_id=goal.agent_id, task_id=goal.task_id, goal_id=goal.goal_id,
                state=goal.status.value,
            )
        )

    async def about_lesson(self, lesson: Any, status: str) -> None:
        await self._save(
            Notice(
                key=f"lesson:{lesson.lesson_id}:{status}", agent_id=lesson.agent_id, task_id="",
                state=f"{lesson.lesson_id}:{status}",
            )
        )

    async def about_pause(self, agent_id: str, task_id: str, reason: str) -> None:
        await self._save(
            Notice(
                key=f"task:{task_id}:{utc_now().isoformat()}", agent_id=agent_id, task_id=task_id,
                state=reason,
            )
        )

    async def never_mind(self, key: str | None) -> None:
        if key is not None:
            await self._store.delete_notice(key)

    async def _save(self, notice: Notice) -> str | None:
        if self._function is None:
            # Beside workers that have one, a server that was started without it
            # met a goal, and the app never heard (a long run, 2026-12-30).
            if not self._said_so:
                self._said_so = True
                logger.warning(
                    f"There is something for a person ({notice.key}), and this process has no "
                    "on_attention, so your app isn't told. Give it to every process that runs "
                    "the manager, or look yourself with list_runs and goals.list. Said once."
                )
            return None
        if len(notice.key) > _KEY_AT_MOST:
            digest = hashlib.sha256(notice.key.encode()).hexdigest()[:32]
            notice.key = f"{notice.key[: _KEY_AT_MOST - 33]}:{digest}"
        for wait in (*_SAVE_AGAIN_AFTER, None):
            try:
                await self._store.save_notice(notice)
                return notice.key
            except Exception as exc:  # noqa: BLE001 - the work goes on without the news.
                if wait is None:
                    logger.warning(f"on_attention won't hear of {notice.key}: {type(exc).__name__}: {exc}")
                    return None
            await asyncio.sleep(wait)
        return None

    # --- the worker --------------------------------------------------------

    def start(self) -> None:
        """Deliver until ``close``. Beside the worker loop, which waits for the
        run it executes: an hour-long run would hold up the news for an hour,
        and a function that hangs would hold up the agents."""
        if self._function is not None and self._delivering is None:
            self._delivering = asyncio.create_task(self._keep_delivering())

    async def close(self) -> None:
        if self._delivering is not None:
            self._delivering.cancel()
            await asyncio.gather(self._delivering, return_exceptions=True)
            self._delivering = None

    async def _keep_delivering(self) -> None:
        while True:
            await self.deliver()
            await asyncio.sleep(LOOK_EVERY_SECONDS)

    async def deliver(self) -> int:
        """Tell everything that is due; returns how many."""
        told = 0
        try:
            while (notice := await self._store.claim_notice()) is not None:
                try:
                    told += await self._tell(notice)
                except Exception as exc:  # noqa: BLE001 - it is tried again when its claim ends.
                    logger.warning(
                        f"on_attention failed for {notice.key} (try {notice.tries}): "
                        f"{type(exc).__name__}: {exc}"
                    )
        except Exception as exc:  # noqa: BLE001 - the next look tries again.
            logger.warning(f"Reading the notices failed: {type(exc).__name__}: {exc}")
        return told

    async def _tell(self, notice: Notice) -> bool:
        item = await self._now(notice)
        old = utc_now() - notice.created_at > timedelta(seconds=NOTHING_AFTER_SECONDS)
        for seconds in () if old else _SOON:
            if item is not None:
                break
            await asyncio.sleep(seconds)
            item = await self._now(notice)
        if item is None:
            if old:
                await self._store.delete_notice(notice.key)
            return False
        function = self._function
        await call_theirs(function, item, seconds=TELL_SECONDS, may_hang=CALLS_THAT_MAY_HANG)
        await self._store.delete_notice(notice.key)
        return True

    async def _now(self, notice: Notice) -> Attention | None:
        """The notice in words, from the state as it is now. None: that state is
        not there, not yet or not any more."""
        said: dict[str, Any] = {
            "id": notice.key, "agent_id": notice.agent_id, "task_id": notice.task_id,
            "run_id": notice.run_id, "goal_id": notice.goal_id,
        }
        goal = await self._store.get_goal(notice.goal_id) if notice.goal_id else None
        if goal is not None:
            said["person"] = goal.judge
        if notice.run_id is not None:
            return await self._about_a_run(notice, said)
        if notice.goal_id is not None:
            if goal is None or goal.status.value != notice.state:
                return None
            if goal.status == GoalStatus.WAITING:
                claims = "; ".join(
                    str(item.evidence) if item.text == goal.outcome else f"{item.text}: {item.evidence}"
                    for item in goal.left
                )
                return Attention(
                    kind=AttentionKind.ACCEPT, question=f"Is this done? {goal.outcome}. {claims}", **said
                )
            if goal.status == GoalStatus.STOPPED:
                return Attention(
                    kind=AttentionKind.PAUSED,
                    question=f"The goal \"{goal.outcome}\" is stopped until somebody resumes it. {goal.reason}",
                    **said,
                )
            ended = "is met" if goal.met else f"ended without being met. {goal.reason}"
            return Attention(
                kind=AttentionKind.GOAL_OVER, question=f"The goal \"{goal.outcome}\" {ended}", **said
            )
        if notice.key.startswith("lesson:"):
            return await self._about_a_lesson(notice, said)
        state = await self._store.get_schedule_state(notice.task_id)
        if state is None or not state.paused or state.paused_reason != notice.state:
            return None
        what, task = f"Task {notice.task_id}", await self._store.get_task(notice.task_id)
        goal_id = task.metadata.get(GOAL_KEY) if task is not None else None
        goal = await self._store.get_goal(goal_id) if goal_id else None
        if goal is not None:
            what = f"The goal \"{goal.outcome}\""
            said.update(goal_id=goal_id, person=goal.judge)
        return Attention(
            kind=AttentionKind.PAUSED, question=f"{what} is paused. {notice.state}", **said
        )

    async def _about_a_lesson(self, notice: Notice, said: dict[str, Any]) -> Attention | None:
        lesson_id, _, status = notice.state.partition(":")
        book = await self._store.get_lessons(notice.agent_id)
        lesson = next((item for item in book.lessons if item.lesson_id == lesson_id), None) if book else None
        if lesson is None or lesson.status.value != status:
            return None
        said["lesson"] = lesson.model_dump(
            mode="json",
            include={"name", "version", "description", "instructions", "without", "with_it", "practice_runs", "cost_usd"},
        )
        if status == "waiting":
            question = f"May {lesson.agent_id} keep this lesson? {lesson.instructions} ({lesson.why})"
            return Attention(kind=AttentionKind.LESSON, question=question, **said)
        question = f"{lesson.agent_id} no longer uses its lesson {lesson.name}. {lesson.reason}"
        return Attention(kind=AttentionKind.LESSON_UNDONE, question=question, **said)

    async def _about_a_run(self, notice: Notice, said: dict[str, Any]) -> Attention | None:
        run = await self._store.get_run(notice.run_id)
        if (
            run is None
            or run.status not in WAITING_RUN_STATUSES
            or notice.key != _key_of(run)
        ):
            return None
        if run.status == RunStatus.AWAITING_BUDGET:
            question = f"{run.agent_id} ran out of budget. {run.result_preview}. Give it more?"
            return Attention(kind=AttentionKind.BUDGET, question=question, **said)
        approvals = await self._pending(run)
        if approvals == []:
            return None  # somebody was quicker: it is answered, and goes on soon
        calls = ", ".join(
            f"{item['tool_name']} {json.dumps(item['arguments'], ensure_ascii=False)}" for item in approvals or []
        )
        # That it may have happened already is what a person has to know most: a
        # reviewer said yes to a question that left it out, and the email went
        # twice (2026-12-29).
        warnings = dict.fromkeys(item["warning"] for item in approvals or [] if item["warning"])
        question = ". ".join([f"May {run.agent_id} do this? {calls or run.result_preview}", *warnings])
        return Attention(kind=AttentionKind.APPROVAL, question=question, approvals=approvals or [], **said)

    async def _pending(self, run: BackgroundRun) -> list[dict[str, Any]] | None:
        """What its record still asks. None: there is no record to read."""
        try:
            record = await self._manager._supervisor.checkpoint_of(run)
        except Exception as exc:  # noqa: BLE001 - say less rather than nothing.
            logger.warning(f"Could not read run {run.run_id}: {type(exc).__name__}: {exc}")
            record = None
        if record is None:
            return None
        return [
            {
                key: item.get(key)
                for key in (
                    "approval_id", "tool_name", "arguments", "expires_at",
                    "reason", "warning", "earlier_calls",
                )
            }
            for item in record.get("approvals") or []
            if item.get("status") == "pending"
        ]


def _key_of(run: BackgroundRun) -> str:
    """One for each question of a run. A client's resume can bring it to its
    next one within the same attempt."""
    asked = run.metadata.get(ASKED_KEY)
    which = hashlib.sha256(" ".join(sorted(asked)).encode()).hexdigest()[:16] if asked else run.attempt
    return f"run:{run.run_id}:{which}"
