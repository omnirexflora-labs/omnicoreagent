"""Practice: a finished run, done again with nothing real happening.

An agent's instructions can be tried on work it has already done. The same request
goes to the same model with the same history, and every tool call is answered from
what was saved the first time. No tool runs: no email leaves, and nothing is looked
up. What the agent answered, and what it tried to do, says whether the change helped.

The one guard that this rests on is ``current_practice()``: the runner that every tool
call passes answers from it, and the executor behind it refuses to run a tool while
there is one.
"""

from __future__ import annotations

import asyncio
import contextvars
import copy
import json
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass, field, replace
from datetime import datetime
from typing import Any

from omnicoreagent.core.skills.lessons import LearnedSkill, lessons_beside, with_lessons

# Statuses of a run whose work is over, with a record of all it did.
_FINISHED = frozenset({"completed", "failed", "blocked", "timeout", "cancelled"})
NOTHING_SAVED = (
    "This is practice: nothing was done, and there is no saved answer for this call. "
    "Go on with what you know."
)
LIKE_IT = "This is practice: nothing was done. The data is what {tool} answered to other arguments: {arguments}"


class NotForPractice(ValueError):
    """This run can't be practised on; the message says why."""


class PracticeOnly(RuntimeError):
    """A tool was about to run for real in a practice run."""


@dataclass
class TriedCall:
    """One tool call the agent made in practice."""

    tool: str
    arguments: dict[str, Any]
    # What it was told: the answer of the same call, the answer that the same tool
    # gave to another call ("like it"), or that there is none ("nothing saved").
    answered: str
    status: str
    result: Any = None


@dataclass
class PracticeRun:
    """What the agent did with a past request. Your function judges it.

    For the past run itself, ``practised`` is False and ``calls`` are the real ones.
    """

    run_id: str
    request: str
    answer: str
    status: str
    calls: list[TriedCall] = field(default_factory=list)
    practised: bool = True
    user_id: str | None = None
    session_id: str | None = None
    # The skills whose instructions it read.
    skills_read: list[str] = field(default_factory=list)
    usage: dict[str, Any] = field(default_factory=dict)
    cost_usd: float | None = None
    # Why it ended, when the budget it was given ran out: ``budget_exhausted``.
    termination_reason: str | None = None

    @property
    def off_the_record(self) -> int:
        """Calls that had no saved answer."""
        return sum(call.answered == "nothing saved" for call in self.calls)

    @property
    def counts(self) -> bool:
        """Whether this says anything about the agent: not when it ended early, or
        when most of what it asked had no saved answer."""
        return self.status == "completed" and 2 * self.off_the_record <= len(self.calls)

    def called(self, tool: str) -> list[TriedCall]:
        """The calls of one tool, in order."""
        return [call for call in self.calls if call.tool == tool]


@dataclass
class _Saved:
    tool: str
    arguments: dict[str, Any]
    result: dict[str, Any]
    reads_only: bool
    used: bool = False


def _same(one: Any, other: Any) -> bool:
    return json.dumps(one, sort_keys=True, default=str) == json.dumps(other, sort_keys=True, default=str)


class Practice:
    """The saved answers of one past run, and what the agent asked in practice."""

    def __init__(self, saved: list[_Saved], skills: dict[str, str] | None = None) -> None:
        self._saved = saved
        # The SKILL.md of each skill in the catalog, the one that is tried too.
        self._skills = skills or {}
        self.calls: list[TriedCall] = []
        self.skills_read: list[str] = []

    def answer(self, tool: str, arguments: Any) -> dict[str, Any]:
        arguments = dict(arguments) if isinstance(arguments, dict) else {}
        envelope = {"tool_name": tool, "args": arguments}
        if tool == "read_skill_file" and arguments.get("file_path") == "SKILL.md":
            name = str(arguments.get("skill_name"))
            if name in self._skills:
                self.skills_read.append(name)
                return {**envelope, "status": "success", "data": self._skills[name], "message": None}
        saved, how = self._find(tool, arguments)
        if saved is None:
            result = {**envelope, "status": "error", "data": None, "message": NOTHING_SAVED}
        else:
            saved.used = True
            result = {**copy.deepcopy(saved.result), **envelope}
            if how == "like it":
                result["message"] = LIKE_IT.format(tool=tool, arguments=json.dumps(saved.arguments, default=str)[:500])
        self.calls.append(TriedCall(tool, arguments, how, str(result.get("status", "success")), result.get("data")))
        return result

    def _find(self, tool: str, arguments: dict[str, Any]) -> tuple[_Saved | None, str]:
        mine = [item for item in self._saved if item.tool == tool]
        same = [item for item in mine if _same(item.arguments, arguments)]
        if same:
            # The first time it asks, the first answer. The last one stands after that.
            return next((item for item in same if not item.used), same[-1]), "the saved answer"
        # An action in other words, such as an email with another text, did what the
        # first one did. A tool that says it only reads has no answer to something else.
        worked = [item for item in mine if item.result.get("status") == "success" and not item.reads_only]
        if worked:
            return next((item for item in worked if not item.used), worked[-1]), "like it"
        return None, "nothing saved"


_practice: ContextVar[Practice | None] = ContextVar("omnicoreagent_practice", default=None)


def current_practice() -> Practice | None:
    return _practice.get()


@contextmanager
def _practising(practice: Practice):
    token = _practice.set(practice)
    try:
        yield practice
    finally:
        _practice.reset(token)


# --- a past run ----------------------------------------------------------------------


# A goal's own tools can be repeated safely, and still write something: a note in
# other words is the same act.
_WRITES_SAFELY = frozenset({"note_progress", "set_next_wakeup", "create_goal", "stop_goal"})


def _calls_of(record: dict[str, Any]) -> list[_Saved]:
    """Each call the model made in this run, with the answer it was given."""
    known = {call["tool_call_id"]: call for call in record.get("tool_calls") or []}
    messages = (record.get("context") or {}).get("messages") or []
    answers = {}
    for message in messages:
        if message.get("role") == "tool":
            answers[(message.get("metadata") or {}).get("tool_call_id")] = message.get("content")
    found = []
    for message in messages:
        for call in (message.get("metadata") or {}).get("tool_calls") or []:
            if call["id"] not in answers:
                continue  # it was cut off, and nobody knows what it did
            function = call.get("function") or {}
            try:
                arguments = json.loads(function.get("arguments") or "{}")
                result = json.loads(answers[call["id"]])
            except (TypeError, ValueError):
                continue
            if not isinstance(arguments, dict) or not isinstance(result, dict):
                continue
            entry = known.get(call["id"]) or {}
            tool = str(result.get("tool_name") or function.get("name"))
            found.append(
                _Saved(
                    tool=tool, arguments=arguments, result=result,
                    reads_only=bool(entry.get("idempotent")) and tool not in _WRITES_SAFELY,
                )
            )
    return found


def _answer_of(record: dict[str, Any]) -> str:
    for message in reversed((record.get("context") or {}).get("messages") or []):
        if message.get("role") == "assistant" and not (message.get("metadata") or {}).get("tool_calls"):
            return str(message.get("content") or "")
    return ""


def why_not(record: dict[str, Any] | None) -> str | None:
    """Why this run can't be practised on, or None."""
    if record is None:
        return "there is no record of it"
    if record.get("status") not in _FINISHED:
        return f"it is {record.get('status')}"
    if not ((record.get("request") or {}).get("content") or "").strip():
        return "its request wasn't kept"
    if (record.get("context") or {}).get("history") is None:
        return "it ended before it began its work"
    if any(call.get("provider") == "subagent" or call.get("tool_name") == "spawn_subagents" for call in record.get("tool_calls") or []):
        return "it gave work to other agents"
    return None


def as_it_was(record: dict[str, Any]) -> PracticeRun:
    """The past run itself, in the form your function judges."""
    return PracticeRun(
        run_id=record["run_id"], request=str((record.get("request") or {}).get("content") or ""),
        answer=_answer_of(record), status=str(record.get("status")), practised=False,
        calls=[
            TriedCall(c.tool, c.arguments, "the saved answer", str(c.result.get("status", "success")), c.result.get("data"))
            for c in _calls_of(record)
        ],
        user_id=record.get("user_id"), session_id=record.get("session_id"), usage=dict(record.get("usage") or {}),
    )


# --- doing it again ------------------------------------------------------------------


def _stand_in(agent: Any) -> Any:
    """The same agent with nothing of the real one to write to: its own memory, its
    own traces, no exporters, no goal, and no clean-up."""
    from omnicoreagent.core.memory_store.memory_router import MemoryRouter
    from omnicoreagent.core.sessions import SessionsInUse
    from omnicoreagent.core.telemetry.store import InMemoryTelemetryStore

    twin = copy.copy(agent)
    twin.memory_router = MemoryRouter("in_memory")
    twin.telemetry_store = InMemoryTelemetryStore()
    twin.telemetry_recorder = twin.telemetry_stream = twin.telemetry_payload_store = None
    twin.telemetry_exporters = []
    twin._sessions_in_use = SessionsInUse()
    twin._active_run_ids, twin._fresh_run_ids, twin._claim_heartbeats = set(), set(), {}
    twin._conversation_tools = twin._resume_in_background = twin._goals_over_before = twin._on_run_over = None
    twin._telemetry_retention_next = twin._run_retention_next = twin._tool_result_retention_next = float("inf")
    twin._tool_result_clean_up = twin._subagent_factory = twin._cumulative_usage = None
    # Its own list of tools: a new factory of workers puts its tool in the list, and
    # would have taken the real agent's place there (2026-12-30).
    if callable(getattr(agent.local_tools, "copy", None)):
        twin.local_tools = agent.local_tools.copy()
    if getattr(agent.telemetry_config, "offload_large_payloads", False):
        # That would write files, beside the real agent's.
        twin.telemetry_config = replace(agent.telemetry_config, offload_large_payloads=False)
    twin.agent_config = copy.deepcopy(agent.agent_config)
    # A saved answer is as the model saw it. It isn't saved to the workspace again.
    offload = twin.agent_config.get("tool_offload")
    if isinstance(offload, dict):
        offload.update(threshold_tokens=10**9, threshold_bytes=10**12, retention_days=None)
    twin._initialized = False
    return twin


def _these(lessons: tuple[LearnedSkill, ...]):
    async def of(record: dict[str, Any]) -> tuple[LearnedSkill, ...]:
        return lessons

    return of


def _skill_texts(agent: Any, lessons: tuple[LearnedSkill, ...]) -> dict[str, str]:
    """The SKILL.md of every skill that is in the catalog."""
    manager = agent.agent.skill_manager
    with with_lessons(lessons):
        texts = {name: lesson.text for name, lesson in lessons_beside(manager).items()}
    for name, metadata in (manager.skills if manager is not None else {}).items():
        try:
            texts[name] = (metadata.path / "SKILL.md").read_text(encoding="utf-8")
        except OSError:
            continue
    return texts


async def practise(
    agent: Any,
    record: dict[str, Any],
    *,
    lessons: tuple[LearnedSkill, ...] | list[LearnedSkill] = (),
    tools: list[Any] | None = None,
    budgets: list[dict[str, Any]] | None = None,
    timeout_seconds: float | None = 300.0,
) -> PracticeRun:
    """Do one finished run of ``agent`` again, with ``lessons`` in its catalog, and no
    tool run for real. ``tools`` are the ones that run had besides the agent's own, a
    goal's say. ``budgets`` are counted in the agent's own memory."""
    if (reason := why_not(record)) is not None:
        raise NotForPractice(f"Run {(record or {}).get('run_id')} can't be practised on: {reason}")
    if not agent._initialized:
        await agent.initialize()
    return await _apart(
        _practise(agent, record, tuple(lessons), list(tools or []), list(budgets or []), timeout_seconds)
    )


async def _apart(work: Any) -> Any:
    """In a context of its own: practice from inside a run is no part of that run, of
    its budgets or of its trace."""
    task = asyncio.create_task(work, context=contextvars.Context())
    try:
        return await asyncio.shield(task)
    except asyncio.CancelledError:
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)
        raise


async def _practise(
    agent: Any, record: dict[str, Any], lessons: tuple[LearnedSkill, ...], tools: list[Any],
    budgets: list[dict[str, Any]], timeout_seconds: float | None,
) -> PracticeRun:
    from omnicoreagent.core.budgets import BudgetLedger
    from omnicoreagent.core.runtime.deadline import run_with_timeout
    from omnicoreagent.core.work import WorkContext, working_on

    twin = _stand_in(agent)
    await twin.initialize()
    twin.llm_connection, twin.mcp_client = agent.llm_connection, agent.mcp_client
    twin._lessons_of = _these(lessons)
    if budgets:
        twin._budget_ledger_of_goals = BudgetLedger(agent.memory_router)
    practice = Practice(_calls_of(record), _skill_texts(twin, lessons))
    request = record["request"]
    if request.get("at"):
        asked_at = datetime.fromisoformat(request["at"])
        twin.agent.prompt_context_builder.clock = lambda: asked_at
    session = f"practice_{record['run_id']}"
    for message in record["context"]["history"]:
        await twin.memory_router.store_message(
            message.get("role"), message.get("content"),
            dict(message.get("metadata") or message.get("msg_metadata") or {}), session,
        )
    with _practising(practice), working_on(WorkContext(tools=tools, budgets=budgets)):
        try:
            result = await run_with_timeout(twin.run(request["content"], session_id=session), timeout_seconds)
        except TimeoutError:
            result = {"status": "timeout"}
    return await _what_came_of(twin, result, record, session, practice)


async def _what_came_of(
    twin: Any, result: dict[str, Any], record: dict[str, Any], session: str, practice: Practice
) -> PracticeRun:
    (done, *_) = await twin.memory_router.list_run_states(session_id=session) or [{}]
    summary = await twin._run_summary(done["trace_ids"][-1]) if done.get("trace_ids") else {}
    totals = (summary or {}).get("run_summary") or {}
    ended = str(done.get("status") or result.get("status"))
    return PracticeRun(
        run_id=record["run_id"], request=record["request"]["content"], answer=str(result.get("response") or ""),
        status=ended, calls=practice.calls, skills_read=practice.skills_read,
        user_id=record.get("user_id"), session_id=record.get("session_id"),
        usage=dict(done.get("usage") or {}),
        cost_usd=totals.get("estimated_cost_usd") if totals.get("cost_complete") else None,
        termination_reason=done.get("termination_reason"),
    )


async def ask_model(
    agent: Any, instruction: str, question: str, *, budgets: list[dict[str, Any]] | None = None,
    timeout_seconds: float | None = 300.0,
) -> PracticeRun:
    """Put one question to the agent's model, with another instruction and no tools.
    It is counted in ``budgets`` as practice is, and nothing of it is kept."""
    if not agent._initialized:
        await agent.initialize()
    return await _apart(_ask_model(agent, instruction, question, list(budgets or []), timeout_seconds))


async def _ask_model(
    agent: Any, instruction: str, question: str, budgets: list[dict[str, Any]], timeout_seconds: float | None,
) -> PracticeRun:
    from omnicoreagent.core.budgets import BudgetLedger
    from omnicoreagent.core.runtime.deadline import run_with_timeout
    from omnicoreagent.core.work import WorkContext, working_on

    twin = _stand_in(agent)
    twin.system_instruction, twin.local_tools, twin.mcp_tools, twin.sub_agents = instruction, None, [], []
    for name in ("enable_agent_skills", "enable_subagents", "enable_advanced_tool_use", "enable_workspace_files"):
        twin.agent_config[name] = False
    for name in ("code_mode", "workspace_memory", "agents_md", "completion_review", "governance_config"):
        twin.agent_config.pop(name, None)
    twin.agent_config["tool_offload"] = {"enabled": False}
    await twin.initialize()
    twin.llm_connection, twin.mcp_client, twin._lessons_of = agent.llm_connection, None, None
    if budgets:
        twin._budget_ledger_of_goals = BudgetLedger(agent.memory_router)
    with _practising(Practice([])), working_on(WorkContext(budgets=budgets, asked=instruction)):
        try:
            result = await run_with_timeout(twin.run(question, session_id="question"), timeout_seconds)
        except TimeoutError:
            result = {"status": "timeout"}
    return await _what_came_of(twin, result, {"run_id": "question", "request": {"content": question}}, "question", Practice([]))
