"""What one background run is told about the ones before it.

Each run of a task used to start from the task's question alone. A persistent
agent built on 0.8.2 (2026-12-29) sent an email, its process died, and the next
wake-up sent it again (20 of 20), because nothing joined the two runs. Nor was
it told that it woke two hours late, or that the run before it had failed.

Opt-in for a task (``register_task(remember_between_runs=True)``), so that an
upgrade changes no prompt and starts asking nobody.
"""

from __future__ import annotations

from collections import Counter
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
from omnicoreagent.background.goal_models import LostCallAnswer
from omnicoreagent.background.store.base import AbstractTaskStore
from omnicoreagent.core.logging import logger
from omnicoreagent.core.runs import (
    ANSWERS,
    BY_CHECK,
    answers_on,
    exact_arguments,
    is_known_done,
    refused,
    settled,
    was_repeated_or_checked,
)
from omnicoreagent.core.tools.uncertain_repeat import RUNTIME_TOOLS, run_check, unsettled_calls
from omnicoreagent.core.work import WorkContext

# Where a task's own metadata says that its runs remember each other.
REMEMBER_KEY = "omnicoreagent.remember_between_runs"
# Earlier runs that left no agent record (cancelled in the queue, the agent
# missing) are stepped over, this many at most.
LOOK_BACK = 20
DONE_SHOWN = 50
_SHOWN = 300
_VALUE_SHOWN = 100
_ARGUMENTS_SHOWN = 1500


# Reads the record of an earlier run.
RecordOf = Callable[[BackgroundRun], Awaitable[dict[str, Any] | None]]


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
        records: Callable[[], RecordOf],
    ) -> None:
        self.task_store = task_store
        self._records = records

    async def prepare(
        self,
        run: BackgroundRun,
        agent: Any,
        *,
        keep_refusals: bool = False,
        last_known: list[dict[str, Any]] | None = None,
        settled_calls: list[LostCallAnswer] | None = None,
    ) -> tuple[WorkContext, Callable[..., str]]:
        """The work context of a run about to start, and what writes its wake-up
        note (``wake_up_note``, which needs only ``said``).
        ``last_known`` stands in when no earlier run has a record any more.
        ``settled_calls``: what somebody has said of the calls since."""
        earlier, record_of = await self._earlier_runs(run), self._records()
        left_open = await self._left_open(
            earlier, record_of, getattr(agent, "memory_router", None), keep_refusals
        )
        if left_open is None:
            left_open = [{k: v for k, v in call.items() if k != "happened"} for call in last_known or []]
        left_open = [
            {**call, "happened": True} if is_known_done(answers_on(call)) else call
            for call in with_answers(left_open, settled_calls or [])
        ]
        await ask_the_checks(left_open, getattr(agent, "local_tools", None))
        note = partial(
            wake_up_note,
            run,
            earlier[0] if earlier else None,
            [call for call in left_open if call.get("happened") is not None or not was_repeated_or_checked(call)],
            done=await self._done_before(earlier, record_of, one_work=keep_refusals),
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

    async def _done_before(
        self, earlier: list[BackgroundRun], record_of: RecordOf, *, one_work: bool
    ) -> list[dict[str, Any]]:
        """What earlier runs did that this one may not know of, the latest last.

        An agent paid, its model failed before it could note that, and two
        wake-ups later, with the call gone from the messages it is shown, it paid
        again. The same came of a note that a dropped connection kept from being
        saved, in a run that completed (long runs with faults, 2026-12-30). So in
        a goal (``one_work``) it is what each run did that no saved note came
        after. A task's completed run ends its work: there it is what the runs
        since then did."""
        found: list[dict[str, Any]] = []
        for previous in earlier[:LOOK_BACK]:
            if not one_work and previous.status == RunStatus.COMPLETED:
                break
            record = await record_of(previous)
            calls = (record or {}).get("tool_calls") or []
            unsaid = _not_noted(calls) if one_work else calls
            found = [
                {
                    "tool_name": call["tool_name"], "arguments": exact_arguments(record, call),
                    "at": call.get("ended_at"),
                }
                for call in unsaid
                if call.get("outcome") == "success" and not call.get("idempotent")
                and call.get("provider") not in RUNTIME_TOOLS
            ] + found
        return found

    async def _left_open(
        self, earlier: list[BackgroundRun], record_of: RecordOf, store: Any, keep_refusals: bool
    ) -> list[dict[str, Any]] | None:
        """Each run is handed what the one before left open and passes on what
        it does not settle, so the latest run with a record has it all."""
        for previous in earlier[:LOOK_BACK]:
            record = await record_of(previous)
            if record is not None:
                # A task's completed run ends its work, and with it what was
                # settled about it. The run after a failed one has the same work:
                # it paid again what a check had found done (a review, 2026-12-30).
                same_work = keep_refusals or previous.status != RunStatus.COMPLETED
                return await unsettled_calls(record, store, keep_refusals=same_work)
        return None


def _not_noted(calls: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """The calls that no saved note tells of. A note tells of what was done
    since the one before. When that one wasn't saved and the agent went on, the
    next note told of the next thing only, and the first was done twice (an hour
    with faults, 2026-12-30). A note right after one that failed is that one again."""
    unsaid: list[list[dict[str, Any]]] = [[]]
    failed = False
    for call in calls:
        if call.get("provider") != "goal" or call["tool_name"] != "note_progress":
            unsaid[-1].append(call)
        elif call.get("outcome") == "success":
            told_of = unsaid.pop()
            if failed and not told_of and unsaid:
                unsaid.pop()
            unsaid.append([])
            failed = False
        else:
            failed = True
            if unsaid[-1]:
                unsaid.append([])
    return [call for part in unsaid for call in part]


def with_answers(
    calls: list[dict[str, Any]], answers: list[LostCallAnswer]
) -> list[dict[str, Any]]:
    """Lost calls with what somebody said of them. ``happened`` False: it is no
    lost call any more, whatever was answered about it before."""
    said = {answer.tool_call_id: answer for answer in answers}  # the last word counts
    found = []
    for call in calls:
        answer = said.get(call["tool_call_id"])
        if answer is not None:
            call = {**call, "happened": answer.happened}
            if answer.happened and not is_known_done(answers_on(call)):
                call[ANSWERS] = [
                    *answers_on(call),
                    {
                        "decision": "deny", "by": answer.by, "digest": call.get("arguments_digest"),
                        "earlier_run": True, "happened": True,
                    },
                ]
        found.append(call)
    return found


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
            or call.get("happened") is not None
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
    done: list[dict[str, Any]] | None = None,
) -> str:
    """Why this run started, how late, how the last one ended, and what it left.
    ``said`` has the last word on what earlier runs wrote themselves."""
    now = now or utc_now()
    lines = [
        "Wake-up note:",
        f"- It is {_time(now)}. {_why(run, now)}",
        f"- {_how_it_ended(previous, said)}",
    ]
    if done:
        lines.append(
            "- These calls of earlier runs worked, whatever you recorded. Make one again only if it has to happen again:"
        )
        lines += [
            f"  - {call['tool_name']}{_arguments(call, said)}{_at(call.get('at'))}" for call in done[-DONE_SHOWN:]
        ]
        # Ten of forty invitations were left out without a word (a review, 2026-12-30).
        if more := Counter(call["tool_name"] for call in done[:-DONE_SHOWN]):
            names = ", ".join(f"{name} ({count})" for name, count in more.items())
            lines.append(f"  - and {more.total()} before these: {names}. Look them up before you make such a call.")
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


def _arguments(call: dict[str, Any], said: Callable[[str], str]) -> str:
    arguments = call.get("arguments")
    if arguments is None:
        return ""
    # Each on its own: a long text hid whom the mail went to.
    if isinstance(arguments, dict):
        arguments = {
            key: _short(value if isinstance(value, str) else json.dumps(value, default=str, ensure_ascii=False), _VALUE_SHOWN)
            if len(str(value)) > _VALUE_SHOWN else value
            for key, value in arguments.items()
        }
    return f" {said(_short(json.dumps(arguments, default=str, ensure_ascii=False), _ARGUMENTS_SHOWN))}"


def _at(when: str | None) -> str:
    return f", at {_time(datetime.fromisoformat(when))}" if when else ""


def _lost(call: dict[str, Any], said: Callable[[str], str]) -> str:
    shown = _arguments(call, said)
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


def _short(text: str | None, at_most: int = _SHOWN) -> str:
    line = " ".join(str(text or "").split())
    return line if len(line) <= at_most else line[: at_most - 3] + "..."
