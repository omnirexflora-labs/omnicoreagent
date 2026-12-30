"""What one background run is told about the ones before it.

Each run of a task used to start from the task's question alone. A persistent
agent built on 0.8.2 (2026-12-29) sent an email, its process died, and the next
wake-up sent it again (20 of 20), because nothing joined the two runs. Nor was
it told that it woke two hours late, or that the run before it had failed.

Opt-in for a task (``register_task(remember_between_runs=True)``), so that an
upgrade changes no prompt and starts asking nobody.
"""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from functools import partial
from datetime import datetime, timedelta
import json
from typing import Any

from omnicoreagent.background.models import (
    MISFIRE_GRACE_SECONDS,
    TERMINAL_RUN_STATUSES,
    BackgroundRun,
    BackgroundTaskSpec,
    OverlapPolicy,
    RunStatus,
    TriggerType,
    ensure_utc,
    utc_now,
)
from omnicoreagent.background.store.base import AbstractTaskStore
from omnicoreagent.core.logging import logger
from omnicoreagent.core.runs import ANSWERS, BY_CHECK, answers_on, refused, settled, was_repeated_or_checked
from omnicoreagent.core.tools.uncertain_repeat import run_check, unsettled_calls
from omnicoreagent.core.work import WorkContext

# Where a task's own metadata says that its runs remember each other.
REMEMBER_KEY = "omnicoreagent.remember_between_runs"
# Earlier runs that left no agent record (cancelled in the queue, the agent
# missing) are stepped over, this many at most.
LOOK_BACK = 20
_SHOWN = 300


def remembers(task: BackgroundTaskSpec) -> bool:
    return bool(task.metadata.get(REMEMBER_KEY))


def check_can_remember(task: BackgroundTaskSpec) -> None:
    if remembers(task) and task.overlap_policy == OverlapPolicy.ALLOW_PARALLEL:
        raise ValueError(
            "remember_between_runs needs one run at a time: with overlap_policy "
            "'allow_parallel' there is no 'run before this one' to remember"
        )


class BetweenRuns:
    """Builds a run's wake-up note, and hands it what the last run left open."""

    def __init__(
        self,
        *,
        task_store: AbstractTaskStore,
        checkpoint: Callable[[BackgroundRun], Awaitable[dict[str, Any] | None]],
    ) -> None:
        self.task_store = task_store
        self._checkpoint = checkpoint

    async def prepare(
        self,
        run: BackgroundRun,
        agent: Any,
        *,
        keep_refusals: bool = False,
        last_known: list[dict[str, Any]] | None = None,
    ) -> tuple[WorkContext, Callable[..., str]]:
        """The work context of a run about to start, and what writes its wake-up
        note (``wake_up_note``, which needs only ``said``).
        ``last_known`` stands in when no earlier run has a record any more."""
        earlier = await self._earlier_runs(run)
        left_open = await self._left_open(
            earlier, getattr(agent, "memory_router", None), keep_refusals
        )
        if left_open is None:
            left_open = [{k: v for k, v in call.items() if k != "happened"} for call in last_known or []]
        await ask_the_checks(left_open, getattr(agent, "local_tools", None))
        note = partial(
            wake_up_note,
            run,
            earlier[0] if earlier else None,
            [call for call in left_open if call.get("happened") is not None or not was_repeated_or_checked(call)],
        )
        # One that did not happen is no repeat of anything: the run may do it.
        carried = [
            {key: value for key, value in call.items() if key != "happened"}
            for call in left_open
            if call.get("happened") is not False
        ]
        return WorkContext(carried=carried), note

    async def _earlier_runs(self, run: BackgroundRun) -> list[BackgroundRun]:
        """The task's runs that ended before this one, the latest first. The
        scheduler reads the same list each time it dispatches a run."""
        ended = [
            item
            for item in await self.task_store.list_runs(run.task_id)
            if item.run_id != run.run_id
            and item.status in TERMINAL_RUN_STATUSES
            # Skipped: another run held the task, and nothing ran.
            and item.status != RunStatus.SKIPPED
        ]
        ended.sort(key=lambda item: ensure_utc(item.finished_at or item.triggered_at), reverse=True)
        return ended

    async def _left_open(
        self, earlier: list[BackgroundRun], store: Any, keep_refusals: bool
    ) -> list[dict[str, Any]] | None:
        """Each run is handed what the one before left open and passes on what
        it does not settle, so the latest run with a record has it all."""
        for previous in earlier[:LOOK_BACK]:
            record = await self._checkpoint(previous)
            if record is not None:
                return await unsettled_calls(record, store, keep_refusals=keep_refusals)
        return None


async def ask_the_checks(calls: list[dict[str, Any]], local_tools: Any) -> None:
    """Settle, before the run starts, the lost calls whose tool can say what
    happened, so the model is told and nobody has to be asked. Each one it can
    say gets ``happened`` (True or False)."""
    get_tool = getattr(local_tools, "get_tool", None)
    for call in calls:
        tool = get_tool(call["tool_name"]) if callable(get_tool) else None
        if (
            getattr(tool, "check", None) is None
            or call.get("provider") != "local"
            or call.get("arguments") is None
            or settled(call)
        ):
            continue
        try:
            happened = await run_check(tool, call["arguments"])
        except Exception as exc:  # noqa: BLE001 - a check that fails cannot tell.
            logger.warning(
                f"The check of {call['tool_name']} failed ({type(exc).__name__}: {exc}); "
                "the lost call counts as unknown"
            )
            continue
        if happened is None:
            continue
        call["happened"] = happened
        if happened:
            # Still handed over: asked for again in this run, it is refused.
            call[ANSWERS] = [
                *answers_on(call),
                {"decision": "deny", "by": BY_CHECK, "digest": call.get("arguments_digest")},
            ]


def wake_up_note(
    run: BackgroundRun,
    previous: BackgroundRun | None,
    left_open: list[dict[str, Any]],
    now: datetime | None = None,
    said: Callable[[str], str] = str,
) -> str:
    """Why this run started, how late, how the last one ended, and what it left.
    ``said`` has the last word on what earlier runs wrote themselves."""
    now = now or utc_now()
    lines = [
        "Wake-up note:",
        f"- It is {_time(now)}. {_why(run, now)}",
        f"- {_how_it_ended(previous, said)}",
    ]
    if left_open:
        lines.append(
            "- These calls of an earlier run were cut off before their result was saved:"
        )
        lines += [f"  - {_lost(call, said)}" for call in left_open]
    return "\n".join(lines)


def _why(run: BackgroundRun, now: datetime) -> str:
    if run.metadata.get("woken_by_message"):
        return "Someone sent you a message. It follows."
    if run.trigger_type == TriggerType.MANUAL:
        return "You were asked to run now."
    if run.trigger_type == TriggerType.EVENT:
        topic = (run.metadata.get("event") or {}).get("topic")
        return f"An event started this run{f' ({topic})' if topic else ''}."
    if run.due_at is None:
        return "Your schedule started this run."
    late = now - run.due_at
    if late.total_seconds() <= MISFIRE_GRACE_SECONDS:
        return f"Your schedule started this run, due at {_time(run.due_at)}."
    return f"Your schedule started this run, due at {_time(run.due_at)}: it is {_for_how_long(late)} late."


def _how_it_ended(previous: BackgroundRun | None, said: Callable[[str], str]) -> str:
    if previous is None:
        return "This is the first run of this task."
    when = _time(previous.finished_at or previous.triggered_at)
    if previous.status == RunStatus.COMPLETED:
        answer = said(_short(previous.result_preview))
        return f"The last run completed at {when}." + (f" Its answer: {answer}" if answer else "")
    how = {
        RunStatus.FAILED: "failed",
        RunStatus.TIMEOUT: "ran out of time",
        RunStatus.CANCELLED: "was cancelled",
    }[previous.status]
    error = said(_short(previous.error))
    # "cancelled: cancelled" says nothing.
    why = f": {error}" if error and error != "cancelled" else ""
    return f"The last run {how} at {when}{why}{'' if why.endswith('.') else '.'}"


def _lost(call: dict[str, Any], said: Callable[[str], str]) -> str:
    arguments = call.get("arguments")
    shown = "" if arguments is None else f" {said(_short(json.dumps(arguments, default=str)))}"
    outcome = {
        True: "it did happen. Do not do it again.",
        False: "it did not happen.",
        None: "nobody knows whether it happened. Find out if you can before you do it again.",
    }[call.get("happened")]
    if call.get("happened") is None and refused(call):
        outcome = "nobody knows whether it happened, and it was refused to do it again. Don't, in other words either."
    return f"{call['tool_name']}{shown}: {outcome}"


def _time(value: datetime) -> str:
    return ensure_utc(value).strftime("%Y-%m-%d %H:%M UTC")


def _for_how_long(late: timedelta) -> str:
    minutes = int(late.total_seconds() // 60)
    for size, unit in ((24 * 60, "day"), (60, "hour"), (1, "minute")):
        if minutes >= size:
            count = minutes // size
            return f"{count} {unit}{'s' if count > 1 else ''}"
    return "a moment"


def _short(text: str | None) -> str:
    line = " ".join(str(text or "").split())
    return line if len(line) <= _SHOWN else line[: _SHOWN - 3] + "..."
