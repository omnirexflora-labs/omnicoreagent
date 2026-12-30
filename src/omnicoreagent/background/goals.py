"""Goals: work that lasts longer than one run, judged by its outcome.

A background task is a question and a schedule, so every run starts from the
same question and nothing says when the work is over. A goal is a record: the
outcome, the results that prove it, the evidence so far, an end date and a
budget. Each run is shown the record, works on what is left, and writes down
what it found. By wake-up 240 of a test agent (2026-12-29) one that carried its
conversation instead sent about 102,000 tokens with every model call; with a
short window and a record, about 2,150.

Everything goes through ``manager.goals``, whoever sets the goal: your code, a
person (``created_by=``), or the agent. Who decides that a result is met is
settled when the goal is set: the function its ``check`` names, or, without
one, whoever set the goal. Never the agent that works on it: judging itself, it
could call an easy version of the work done.
"""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable
from dataclasses import asdict
from datetime import datetime, time as time_of_day, timedelta, timezone
from functools import partial
import hashlib
import inspect
import random
import re
import time
from typing import Any

from omnicoreagent.background.errors import (
    AgentNotFoundError,
    GoalAlreadyExistsError,
    GoalClosedError,
    GoalConflictError,
    GoalNotDeletedError,
    GoalNotFoundError,
    NotYourGoalError,
)
from omnicoreagent.background.agent_goals import AgentGoals, AgentGoalTools, answers_to
from omnicoreagent.background.between_runs import REMEMBER_KEY, with_answers
from omnicoreagent.background.failures import PAUSE_KEY, check_pause_after
from omnicoreagent.background.goal_models import (
    ANSWERS_KEPT,
    CHANGES_KEPT,
    DEVELOPER,
    GOAL_KEY,
    NOTES_KEPT,
    OPEN_GOAL_STATUSES,
    TOLD_CHARACTERS,
    TOLD_KEPT,
    Goal,
    GoalMessage,
    GoalNote,
    GoalResult,
    GoalStatus,
    LEFT_OUT,
    LostCallAnswer,
    ResultState,
)
from omnicoreagent.background.models import (
    WAITING_RUN_STATUSES,
    BackgroundRun,
    BackgroundTaskSpec,
    Message,
    RunStatus,
    ScheduleSpec,
    ScheduleType,
    ensure_utc,
    utc_now,
)
from omnicoreagent.background.messages import is_safe
from omnicoreagent.background.stops import stopped
from omnicoreagent.core.budgets import WINDOWS, budget_key
from omnicoreagent.core.logging import logger
from omnicoreagent.core.own_thread import call_theirs
from omnicoreagent.core.runs import RunStateUnsupported, answers_on, is_known_done
from omnicoreagent.core.sessions import SessionBusyError
from omnicoreagent.core.tools.local_tools_registry import Tool
from omnicoreagent.governance.errors import PolicyDeniedError
from omnicoreagent.governance.snapshots import require_current_policy_snapshot

# How often a worker looks for goals whose end date passed, or to wake early.
LOOK_EVERY_SECONDS = 5.0
# A goal whose task is missing this long after it was set gets one from a worker.
MAKE_TASK_AFTER_SECONDS = 10.0
# A goal whose check isn't here is looked at again this much later.
LOOK_AGAIN_SECONDS = 5.0
# How long its run is in the queue before this process says that nobody takes it.
NOBODY_AFTER_SECONDS = 60.0
CHECK_SECONDS = 30.0
# Messages of the goal's conversation that a run is shown. The record carries
# what matters, so the conversation need not.
HISTORY_MESSAGES = 12
# Every wake-up is shown the latest notes: so many of them at least, and more
# while they are short. The conversation repeats them for a few wake-ups, so not
# many more. The others are a call of ``goal_status`` away.
_NOTES_SHOWN = 10
_NOTES_SHOWN_CHARACTERS = 1_500
_SAVE_RETRIES = 20
# What the app is told of a goal (background/attention.py).
_NEWS = {GoalStatus.WAITING, GoalStatus.MET, GoalStatus.EXPIRED}
_AT = "%Y-%m-%d %H:%M UTC"
# Further than that, dates don't add up any more.
_LONGEST_DAYS = 100_000
_EVERY = re.compile(r"^\s*(\d+)\s*([smhdw])\s*$")
_SECONDS = {"s": 1, "m": 60, "h": 3600, "d": 86400, "w": 604800}


class _AsItIs:
    def __repr__(self) -> str:
        return "unchanged"


_UNSET: Any = _AsItIs()


class Goals:
    """Set goals, see what is done and what is left, and settle results.

    ``by`` names who is asking. Without it, your own code is, and it may do
    anything. With it, that person has to be the one the goal answers to. The
    name is taken as given: checking who a caller really is belongs to your app.
    """

    def __init__(self, manager: Any) -> None:
        self._manager = manager
        self._checks: dict[str, Callable] = {}
        # Which agents may set goals, and with what limits.
        self._creators: dict[str, AgentGoals] = {}
        self._creating = asyncio.Lock()
        self._next_look = 0.0
        # Goals whose check this process doesn't have, and when that was looked up.
        self.left_to_others: dict[str, float] = {}
        self._store_keeps_goals = True

    @property
    def _store(self) -> Any:
        return self._manager.task_store

    # --- your code ---------------------------------------------------------

    def check(self, function: Callable | None = None, *, name: str | None = None) -> Callable:
        """Register a function that decides whether a result is met, under its
        own name or ``name``. It takes nothing, or the goal, may be async, and
        returns True or False, a number for a result with a ``target``, or None
        when it cannot tell. Functions are not saved: register it each time
        your program starts, in every process that runs the manager."""

        def register(decided_by: Callable) -> Callable:
            if not callable(decided_by):
                raise TypeError("a goal's check must be a function")
            self._checks[name or decided_by.__name__] = decided_by
            self.left_to_others.clear()
            return decided_by

        return register if function is None else register(function)

    async def create(
        self,
        goal_id: str | None = None,
        *,
        outcome: str,
        results: list[GoalResult | dict[str, Any] | str] | None = None,
        agent_id: str | None = None,
        created_by: str | None = None,
        ends_at: datetime | str | None = None,
        check_every: str | int | timedelta = "1d",
        shortest_gap: str | int | timedelta = "5m",
        budget: list[dict[str, Any]] | None = None,
        timeout_seconds: int | None = None,
        pause_after_failures: int | None = 3,
    ) -> Goal:
        """Set a goal, and wake the agent to start on it.

        ``outcome`` says what is true once the goal is met. ``results`` are the
        things that prove it, each a sentence or a ``GoalResult``; without any,
        the outcome is the only one. ``created_by`` is the person who set it
        and judges what no check can; without it, your code does.
        ``check_every`` ("6h", "1d", or seconds) is how often the agent wakes,
        and ``shortest_gap`` the soonest it can ask to be woken in between.
        ``budget`` takes the limits of governance budgets, spent by all the
        goal's runs together. After ``pause_after_failures`` runs in a row
        failed, the goal is stopped and says why; None never stops it."""
        check_pause_after(pause_after_failures)
        goal = Goal(
            **({"goal_id": goal_id} if goal_id else {}),
            agent_id=agent_id or await self._only_agent(),
            outcome=outcome,
            results=[_result(item) for item in results or []],
            created_by=created_by or DEVELOPER,
            created_by_type="person" if created_by and created_by != DEVELOPER else "developer",
            ends_at=_end(ends_at),
            check_every_seconds=seconds_of(check_every, "check_every"),
            shortest_gap_seconds=seconds_of(shortest_gap, "shortest_gap"),
            budget=_limits(budget),
            timeout_seconds=timeout_seconds,
            pause_after_failures=pause_after_failures,
        )
        if goal.created_by == goal.agent_id:
            raise ValueError(f"created_by is the person who sets the goal, and {goal.agent_id} is its agent")
        return await self._start(goal)

    async def get(self, goal_id: str) -> Goal:
        """The goal as it stands: ``status``, ``done``, ``left``, ``notes``. When
        an active goal can't go on for now, ``reason`` says what it waits for."""
        goal = await self._saved(goal_id)
        await self._say_what_holds_it([goal])
        return goal

    async def _saved(self, goal_id: str) -> Goal:
        goal = await self._store.get_goal(goal_id)
        if goal is None or goal.forgotten:
            raise GoalNotFoundError(f"Goal not found: {goal_id}")
        return goal

    async def _say_what_holds_it(self, goals: list[Goal]) -> None:
        """An active goal that waited a day for an answer read as if all was well."""
        active = [goal for goal in goals if goal.status == GoalStatus.ACTIVE]
        if not active:
            return
        waiting = {run.task_id: run for run in await self._store.list_waiting_runs()}
        stops = {
            agent_id: await self._store.get_agent_stop(agent_id)
            for agent_id in {goal.agent_id for goal in active}
        }
        for goal in active:
            stop, run = stops[goal.agent_id], waiting.get(goal.task_id)
            if stop is not None:
                goal.reason = stopped(stop)
            elif run is not None:
                goal.reason = run.result_preview
            else:
                state = await self._store.get_schedule_state(goal.task_id)
                if state is not None and state.paused and not _rested(state):
                    goal.reason = state.paused_reason or "Its schedule is paused"
                elif not self._can_check(goal) and await self._nobody_takes(goal.task_id):
                    missing = ", ".join(self._missing_checks(goal))
                    goal.reason = f"Its run waits for a worker that has its check: {missing}"

    def _missing_checks(self, goal: Goal) -> list[str]:
        return sorted({i.check for i in goal.results if i.check and i.check not in self._checks})

    async def _nobody_takes(self, task_id: str) -> bool:
        """A program that was started again without registering a goal's check
        left the goal asleep, and nothing said so (2026-12-29)."""
        since = utc_now() - timedelta(seconds=NOBODY_AFTER_SECONDS)
        return any(
            run.status == RunStatus.QUEUED and run.queued_at is not None and ensure_utc(run.queued_at) < since
            for run in await self._store.list_active_runs(task_id)
        )

    async def list(
        self, *, agent_id: str | None = None, status: GoalStatus | str | None = None
    ) -> list[Goal]:
        """Every goal, one agent's, or the ones with one status."""
        statuses = None if status is None else {GoalStatus(status)}
        found = await self._store.list_goals(agent_id=agent_id, statuses=statuses)
        goals = [goal for goal in found if not goal.forgotten]
        await self._say_what_holds_it(goals)
        return goals

    async def accept(
        self, goal_id: str, result_id: str | None = None, *, by: str | None = None
    ) -> Goal:
        """Say that a result is met. Without ``result_id``, everything the
        agent has claimed. The goal is met once every result is."""

        def settle(goal: Goal) -> None:
            _may_judge(goal, by)
            chosen = (
                [goal.result(result_id)]
                if result_id is not None
                else [item for item in goal.results if item.state == ResultState.CLAIMED]
            )
            if not chosen:
                raise ValueError(f"Nothing to accept: the agent has claimed no result of {goal_id}")
            for item in chosen:
                _has_no_check(item)
                item.state, item.met_by, item.sent_back = ResultState.MET, by or DEVELOPER, None

        return await self._change(goal_id, settle)

    async def reject(
        self, goal_id: str, result_id: str, note: str, *, by: str | None = None
    ) -> Goal:
        """Send a result back with a ``note`` that says why, and wake the agent
        to go on."""
        if not note or not note.strip():
            raise ValueError("say why in note: the agent works from it")

        def send_back(goal: Goal) -> None:
            _may_judge(goal, by)
            item = goal.result(result_id)
            _has_no_check(item)
            item.state, item.met_by, item.sent_back = ResultState.OPEN, None, note.strip()
            goal.wake_soon = True

        return await self._change(goal_id, send_back)

    async def change(
        self,
        goal_id: str,
        *,
        outcome: str = _UNSET,
        results: list[GoalResult | dict[str, Any] | str] = _UNSET,
        ends_at: datetime | str | None = _UNSET,
        check_every: str | int | timedelta = _UNSET,
        shortest_gap: str | int | timedelta = _UNSET,
        budget: list[dict[str, Any]] | None = _UNSET,
        by: str | None = None,
    ) -> Goal:
        """Change a goal. What it was stays in ``goal.changes``. A result whose
        text, target and check stay the same keeps its progress. The agent has
        no way to do this: stuck, it could lower the bar."""

        def edit(goal: Goal) -> None:
            _may_judge(goal, by)
            before = {
                "at": utc_now().isoformat(),
                "by": by or DEVELOPER,
                "outcome": goal.outcome,
                "results": [
                    item.model_dump(mode="json", include={"id", "text", "target", "check"})
                    for item in goal.results
                ],
                "ends_at": goal.ends_at.isoformat() if goal.ends_at else None,
                "check_every_seconds": goal.check_every_seconds,
                "shortest_gap_seconds": goal.shortest_gap_seconds,
                "budget": goal.budget,
            }
            if outcome is not _UNSET:
                goal.outcome = outcome
            if results is not _UNSET:
                goal.results = _keep_progress(goal.results, [_result(item) for item in results])
                self._know_the_checks(goal)
            if ends_at is not _UNSET:
                goal.ends_at = _end(ends_at)
            if check_every is not _UNSET:
                goal.check_every_seconds = seconds_of(check_every, "check_every")
            if shortest_gap is not _UNSET:
                goal.shortest_gap_seconds = seconds_of(shortest_gap, "shortest_gap")
            if budget is not _UNSET:
                goal.budget = _limits(budget)
            Goal.model_validate(goal.model_dump())
            goal.changes = [*goal.changes, before][-CHANGES_KEPT:]
            goal.status, goal.wake_soon = GoalStatus.ACTIVE, True

        current = await self._saved(goal_id)
        _may_judge(current, by)
        if current.status in {*OPEN_GOAL_STATUSES, GoalStatus.EXPIRED}:
            await self._bind(current)
        goal = await self._change(goal_id, edit, when={*OPEN_GOAL_STATUSES, GoalStatus.EXPIRED})
        if goal.status == GoalStatus.ACTIVE:
            # A new schedule starts counting again, so the wake-up is asked for
            # after it. A run under way asks for its own when it ends.
            await self._manager.update_task(goal.task_id, {"schedule": _schedule(goal)})
            if not await self._store.list_active_runs(goal.task_id):
                await self._due(goal.task_id, utc_now())
        return goal

    async def settle_call(
        self, goal_id: str, call_id: str, *, happened: bool, by: str | None = None
    ) -> Goal:
        """Say what came of a call in ``goal.lost`` (its ``tool_call_id``), once
        you have found out. This is how a no is taken back.

        ``happened=False``: it is forgotten, and the agent is woken and may make
        it. ``happened=True``: the same call is never made again, and nobody has
        to say so twice. A run in progress goes on with what it was told; the
        next one knows."""

        def note(goal: Goal) -> None:
            _may_judge(goal, by)
            known = [call["tool_call_id"] for call in goal.lost]
            if call_id not in known:
                raise LookupError(
                    f"Goal {goal_id} has no lost call {call_id!r}; it has {', '.join(known) or 'none'}"
                )
            answer = LostCallAnswer(tool_call_id=call_id, happened=happened, by=by or DEVELOPER)
            others = [item for item in goal.settled_calls if item.tool_call_id != call_id]
            goal.settled_calls = [*others, answer][-ANSWERS_KEPT:]
            goal.lost = [
                call for call in with_answers(goal.lost, [answer]) if call.get("happened") is not False
            ]
            goal.wake_soon = goal.wake_soon or not happened

        return await self._change(goal_id, note, when=set(GoalStatus))

    async def stop(
        self,
        goal_id: str,
        *,
        by: str | None = None,
        reason: str | None = None,
        wait_seconds: float = 10.0,
    ) -> Goal:
        """Stop a goal, and every goal the agent set under it. The stop is saved
        first, so a restart starts nothing of it again, and only ``resume``
        undoes it. The agent has no tool for that.

        A stop can't call back what already left: ``goal.lost`` lists the calls
        whose outcome nobody knows. It waits up to ``wait_seconds`` for a run in
        progress to end."""
        why = f"Stopped by {by or DEVELOPER}" + (f": {reason}" if reason else "")
        return await self._stop(goal_id, by, why, wait_seconds)

    async def _stop(
        self,
        goal_id: str,
        by: str | None,
        why: str,
        wait_seconds: float = 10.0,
        *,
        tell: bool = False,
    ) -> Goal:
        def end(goal: Goal) -> None:
            _may_judge(goal, by)
            if goal.status == GoalStatus.STOPPED and goal.stopped_with is None:
                return  # stopped already: this finishes what a crash cut short
            goal.status, goal.stopped_with = GoalStatus.STOPPED, None
            goal.reason = why
            goal.closed_at = utc_now()

        await self._change(
            goal_id, end, when={*OPEN_GOAL_STATUSES, GoalStatus.STOPPED}, tell=tell
        )
        everything = [goal_id, *await self._stop_below(goal_id, "The goal above it was stopped")]
        runs = [
            run
            for stopped in everything
            for run in await self._store.list_active_runs(f"goal.{stopped}")
        ]
        await self._manager._supervisor.cancel_all(runs, wait_seconds)
        for run in runs:
            # The worker does this too, just after the run ends.
            await self._manager._supervisor.close_goal_run(run.run_id)
        return await self.get(goal_id)

    async def resume(self, goal_id: str, *, by: str | None = None) -> Goal:
        """Let a stopped goal go on, with the goals its stop stopped."""
        above = (await self._saved(goal_id)).parent_goal_id
        parent = await self._store.get_goal(above) if above else None
        if parent is not None and not parent.is_open:
            raise GoalClosedError(
                f"Goal {goal_id} is under {above}, which is {parent.status.value}: "
                "resume that one, or set a new goal"
            )

        def go_on(goal: Goal) -> None:
            _may_judge(goal, by)
            goal.status, goal.stopped_with, goal.wake_soon = GoalStatus.ACTIVE, None, True

        def go_on_with_it(goal: Goal) -> None:
            goal.status, goal.stopped_with, goal.wake_soon = GoalStatus.ACTIVE, None, True

        # Stopped with this one, or, when it is open, left behind by a resume
        # that did not finish.
        below = [
            goal for goal in await self._store.list_goals(statuses={GoalStatus.STOPPED})
            if goal.stopped_with == goal_id
        ]
        goal = await self._saved(goal_id)
        _may_judge(goal, by)
        unfinished = goal.status == GoalStatus.ACTIVE and (below or await self._held_by_policy(goal))
        if not unfinished and goal.status != GoalStatus.STOPPED:
            raise GoalClosedError(f"Goal {goal_id} is {goal.status.value}: nothing to resume")
        await self._bind(goal)
        await self._manager._count_failures_from_now(goal.task_id)
        if unfinished:
            await self._due(goal.task_id, utc_now())
        else:
            goal = await self._change(goal_id, go_on, when={GoalStatus.STOPPED})
        for item in below:
            await self._bind(item)
            await self._manager._count_failures_from_now(item.task_id)
            await self._change(item.goal_id, go_on_with_it, when={GoalStatus.STOPPED})
        return goal

    async def _held_by_policy(self, goal: Goal) -> bool:
        """Whether its schedule was paused because the policy is another one."""
        state = await self._store.get_schedule_state(goal.task_id)
        return state is not None and state.paused and "policy snapshot" in (state.paused_reason or "")

    async def _bind(self, goal: Goal) -> None:
        """Bring the goal's task under the policy in force now. A program binds
        its tasks again when it registers them at each start; a goal is set
        once, so whoever has it go on, or changes it, does that here."""
        task = await self._store.get_task(goal.task_id)
        if self._manager.governance_engine is None or task is None:
            return
        try:
            require_current_policy_snapshot(
                task.metadata, self._manager.governance_engine, surface=goal.task_id, required=True
            )
            return
        except PolicyDeniedError:
            pass
        # Its own runs from before can't go on under this policy either.
        for run in await self._store.list_active_runs(goal.task_id):
            if run.status in {RunStatus.QUEUED, *WAITING_RUN_STATUSES}:
                # One that a worker takes just now ends there.
                await self._manager._supervisor.cancel_all([run])
        await self._manager.register_task(task, replace=True)

    async def check_now(self, goal_id: str) -> Goal:
        """Run the goal's checks now, and settle what they say. A worker does
        this before each of the goal's runs and after it."""
        goal = await self._saved(goal_id)
        if not goal.is_open:
            return goal
        said = {
            (item.id, item.check): await self._ask(item, goal)
            for item in goal.results
            if item.check
        }

        def settle(goal: Goal) -> None:
            for item in goal.results:
                met, value = said.get((item.id, item.check)) or (None, None)
                if met is None:
                    continue
                item.value = value if value is not None else item.value
                item.state = ResultState.MET if met else ResultState.OPEN
                item.met_by = item.check if met else None

        return await self._change(goal_id, settle)

    async def delete(self, goal_id: str, *, by: str | None = None) -> None:
        """Delete a goal for good, with every goal under it: its record, its
        runs, its messages, its conversation and what it has spent. An open one
        is stopped first. Call it where its agent is registered, which has the
        conversation.

        One that the agent set in a task or for another goal, and that was
        stopped, leaves a fingerprint of its outcome, no text: without it, the
        agent's next run set the same goal again."""
        await self._delete(goal_id, by, leave_a_mark=True)

    async def _delete(self, goal_id: str, by: str | None, *, leave_a_mark: bool) -> None:
        goal = await self._saved(goal_id)
        _may_judge(goal, by)
        # Goals under a goal are its own agent's.
        agent = self._manager._agents.get(goal.agent_id)
        if agent is None:
            raise GoalNotDeletedError(
                f"{goal.agent_id} is not registered in this process, and has the goal's conversation", [goal_id]
            )
        for item in await self._with_those_under(goal):
            await self._manager._may_delete_task(item.task_id)
        if goal.is_open:
            await self._stop(goal_id, by, "Deleted")
        family = await self._with_those_under(goal)
        supervisor = self._manager._supervisor
        for item in family:
            # One that is over may still have its last run at work.
            await supervisor.cancel_all(await self._store.list_active_runs(item.task_id), 10.0)
        # The record last, so that a deletion that did not finish can be finished.
        for item in reversed(family):
            delete_session = getattr(agent, "delete_session", None)
            if delete_session is not None:
                try:
                    await delete_session(f"goal:{item.goal_id}")
                except SessionBusyError:
                    raise GoalNotDeletedError(
                        f"Goal {item.goal_id} still has a run in progress. Delete it again once that is over",
                        [goal_id],
                    ) from None
            await _forget_spending(agent, item.goal_id)
            offloader = getattr(getattr(agent, "agent", None), "tool_offloader", None)
            if offloader is not None and offloader.config.retention_days is not None:
                await asyncio.to_thread(offloader.let_go_of, f"goal:{item.goal_id}")
            await self._store.delete_messages(item.task_id)
            for run in await self._store.list_runs(item.task_id):
                await asyncio.to_thread(self._manager._workspace_io.delete_own_files, run)
                self._manager._event_log.forget(run.run_id)
            await self._store.delete_runs_for_task(item.task_id)
            await self._store.delete_task(item.task_id)
            if leave_a_mark and _was_stopped_by_others(item) and not (item.origin or "").startswith("session:"):
                # In a conversation, whoever talks to the agent can ask for it again.
                await self._leave_a_mark(item)
            for mark in await self._store.list_goals(agent_id=item.agent_id, statuses={GoalStatus.STOPPED}):
                if mark.forgotten and mark.origin == f"goal:{item.goal_id}":
                    await self._store.delete_goal(mark.goal_id)
            await self._store.delete_goal(item.goal_id)

    async def sessions_over_before(self, agent_id: str, moment: datetime) -> list[str]:
        """The sessions of an agent's goals that ended before then: what their
        work saved may go."""
        return [
            f"goal:{goal.goal_id}"
            for goal in await self._store.list_goals(agent_id=agent_id)
            if not goal.is_open and goal.closed_at is not None and ensure_utc(goal.closed_at) < moment
        ]

    async def _leave_a_mark(self, goal: Goal) -> None:
        outcome = _fingerprint(goal.outcome)
        which = hashlib.sha256(f"{goal.agent_id}|{goal.origin}|{outcome}".encode()).hexdigest()[:32]
        mark = Goal(
            goal_id=f"forgotten_{which}", agent_id=goal.agent_id, outcome=outcome, created_by=goal.agent_id,
            created_by_type="agent", origin=goal.origin, status=GoalStatus.STOPPED, closed_at=utc_now(),
            reason="Stopped, and deleted since", forgotten=True,
        )
        try:
            await self._store.save_goal(mark, None)
        except GoalConflictError:
            pass  # it was deleted before as well

    async def _with_those_under(self, goal: Goal) -> list[Goal]:
        family, last = [goal], 0
        while last < len(family):
            family += await self._store.list_goals(parent_goal_id=family[last].goal_id)
            last += 1
        return family

    async def delete_all(self, user_id: str) -> int:
        """Delete every goal that a person set or judges, for somebody who asks
        to be forgotten (``agent.delete_sessions`` does their conversations).
        Returns how many. One that can't be deleted never keeps the others:
        every open one is stopped first, and ``GoalNotDeletedError`` names what
        is left."""
        theirs = [
            goal for goal in await self._store.list_goals()
            if (goal.created_by_type == "person" and goal.created_by == user_id)
            or (goal.judge == user_id and user_id != DEVELOPER)
        ]
        for goal in theirs:
            try:
                if goal.is_open:
                    await self._stop(goal.goal_id, None, "Deleted", wait_seconds=0)
            except Exception as exc:  # noqa: BLE001 - the deletion below says what is left.
                logger.warning(f"Goal {goal.goal_id} was not stopped: {type(exc).__name__}: {exc}")
        deleted, left = 0, {}
        for goal in theirs:
            if await self._store.get_goal(goal.goal_id) is None:
                continue  # gone with the one above it
            try:
                await self._delete(goal.goal_id, None, leave_a_mark=False)
                deleted += 1
            except Exception as exc:  # noqa: BLE001 - told at the end, all of them.
                left[goal.goal_id] = str(exc)
        if left:
            why = "; ".join(f"{goal_id}: {reason}" for goal_id, reason in left.items())
            raise GoalNotDeletedError(
                f"{deleted} goals of {user_id} are deleted and {len(left)} are not. {why}", list(left), deleted
            )
        return deleted

    # --- the agent ---------------------------------------------------------

    async def _heard(self, goal_id: str, message: Message) -> None:
        """A run has read a message: every later run is shown it too."""

        def keep(goal: Goal) -> None:
            if any(item.message_id == message.message_id for item in goal.told):
                return
            text = message.text.strip()
            text = text if len(text) <= TOLD_CHARACTERS else text[: TOLD_CHARACTERS - 3] + "..."
            told = GoalMessage(
                message_id=message.message_id, at=message.sent_at, sender=message.sender, text=text
            )
            goal.told = [*goal.told, told][-TOLD_KEPT:]

        await self._change(goal_id, keep, when=set(GoalStatus))

    async def note_progress(
        self,
        goal_id: str,
        text: str,
        *,
        result_id: str | None = None,
        value: float | None = None,
        done: bool = False,
        run_id: str | None = None,
    ) -> Goal:
        """What the agent's ``note_progress`` tool does: keep a note, and claim
        a result when it says ``done``. A claim settles nothing by itself."""
        if not text or not text.strip():
            raise ValueError("say what was found or done")

        def record(goal: Goal) -> None:
            item = (
                goal.result(result_id)
                if result_id is not None
                else goal.results[0]
                if len(goal.results) == 1
                else None
            )
            if item is None and (done or value is not None):
                known = ", ".join(str(result.id) for result in goal.results)
                raise ValueError(f"say which result this is about: {known}")
            note = GoalNote(run_id=run_id, result_id=item.id if item else None, text=text.strip())
            last = goal.notes[-1] if goal.notes else None
            if last is None or (last.run_id, last.result_id, last.text) != (
                note.run_id, note.result_id, note.text,
            ):
                goal.notes = [*goal.notes, note][-NOTES_KEPT:]
            if item is None or item.met:
                return
            if value is not None and not item.check:
                item.value = value
            reached = item.target is not None and value is not None and value >= item.target
            if done or reached:
                item.evidence = note.text
                if not item.check:
                    item.state, item.sent_back = ResultState.CLAIMED, None

        return await self._change(goal_id, record)

    async def set_next_wakeup(self, goal_id: str, when: str, why: str) -> Goal:
        """What the agent's ``set_next_wakeup`` tool does. A goal has one next
        wake-up, so asking again moves it. The regular checks go on: an agent
        that forgets to ask is still woken."""
        if not why or not why.strip():
            raise ValueError("say why: the run that it wakes is told")

        def ask(goal: Goal) -> None:
            now = utc_now()
            at = _moment(when, now)
            if at <= now:
                raise ValueError(f"{at.strftime(_AT)} has passed; it is {now.strftime(_AT)}")
            if goal.ends_at is not None and at >= goal.ends_at:
                raise ValueError(f"your goal ends at {goal.ends_at.strftime(_AT)}: pick a time before that")
            goal.next_wakeup = max(at, now + timedelta(seconds=goal.shortest_gap_seconds))
            goal.wakeup_reason = why.strip()

        return await self._change(goal_id, ask)

    # --- goals the agent sets ------------------------------------------------

    def _let_create(self, agent_id: str, agent: Any, limits: AgentGoals | bool) -> None:
        """Let an agent set goals, or no longer. Your code calls it through
        ``register_agent(creates_goals=)``."""
        if limits is False:
            self._creators.pop(agent_id, None)
            agent._conversation_tools = None
            return
        self._creators[agent_id] = AgentGoals() if limits is True else limits

        def in_a_conversation(session_id: str) -> list[Tool]:
            return AgentGoalTools(self, agent_id, f"session:{session_id}").tools(_tool)

        agent._conversation_tools = in_a_conversation

    def _tools_for_run(self, run: BackgroundRun, goal: Goal | None = None) -> list[Tool]:
        """The goal tools of a background run: its goal's own, and the ones to
        set more, if its agent may."""
        agent = self._manager._agents.get(run.agent_id)
        tools = [] if goal is None else goal_tools(self, goal, run.run_id, partial(is_safe, agent))
        if run.agent_id in self._creators:
            origin = f"task:{run.task_id}" if goal is None else goal.origin or f"goal:{goal.goal_id}"
            tools += AgentGoalTools(
                self, run.agent_id, origin, above=goal, in_background=True
            ).tools(_tool)
        return tools

    async def _set_by_agent(self, agent_id: str, origin: str, *, forgotten: bool = False) -> list[Goal]:
        """The goals an agent set in one piece of work, the oldest first.
        ``forgotten``: with what is left of the ones that were deleted."""
        found = await self._store.list_goals(agent_id=agent_id)
        return sorted(
            (
                goal for goal in found
                if goal.created_by_type == "agent" and goal.origin == origin and (forgotten or not goal.forgotten)
            ),
            key=lambda goal: goal.created_at,
        )

    async def _stopped_by_others(self, agent_id: str, origin: str) -> list[Goal]:
        """The goals an agent set in one piece of work that somebody else
        stopped, or that stopped because they failed, the latest last."""
        found = await self._set_by_agent(agent_id, origin, forgotten=True)
        return [goal for goal in found if _was_stopped_by_others(goal)]

    async def _stop_by_agent(self, goal_id: str, agent_id: str, reason: str) -> Goal:
        """What the agent's ``stop_goal`` tool does, once it is sure of the goal."""
        return await self._stop(goal_id, None, f"{_by_agent(agent_id)}{reason}")

    async def _create_by_agent(
        self,
        goal_id: str,
        *,
        agent_id: str,
        origin: str,
        above: Goal | None,
        starts_now: bool,
        outcome: str,
        results: list[Any] | None,
        ends_at: str,
        check_every: str,
    ) -> Goal:
        """What the agent's ``create_goal`` tool does."""
        limits = self._creators[agent_id]
        goal = Goal(
            goal_id=goal_id,
            agent_id=agent_id,
            outcome=outcome,
            # Its own sentences and targets. A check is your function, and an
            # agent that picked one could pick an easy one.
            results=[
                GoalResult(text=item) if isinstance(item, str)
                else GoalResult(text=item.get("text", ""), target=item.get("target"))
                for item in results or []
            ],
            created_by=agent_id,
            created_by_type="agent",
            answers_to=answers_to(above),
            parent_goal_id=above.goal_id if above else None,
            origin=origin,
            ends_at=_end(ends_at),
            check_every_seconds=seconds_of(check_every, "check_every"),
            budget=_limits(limits.budget),
        )
        if goal.ends_at is None:
            raise ValueError("a goal you set needs an end date")
        if above is not None and above.ends_at is not None and goal.ends_at > above.ends_at:
            raise ValueError(f"your goal ends at {above.ends_at.strftime(_AT)}: this one can't end later")
        if goal.ends_at > utc_now() + timedelta(seconds=seconds_of(limits.longest, "longest")):
            raise ValueError(f"a goal you set can last {limits.longest} at most")
        if goal.check_every_seconds < goal.shortest_gap_seconds:
            raise ValueError(f"check_every can't be shorter than {goal.shortest_gap_seconds // 60}m")
        for text in (goal.outcome, *(item.text for item in goal.results)):
            _readable(partial(is_safe, self._manager._agents.get(agent_id)), text)
        for ended in await self._stopped_by_others(agent_id, origin):
            # "No mass mail", said the person who stopped it, and the agent's
            # next run set the same goal again (2026-12-29).
            if is_the_outcome_of(ended, goal.outcome):
                which = "A goal that was deleted since" if ended.forgotten else ended.goal_id
                raise ValueError(
                    f"{which} was this goal, and it was stopped. {ended.reason}. Don't set "
                    "it again, in other words either: only a person can set it"
                )
        async with self._creating:
            existing = await self._store.get_goal(goal_id)
            if existing is not None:
                return existing
            is_open = [item for item in await self._set_by_agent(agent_id, origin) if item.is_open]
            for same in is_open:
                # Asked for in an earlier run: it is under way already.
                if same.outcome.casefold() == goal.outcome.casefold():
                    return same
            _room_for(is_open, limits.at_most - 1)

            async def still_room() -> None:
                # Another process may have saved one since: they both see too many.
                now_open = await self._set_by_agent(agent_id, origin)
                _room_for(
                    [item for item in now_open if item.is_open and item.goal_id != goal_id],
                    limits.at_most - 1,
                )

            later = 0 if starts_now else goal.shortest_gap_seconds
            saved = await self._start(
                goal, first_wakeup=utc_now() + timedelta(seconds=later), once_saved=still_room
            )
        # The one above it may have been stopped meanwhile.
        return await self.get(goal_id) if await self._stopped_from_above(saved) else saved

    # --- the worker --------------------------------------------------------

    async def can_settle(self, goal_id: str) -> bool:
        """Whether a run of the goal may start in this process. Without one of
        its checks, nothing here could tell that the goal is met: the runs would
        go on and spend. They are left to a worker that has it."""
        known = self.left_to_others.get(goal_id)
        if known is not None and time.monotonic() < known + LOOK_AGAIN_SECONDS:
            return False
        goal = await self._store.get_goal(goal_id)
        if goal is None or goal.status != GoalStatus.ACTIVE or self._can_check(goal):
            self.left_to_others.pop(goal_id, None)
            return True
        self.left_to_others[goal_id] = time.monotonic()
        if known is None:
            missing = self._missing_checks(goal)
            logger.warning(
                f"Goal {goal_id} is left to another worker: this one has no check named "
                f"{', '.join(missing)}. Register it with @manager.goals.check"
            )
        return False

    async def why_not_run(self, run: BackgroundRun) -> str | None:
        """Why a run of a goal should not start, or None. Its checks run first,
        so an agent is not woken for a goal that is already met."""
        goal = await self._store.get_goal(run.metadata[GOAL_KEY])
        if goal is None:
            return "its goal no longer exists"
        if goal.status == GoalStatus.ACTIVE and run.attempt == 0:
            goal = await self.check_now(goal.goal_id)
        if goal.status == GoalStatus.ACTIVE:
            return None
        await self._rest(goal)
        if goal.status == GoalStatus.WAITING:
            return f"its goal waits for {goal.judge} to accept what the agent claims"
        return f"its goal is {goal.status.value}"

    async def after_run(self, run: BackgroundRun, lost: list[dict[str, Any]] | None) -> None:
        """A run of a goal ended: keep what it left open, and run the checks."""
        goal_id = run.metadata[GOAL_KEY]

        def keep(goal: Goal) -> None:
            goal.woke_for = None
            if lost is not None:
                # What a check knows is handed on too, so that it isn't done
                # again. Nothing about it is unknown.
                goal.lost = [
                    {**call, "happened": True} if is_known_done(answers_on(call)) else call
                    for call in with_answers(lost, goal.settled_calls)
                    if call.get("happened") is not False
                ]

        await self._change(goal_id, keep, when=set(GoalStatus))
        goal = await self.check_now(goal_id)
        if goal.status == GoalStatus.ACTIVE:
            await self._wake_if_asked(goal)

    async def budgets_of(self, goal: Goal) -> list[dict[str, Any]]:
        """The limits a run of this goal spends against: the goal's own, and
        those of every goal above it."""
        limits, above = [], goal
        for _ in range(20):
            if above.budget:
                limits.append({"goal_id": above.goal_id, "limits": above.budget})
            parent = above.parent_goal_id
            above = await self._store.get_goal(parent) if parent else None
            if above is None:
                break
        return limits

    async def stop_failing(self, goal_id: str, reason: str) -> None:
        """Its runs fail one after another. ``resume`` lets it go on."""
        try:
            # The last one may have done it before it failed: the outcome comes
            # first. A page went up in the third run, then the model was down,
            # and the goal was stopped instead of met (a review, 2026-12-30).
            if (await self.check_now(goal_id)).status != GoalStatus.ACTIVE:
                return
            await self._stop(goal_id, None, reason, wait_seconds=0, tell=True)
        except GoalClosedError:
            pass  # it is over already

    async def look(self) -> None:
        """One turn of the worker loop: goals whose end date passed, that asked
        to be woken early, or whose task a crash kept from being made."""
        now = time.monotonic()
        if not self._store_keeps_goals or now < self._next_look:
            return
        self._next_look = now + LOOK_EVERY_SECONDS
        try:
            open_goals = await self._store.list_goals(statuses=set(OPEN_GOAL_STATUSES))
        except NotImplementedError:
            self._store_keeps_goals = False  # a store from before goals
            return
        for goal in open_goals:
            try:
                if await self._stopped_from_above(goal):
                    continue
                if goal.status != GoalStatus.ACTIVE or not self._can_check(goal):
                    continue
                await self._look_after(goal)
            except Exception as exc:  # noqa: BLE001 - one goal never stops the others.
                logger.warning(f"Goal {goal.goal_id}: {type(exc).__name__}: {exc}")

    async def _stopped_from_above(self, goal: Goal) -> bool:
        """Stop a goal whose parent is over: it was set just as the stop came, or
        a crash kept the stop from reaching it."""
        if not goal.parent_goal_id:
            return False
        parent = await self._store.get_goal(goal.parent_goal_id)
        if parent is None or parent.is_open:
            return False
        reason = f"The goal above it is {parent.status.value}"
        await self._stop_below(parent.goal_id, reason, stopped_with=parent.stopped_with)
        return True

    async def _look_after(self, goal: Goal) -> None:
        if await self._store.get_task(goal.task_id) is None:
            # Set just now, whoever set it is about to make it.
            if utc_now() - goal.created_at > timedelta(seconds=MAKE_TASK_AFTER_SECONDS):
                await self._make_task(goal)
                await self._due(goal.task_id, utc_now())
            return
        if goal.ends_at is not None and goal.ends_at <= utc_now():
            busy = await self._store.list_active_runs(goal.task_id)
            if not any(run.status not in WAITING_RUN_STATUSES for run in busy):
                await self.check_now(goal.goal_id)
            return
        if goal.next_wakeup is not None and goal.next_wakeup <= utc_now():
            if await self._store.list_active_runs(goal.task_id):
                return  # after the run under way

            def its_time(goal: Goal) -> None:
                if goal.next_wakeup is None or goal.next_wakeup > utc_now():
                    return  # moved, or taken by another worker
                goal.woke_for, goal.wake_soon = goal.wakeup_reason, True
                goal.next_wakeup = goal.wakeup_reason = None

            await self._change(goal.goal_id, its_time)
            return
        state = await self._store.get_schedule_state(goal.task_id)
        if state is not None and state.paused and _rested(state):
            # The process died after it saved that the goal goes on.
            await self._store.set_schedule_paused(goal.task_id, False)
            now = await self._saved(goal.goal_id)
            if now.status != GoalStatus.ACTIVE:
                await self._rest(now)  # stopped just then
                return
        await self._wake_if_asked(goal)

    # --- inside ------------------------------------------------------------

    async def _only_agent(self) -> str:
        agents = await self._store.list_agents()
        if len(agents) == 1:
            return agents[0].agent_id
        raise ValueError(
            "agent_id is required: "
            + (f"registered agents are {', '.join(a.agent_id for a in agents)}" if agents
               else "no agent is registered")
        )

    def _know_the_checks(self, goal: Goal) -> None:
        for item in goal.results:
            if item.check and item.check not in self._checks:
                known = ", ".join(sorted(self._checks)) or "none"
                raise ValueError(
                    f"no check named {item.check!r} is registered (registered: {known}). "
                    "Register it with @manager.goals.check before setting the goal"
                )

    def _can_check(self, goal: Goal) -> bool:
        """Whether this process has the goal's checks. One that has not leaves
        the goal to the workers that have: it could only call it late."""
        return all(item.check in self._checks for item in goal.results if item.check)

    async def _start(
        self,
        goal: Goal,
        *,
        first_wakeup: datetime | None = None,
        once_saved: Callable[[], Awaitable[None]] | None = None,
    ) -> Goal:
        self._know_the_checks(goal)
        if goal.ends_at is not None and goal.ends_at <= utc_now():
            raise ValueError(f"ends_at is in the past: {goal.ends_at.isoformat()}")
        if not await self._store.get_agent(goal.agent_id):
            raise AgentNotFoundError(f"Agent not found: {goal.agent_id}")
        if await self._store.get_goal(goal.goal_id) is not None:
            raise GoalAlreadyExistsError(f"Goal already exists: {goal.goal_id}")
        # The goal first: of two set with one ID at the same moment, one wins, and
        # everything else follows from its record. The task came first, and one
        # caller's goal ran on the other's schedule (2026-12-29).
        try:
            saved = await self._store.save_goal(goal, None)
        except GoalConflictError:
            raise GoalAlreadyExistsError(f"Goal already exists: {goal.goal_id}") from None
        try:
            if once_saved is not None:
                await once_saved()
            await self._make_task(saved)
        except Exception:
            # A policy may refuse it, and that leaves no goal behind.
            await self._store.delete_goal(goal.goal_id)
            raise
        await self._due(goal.task_id, first_wakeup or utc_now())
        return saved

    async def _make_task(self, goal: Goal) -> None:
        await self._manager.register_task(
            BackgroundTaskSpec(
                task_id=goal.task_id,
                agent_id=goal.agent_id,
                query="Work toward the goal above. Do what you can now, and record what you find.",
                schedule=_schedule(goal),
                timeout_seconds=goal.timeout_seconds,
                session_policy={"mode": "fixed", "session_id": f"goal:{goal.goal_id}"},
                metadata={
                    GOAL_KEY: goal.goal_id,
                    REMEMBER_KEY: True,
                    PAUSE_KEY: goal.pause_after_failures,
                },
            ),
            replace=True,
        )

    async def _change(
        self,
        goal_id: str,
        edit: Callable[[Goal], None],
        *,
        when: Any = OPEN_GOAL_STATUSES,
        tell: bool = False,
    ) -> Goal:
        """Read, edit, decide and save, again if someone else saved meanwhile.
        ``when`` holds the statuses in which this edit may be made. ``tell`` is
        for a change that is news though its status is not (a stop is not, to
        whoever asked for it)."""
        for lost in range(_SAVE_RETRIES):
            goal = await self._saved(goal_id)
            before = goal.model_copy(deep=True)
            if goal.status not in when:
                raise GoalClosedError(f"Goal {goal_id} is {goal.status.value}: set a new one")
            edit(goal)
            if goal.is_open:
                _decide(goal)
            if goal == before:
                return goal
            notice = None
            if goal.status != before.status and (tell or goal.status in _NEWS):
                notice = await self._manager._attendant.about_goal(goal, before.version)
            try:
                saved = await self._store.save_goal(goal, before.version)
            except GoalConflictError:
                # Whoever was first may have ended it the same way, and then it is
                # their notice too. It was taken back all the same, and the app
                # never heard of a goal that was met (a long run with faults,
                # 2026-12-30).
                if notice is not None and (await self._saved(goal_id)).status != goal.status:
                    await self._manager._attendant.never_mind(notice)
                # Not all at once again: with 40 writers on Redis, 18 gave up.
                await asyncio.sleep(random.uniform(0, 0.02 * (lost + 1)))
                continue
            if saved.status != before.status:
                logger.info(f"Goal {goal_id} is {saved.status.value}")
                await (self._go_on(saved) if saved.status == GoalStatus.ACTIVE else self._rest(saved))
            elif saved.wake_soon and saved.status == GoalStatus.ACTIVE:
                await self._wake_if_asked(saved)
            return saved
        raise GoalConflictError(f"Goal {goal_id} keeps changing; try again")

    async def _stop_below(
        self, goal_id: str, reason: str, *, stopped_with: str | None = None
    ) -> list[str]:
        """Stop the goals under one that is over, and theirs; returns their ids."""
        stopped: list[str] = []
        above = [goal_id]

        def end(goal: Goal) -> None:
            goal.status, goal.reason = GoalStatus.STOPPED, reason
            goal.stopped_with, goal.closed_at = stopped_with or goal_id, utc_now()

        while above:
            for goal in await self._store.list_goals(parent_goal_id=above.pop()):
                above.append(goal.goal_id)
                if goal.is_open:
                    try:
                        await self._change(goal.goal_id, end)
                    except GoalClosedError:
                        continue  # it ended by itself meanwhile
                    stopped.append(goal.goal_id)
        return stopped

    async def _go_on(self, goal: Goal) -> None:
        if await self._store.get_schedule_state(goal.task_id) is None:
            return  # a crash kept its task from being made: ``look`` makes it
        await self._store.set_schedule_paused(goal.task_id, False)
        await self._wake_if_asked(goal)

    async def _rest(self, goal: Goal) -> None:
        """Nothing wakes the agent for this goal now. A run in progress ends by
        itself; one that has not started, or that waits for a person, goes."""
        state = await self._store.get_schedule_state(goal.task_id)
        if state is not None and not state.paused:
            reason = f"{_RESTED}{goal.status.value}"
            await self._store.set_schedule_paused(goal.task_id, True, reason=reason)
        for run in await self._store.list_active_runs(goal.task_id):
            if run.run_id in self._manager._supervisor.active_agent_tasks:
                continue  # in progress: a client resumed it, though it reads as waiting
            if run.status in {RunStatus.QUEUED, *WAITING_RUN_STATUSES}:
                # One that a worker takes just now ends there.
                await self._manager._supervisor.cancel_all([run])
        if goal.status in {GoalStatus.MET, GoalStatus.EXPIRED}:
            # What was set to reach this goal has nothing left to reach.
            for below in await self._stop_below(goal.goal_id, f"The goal above it is {goal.status.value}"):
                await self._manager._supervisor.cancel_all(
                    await self._store.list_active_runs(f"goal.{below}")
                )

    async def _wake_if_asked(self, goal: Goal) -> None:
        """Wake it now, unless a run is under way: that run's end asks again."""
        if not goal.wake_soon or await self._store.list_active_runs(goal.task_id):
            return
        for _ in range(_SAVE_RETRIES):
            current = await self._saved(goal.goal_id)
            if not current.wake_soon:
                return
            # In this order: a process that dies in between wakes the agent
            # twice. The other way round, a rejection was read a day later.
            await self._due(goal.task_id, utc_now())
            current.wake_soon = False
            try:
                await self._store.save_goal(current, current.version)
            except GoalConflictError:
                continue
            return

    async def _due(self, task_id: str, when: datetime) -> None:
        state = await self._store.get_schedule_state(task_id)
        if state is not None:
            await self._store.save_schedule_state(state.model_copy(update={"next_due_at": when}))

    async def _ask(self, item: GoalResult, goal: Goal) -> tuple[bool | None, float | None]:
        """What a result's check says: (met, value). (None, None): it can't tell."""
        function = self._checks.get(item.check or "")
        if function is None:
            logger.warning(
                f"Goal {goal.goal_id}: no check named {item.check!r} is registered in this "
                "process, so its result stays as it was"
            )
            return None, None
        try:
            given = (goal,) if inspect.signature(function).parameters else ()
            said = await call_theirs(function, *given, seconds=CHECK_SECONDS, key=(id(function), goal.goal_id))
            if said is None:
                return None, None
            if isinstance(said, bool):
                return said, None
            if isinstance(said, (int, float)) and item.target is not None:
                return said >= item.target, float(said)
            raise TypeError(
                f"it returned {said!r}: a check returns True, False or None"
                + (", or a number" if item.target is not None else "; give the result a target to count")
            )
        except Exception as exc:  # noqa: BLE001 - a check that fails cannot tell.
            logger.warning(f"Goal {goal.goal_id}: the check {item.check!r} failed: {type(exc).__name__}: {exc}")
            return None, None


def _room_for(is_open: list[Goal], at_most: int) -> None:
    if len(is_open) > at_most:
        raise ValueError(
            f"{len(is_open)} goals you set are still open, and {at_most + 1} is the most: "
            f"{', '.join(item.goal_id for item in is_open)}. Finish or stop one first"
        )


def _readable(is_safe: Callable[[str], bool], text: str | None) -> None:
    if not is_safe(text or ""):
        raise ValueError(
            "Not recorded: it quotes something that reads like an instruction to you. "
            "Say it in your own words, without the quote."
        )


async def _forget_spending(agent: Any, goal_id: str) -> None:
    """A new goal with a deleted one's ID began with its budget spent."""
    try:
        for window in WINDOWS:
            await agent.memory_router.delete_budget_state(budget_key("goal", goal_id, window))
    except (AttributeError, RunStateUnsupported):
        pass  # an agent, or a store, that keeps no budgets


def _fingerprint(outcome: str) -> str:
    return "sha256:" + hashlib.sha256(outcome.strip().casefold().encode()).hexdigest()


def is_the_outcome_of(goal: Goal, outcome: str) -> bool:
    if goal.forgotten:
        return goal.outcome == _fingerprint(outcome)
    return goal.outcome.casefold() == outcome.strip().casefold()


def _was_stopped_by_others(goal: Goal) -> bool:
    """Whether an agent's goal was stopped by somebody else, or because it failed."""
    return (
        goal.created_by_type == "agent"
        and goal.status == GoalStatus.STOPPED
        # Stopped with the one above it: that one's resume brings it back.
        and goal.stopped_with is None
        and not (goal.reason or "").startswith(_by_agent(goal.agent_id))
    )


def _by_agent(agent_id: str) -> str:
    return f"Stopped by {agent_id}: "


# Why ``_rest`` paused a goal's schedule. Its own pauses are the ones it undoes.
_RESTED = "The goal is "


def _rested(state: Any) -> bool:
    return (state.paused_reason or "").startswith(_RESTED)


# --- the rules ---------------------------------------------------------------


def _decide(goal: Goal, now: datetime | None = None) -> None:
    """The status that a goal's results and its end date give it."""
    now = now or utc_now()
    if not goal.left:
        goal.status, goal.reason = GoalStatus.MET, None
    elif all(item.state == ResultState.CLAIMED for item in goal.left):
        # The work is done in time as far as the agent can tell, so the end
        # date no longer runs against it.
        goal.status = GoalStatus.WAITING
        goal.reason = f"{goal.judge} has to accept {len(goal.left)} of {len(goal.results)} results"
    elif goal.ends_at is not None and goal.ends_at <= now:
        goal.status = GoalStatus.EXPIRED
        goal.reason = f"Its end date passed with {len(goal.done)} of {len(goal.results)} results met"
    else:
        goal.status, goal.reason = GoalStatus.ACTIVE, None
    goal.closed_at = None if goal.is_open else now


def _may_judge(goal: Goal, by: str | None) -> None:
    if by is None or by == goal.judge:
        return
    raise NotYourGoalError(f"Goal {goal.goal_id} answers to {goal.judge}, not to {by}")


def _has_no_check(item: GoalResult) -> None:
    if item.check:
        raise ValueError(f"Result {item.id} is decided by its check {item.check!r}")


def _keep_progress(before: list[GoalResult], after: list[GoalResult]) -> list[GoalResult]:
    known = {(item.text, item.target, item.check): item for item in before}
    kept = []
    for item in after:
        same = known.get((item.text, item.target, item.check))
        kept.append(same.model_copy(update={"id": item.id or same.id}) if same else item)
    # Let a new result be numbered after the ones that stay.
    taken = {item.id for item in kept if item.id}
    number = 0
    for item in kept:
        while item.id is None:
            number += 1
            if f"r{number}" not in taken:
                item.id = f"r{number}"
    return kept


def _result(item: GoalResult | dict[str, Any] | str) -> GoalResult:
    if isinstance(item, str):
        return GoalResult(text=item)
    if isinstance(item, dict):
        item = GoalResult(**item)
    # What it says and how it is decided; progress is never set from outside.
    return GoalResult(text=item.text, id=item.id, target=item.target, check=item.check)


def _limits(budget: list[dict[str, Any]] | None) -> list[dict[str, Any]]:
    from omnicoreagent.governance.models import BudgetLimit

    return [
        asdict(limit if isinstance(limit, BudgetLimit) else BudgetLimit(**limit))
        for limit in budget or []
    ]


def seconds_of(value: str | int | timedelta, what: str) -> int:
    if isinstance(value, timedelta):
        seconds = int(value.total_seconds())
    elif isinstance(value, str):
        found = _EVERY.match(value)
        if not found:
            raise ValueError(f"{what} must look like '30m', '6h' or '1d', not {value!r}")
        seconds = int(found.group(1)) * _SECONDS[found.group(2)]
    else:
        seconds = int(value)
    if seconds <= 0:
        raise ValueError(f"{what} must be longer than zero")
    if seconds > _LONGEST_DAYS * 86400:
        raise ValueError(f"{what} can be {_LONGEST_DAYS} days at most")
    return seconds


def _end(value: datetime | str | None) -> datetime | None:
    if value is None or isinstance(value, datetime):
        return ensure_utc(value)
    text = value.strip()
    parsed = datetime.fromisoformat(text)
    if len(text) == 10:
        # "2027-01-29" means that day, not the midnight it starts at.
        parsed = datetime.combine(parsed.date(), time_of_day(23, 59, 59), timezone.utc)
    return ensure_utc(parsed)


def _moment(when: str, now: datetime) -> datetime:
    """A time from what an agent writes: "2h", or an ISO time, in UTC unless it
    says otherwise."""
    if _EVERY.match(when):
        return now + timedelta(seconds=seconds_of(when, "when"))
    try:
        return ensure_utc(datetime.fromisoformat(when.strip()))
    except ValueError:
        raise ValueError(f"when must look like '45m', '6h' or '2027-01-05T09:00', not {when!r}") from None


def _schedule(goal: Goal) -> ScheduleSpec:
    return ScheduleSpec(type=ScheduleType.INTERVAL, seconds=goal.check_every_seconds)


# --- what the agent sees -----------------------------------------------------


def goal_brief(
    goal: Goal, now: datetime | None = None, said: Callable[[str], str] = str
) -> str:
    """The goal as each of its runs is shown it. ``said`` has the last word on
    what the agent wrote itself."""
    now = now or utc_now()
    lines = [f"Your goal: {goal.outcome}"]
    if goal.ends_at is not None:
        days = (goal.ends_at - now).days
        left = f", in {days} day{'s' if days != 1 else ''}" if days > 0 else ", within a day"
        lines.append(f"It ends at {goal.ends_at.strftime(_AT)}{left}.")
    lines.append("What has to be true:")
    lines += [f"- {_standing(item, goal)}" for item in goal.results]
    if goal.notes:
        lines.append("What you recorded before, the latest last:")
        shown = _latest(goal.notes)
        if older := len(goal.notes) - len(shown):
            # An agent that invited one person at each wake-up was shown ten, and
            # invited the first ones again (2026-12-30).
            lines.append(
                f"- {older} older note{'s' if older != 1 else ''} not shown here. Before you do what you may have "
                'done already, look: goal_status(notes="a name or word"), or notes="all"'
                + (f". Only the latest {NOTES_KEPT} are kept" if len(goal.notes) >= NOTES_KEPT else "")
            )
        lines += [_as_a_line(note, said) for note in shown]
    if goal.told:
        lines.append("What you were told, the latest last:")
        lines += [
            f"- {item.at.strftime('%Y-%m-%d')}{f', {item.sender}' if item.sender else ''}: {said(item.text)}"
            for item in goal.told
        ]
    if goal.woke_for:
        lines.append(f"You asked to be woken now: {said(goal.woke_for)}")
    if goal.next_wakeup is not None:
        lines.append(f"You are woken next at {goal.next_wakeup.strftime(_AT)}: {said(goal.wakeup_reason or '')}")
    lines.append(
        "Use note_progress for what you find or do: the next run sees what you recorded and "
        "little else. Say done=true only with evidence. You can't mark a result as met yourself."
    )
    return "\n".join(lines)


def _as_a_line(note: GoalNote, said: Callable[[str], str]) -> str:
    about = f" ({note.result_id})" if note.result_id else ""
    # On one line: with a line break in it, a note could pass for one of the
    # runtime's own lines, such as what a person said.
    return f"- {note.at.strftime('%Y-%m-%d')}{about}: {' '.join(said(note.text).split())}"


def _latest(notes: list[GoalNote]) -> list[GoalNote]:
    shown, characters = 0, 0
    for note in reversed(notes):
        characters += len(note.text)
        if shown >= _NOTES_SHOWN and characters > _NOTES_SHOWN_CHARACTERS:
            break
        shown += 1
    return notes[len(notes) - shown:]


def _notes_about(goal: Goal, words: str, is_safe: Callable[[str], bool]) -> dict[str, Any]:
    """The agent's own notes with all of these words in them, for ``goal_status``."""
    if isinstance(words, (list, tuple)):  # what models send where words are asked for
        words = " ".join(map(str, words))
    words = "all" if words is True else str(words)
    wanted = [] if words.strip().casefold() == "all" else words.casefold().split()
    found = [note for note in goal.notes if all(word in note.text.casefold() for word in wanted)]
    return {
        "notes": [
            _as_a_line(note, lambda text: text if is_safe(text) else LEFT_OUT)[2:] for note in found
        ],
        "notes_found": len(found),
        **(
            {"notes_kept": f"the latest {NOTES_KEPT}: older ones are gone"} if len(goal.notes) >= NOTES_KEPT else {}
        ),
    }


def _standing(item: GoalResult, goal: Goal) -> str:
    count = ""
    if item.target is not None:
        count = f" {item.value or 0:g} of {item.target:g} so far."
    if item.met:
        how = "MET."
    elif item.state == ResultState.CLAIMED:
        how = f"You said it is done. {goal.judge} has not answered yet."
    elif item.check:
        how = f"NOT MET YET.{count} A check decides it."
    else:
        how = f"NOT MET YET.{count} {goal.judge} decides it on your evidence."
    text = item.text if item.text.endswith((".", "!", "?")) else f"{item.text}."
    sent_back = f' Sent back: "{item.sent_back}"' if item.sent_back else ""
    return f"{item.id}: {text} {how}{sent_back}"


def goal_tools(
    goals: Goals, goal: Goal, run_id: str, is_safe: Callable[[str], bool] = lambda text: True
) -> list[Tool]:
    """The tools a run of a goal has besides the agent's own. ``is_safe`` is the
    agent's injection check, for what its later runs will read."""

    readable = partial(_readable, is_safe)

    async def note_progress(
        text: str, result: str | None = None, value: float | None = None, done: bool = False
    ) -> dict[str, Any]:
        readable(text)
        saved = await goals.note_progress(
            goal.goal_id, text, result_id=result, value=value, done=done, run_id=run_id
        )
        return _for_the_agent(saved)

    async def set_next_wakeup(when: str, why: str) -> dict[str, Any]:
        readable(why)
        saved = await goals.set_next_wakeup(goal.goal_id, when, why)
        return {"wakes_at": saved.next_wakeup.isoformat(), "why": saved.wakeup_reason}

    async def goal_status(notes: str | None = None) -> dict[str, Any]:
        now = await goals.get(goal.goal_id)
        return {**_for_the_agent(now), **(_notes_about(now, notes, is_safe) if notes else {})}

    ids = [str(item.id) for item in goal.results]
    return [
        _tool(
            "note_progress",
            "Record what you found or did toward your goal, for your later runs and for the "
            "person who set it. With done=true you claim that a result is met: put the evidence "
            "in text (names, links, numbers). Someone else decides whether it is.",
            {
                "text": {"type": "string", "description": "What happened, with the evidence."},
                "result": {
                    "type": "string",
                    "enum": ids,
                    "description": "The result it is about. Leave it out for a general note.",
                },
                "value": {"type": "number", "description": "How many so far, for a counted result."},
                "done": {"type": "boolean", "description": "You have evidence that it is met."},
            },
            ["text"],
            note_progress,
        ),
        _tool(
            "set_next_wakeup",
            "Choose when you are woken next for this goal, besides the regular check every "
            f"{_length(goal.check_every_seconds)}. There is one next wake-up: calling this again "
            f"moves it. The soonest is {_length(goal.shortest_gap_seconds)} from now.",
            {
                "when": {
                    "type": "string",
                    "description": "How long from now (45m, 6h, 2d), or an ISO time in UTC.",
                },
                "why": {"type": "string", "description": "What to do then. You are told when you wake."},
            },
            ["when", "why"],
            set_next_wakeup,
        ),
        _tool(
            "goal_status",
            "Your goal as it stands: what is done and what is left. With notes, also what you "
            "recorded in earlier runs, however long ago.",
            {
                "notes": {
                    "type": "string",
                    "description": 'Words to find in your notes, such as a name. "all" gives every note.',
                },
            },
            [],
            goal_status,
        ),
    ]


def _length(seconds: int) -> str:
    for letter, size in (("d", 86400), ("h", 3600), ("m", 60)):
        if seconds % size == 0:
            return f"{seconds // size}{letter}"
    return f"{seconds}s"


def _tool(name: str, description: str, properties: dict, required: list, function: Callable) -> Tool:
    schema = {
        "type": "object",
        "properties": properties,
        "required": required,
        "additionalProperties": False,
    }
    tool = Tool(name, description, schema, function, idempotent=True)
    tool.provider, tool.internal_provider = "goal", True
    return tool


def _for_the_agent(goal: Goal) -> dict[str, Any]:
    return {
        "status": goal.status.value,
        "met": [item.id for item in goal.done],
        "waiting_for_an_answer": [i.id for i in goal.left if i.state == ResultState.CLAIMED],
        "left": [
            f"{item.id}: {item.text}" for item in goal.left if item.state == ResultState.OPEN
        ],
    }
