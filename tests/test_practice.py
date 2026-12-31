"""Practice does a finished run again and nothing real happens: every tool answers
from what was saved the first time (core/practice.py)."""

from __future__ import annotations

import asyncio
import json
import os

import pytest

from omnicoreagent import OmniCoreAgent, ToolRegistry
from omnicoreagent.core.budgets import BudgetLedger, budget_key
from omnicoreagent.core.model_protocol import ModelTurn, ToolRequest
from omnicoreagent.core.practice import (
    NOTHING_SAVED, NotForPractice, PracticeOnly, as_it_was, current_practice, practise,
)
from omnicoreagent.core.skills.lessons import LearnedSkill
from omnicoreagent.core.token_usage import Usage
from test_run_state import BACKENDS

DATE = LearnedSkill("give-the-date", "When someone asks about an order", "Always give the delivery date.")


class Clerk:
    """Answers questions about an order. It follows a skill that it finds in its
    catalog, and reads it first, as a model does. ``odd`` changes what it does."""

    def __init__(self, odd=None, price=None):
        self.odd, self.price, self.asked = odd, price, []

    def estimate_cost(self, usage):
        return self.price

    async def llm_call(self, messages, tools=None, **kwargs):
        messages = [m if isinstance(m, dict) else m.model_dump() for m in messages]
        self.asked.append(messages)
        if self.odd is not None and (turn := self.odd(messages)) is not None:
            return self._turn(turn)
        system, done = str(messages[0]["content"]), [m for m in messages if m["role"] == "tool"]
        steps = [("lookup", {"order": "5"})]
        if "name: give-the-date" in system:
            steps.insert(0, ("read_skill_file", {"skill_name": "give-the-date", "file_path": "SKILL.md"}))
        found = " ".join(str(m["content"]) for m in done)
        text = "It comes on Friday" if "Always give the delivery date" in found and "Friday" in found else "It is on its way"
        steps.append(("send", {"to": "ada", "text": text}))
        if len(done) < len(steps):
            return self._turn([(f"c{len(messages)}", *steps[len(done)])])
        return self._turn(text)

    def _turn(self, turn):
        usage = Usage(requests=1, request_tokens=10, response_tokens=2, total_tokens=12)
        if isinstance(turn, str):
            return ModelTurn(content=turn, finish_reason="stop", usage=usage)
        calls = tuple(ToolRequest(call_id, name, json.dumps(arguments)) for call_id, name, arguments in turn)
        return ModelTurn(tool_calls=calls, finish_reason="tool_calls", usage=usage)

    async def llm_stream(self, messages, tools=None):
        yield {"type": "turn_complete", "turn": await self.llm_call(messages, tools)}


async def _agent(model=None, *, store=None, real=None, **config):
    """An agent whose tools note in ``real`` whatever they really did."""
    tools, real = ToolRegistry(), [] if real is None else real

    @tools.register_tool("lookup", description="Looks up an order.", idempotent=True)
    def lookup(order: str) -> dict:
        real.append(f"lookup {order}")
        return {"order": order, "delivery_date": "Friday"}

    @tools.register_tool("send", description="Sends an email.")
    def send(to: str, text: str) -> dict:
        real.append(f"send {to}")
        return {"sent_to": to}

    agent = OmniCoreAgent(
        name="support", system_instruction="Answer questions about orders.", local_tools=tools,
        model_config={"provider": "openai", "model": "gpt-5.4-mini", "api_key": "k"},
        agent_config={"guardrail_mode": "off", "enable_workspace_files": False, **config},
    )
    await agent.initialize()
    agent.llm_connection = model or Clerk()
    if store is not None:
        agent.memory_router.memory_store = store
    return agent, real


async def _worked(agent, query="where is order 5?", session="s1", **options):
    """A run done for real, and its record."""
    result = await agent.run(query, session_id=session, **options)
    return await agent.get_run(result["run_id"]) or await agent.memory_router.get_run_state(result["run_id"])


# --- nothing real happens ------------------------------------------------------------


@pytest.mark.asyncio
@pytest.mark.parametrize("kind", sorted(BACKENDS))
async def test_a_past_run_is_done_again_and_nothing_real_happens(kind, tmp_path):
    session = f"s_{os.urandom(4).hex()}"
    agent, real = await _agent(store=BACKENDS[kind](tmp_path))
    record = await _worked(agent, session=session)
    assert real == ["lookup 5", "send ada"]
    said = await agent.get_session_history(session)
    again = await practise(agent, record)
    assert real == ["lookup 5", "send ada"], "practice did something"
    assert (again.status, again.answer, again.counts) == ("completed", "It is on its way", True)
    assert [(c.tool, c.answered) for c in again.calls] == [("lookup", "the saved answer"), ("send", "the saved answer")]
    assert again.called("lookup")[0].result == {"order": "5", "delivery_date": "Friday"}
    # And nothing of it is in the agent's own memory, or its traces.
    assert await agent.get_session_history(session) == said
    states = await agent.memory_router.list_run_states(limit=1000)
    assert not [s for s in states if str(s["session_id"]).startswith("practice_")]
    assert len(await agent.telemetry_store.list_traces()) == 1


@pytest.mark.asyncio
async def test_a_skill_that_is_only_tried_changes_what_the_agent_does(tmp_path, monkeypatch):
    # A skill on disk of an agent that doesn't use skills stays out of it.
    monkeypatch.chdir(tmp_path)
    (tmp_path / ".agents/skills/other").mkdir(parents=True)
    (tmp_path / ".agents/skills/other/SKILL.md").write_text("---\nname: other\ndescription: d\n---\nx")
    agent, real = await _agent()
    record = await _worked(agent)
    tried = await practise(agent, record, lessons=[DATE])
    assert tried.answer == "It comes on Friday" and tried.skills_read == ["give-the-date"]
    (sent,) = tried.called("send")
    assert sent.arguments["text"] == "It comes on Friday" and sent.answered == "like it"
    assert real == ["lookup 5", "send ada"]
    assert "name: other" not in str(agent.llm_connection.asked[-1][0]["content"])
    # The agent itself knows nothing of it.
    assert agent.agent.skill_manager is None and not agent.agent_config.get("enable_agent_skills")
    assert (await practise(agent, record)).answer == "It is on its way"
    assert (await agent.run("where is order 5?", session_id="s2"))["response"] == "It is on its way"


@pytest.mark.asyncio
async def test_the_agents_own_skills_are_there_in_practice_too(tmp_path):
    (tmp_path / "give-the-date").mkdir()
    (tmp_path / "give-the-date/SKILL.md").write_text(DATE.text)
    agent, real = await _agent(enable_agent_skills=True, skills_dir=str(tmp_path))
    record = await _worked(agent)
    again = await practise(agent, record)
    assert again.answer == "It comes on Friday" and again.skills_read == ["give-the-date"]
    other = LearnedSkill("give-the-date", "d", "Say little.")
    assert (await practise(agent, record, lessons=[other])).answer == "It comes on Friday", "a lesson took their name"


@pytest.mark.asyncio
async def test_a_worker_does_not_get_what_its_lead_learned():
    """And the run says which lessons it had."""
    worker, _ = await _agent()
    worker.name = "helper"

    def odd(messages):
        done = [m for m in messages if m["role"] == "tool"]
        return "done" if done else [("d1", "delegate_helper", {"query": "where is order 5?"})]

    lead, _ = await _agent(Clerk(odd))
    lead.sub_agents = [worker]

    async def learned(record):
        return (DATE,)

    lead._lessons_of = learned
    record = await _worked(lead, "ask")
    assert record["lessons"] == [{"name": "give-the-date", "version": 1}]
    assert "name: give-the-date" in str(lead.llm_connection.asked[0][0]["content"])
    assert worker.llm_connection.asked and "give-the-date" not in str(worker.llm_connection.asked)


@pytest.mark.asyncio
async def test_a_tool_that_would_run_some_other_way_is_stopped():
    from omnicoreagent.core.practice import Practice, _practising
    from omnicoreagent.core.tools.tool_executor import ToolExecutor

    class Handler:
        async def call(self, name, arguments):
            raise AssertionError("it ran")

    with _practising(Practice([])):
        with pytest.raises(PracticeOnly):
            await ToolExecutor(Handler()).execute("send", {})
    assert current_practice() is None


@pytest.mark.asyncio
async def test_programs_workers_and_files_are_answered_too(tmp_path):
    """What the agent starts by itself does nothing either: a file isn't written,
    and no worker starts."""
    def odd(messages):
        done = [m for m in messages if m["role"] == "tool"]
        steps = [
            ("write_file", {"path": "note.txt", "content": "x"}), ("run_code", {"code": "send('ada','x')"}),
            ("spawn_subagents", {"subagents": [{"name": "w", "role": "r", "task": "send it", "output_path": "o.md"}]}),
        ]
        return [(f"c{len(done)}", *steps[len(done)])] if len(done) < len(steps) else "done"

    agent, real = await _agent(
        enable_workspace_files=True, enable_subagents=True, code_mode={"enabled": True}, workspace_config={"workspace_dir": str(tmp_path / "ws")},
    )
    record = await _worked(agent)
    agent.llm_connection = model = Clerk(odd)
    again = await practise(agent, record)
    assert [c.answered for c in again.calls] == ["nothing saved"] * 3 and not again.counts
    assert NOTHING_SAVED in str(model.asked[-1]), "the agent is told"
    assert real == ["lookup 5", "send ada"] and not list((tmp_path / "ws").rglob("note.txt"))


@pytest.mark.asyncio
async def test_what_a_policy_asks_a_person_is_not_asked_in_practice():
    from test_uncertain_repeat_asks import _agent as _payer, call

    agent, ledger = await _payer([call("c1")], "paid", rules={"ask": "pay"})
    asked = await agent.run("pay order 1", session_id="s")
    await agent.resolve_approval(asked["run_id"], asked["approvals"][0]["approval_id"], decision="approve", approver="ada")
    assert (await agent.resume(asked["run_id"]))["response"] == "paid"
    record = await agent.memory_router.get_run_state(asked["run_id"])
    paid = list(ledger)
    agent.llm_connection.turns = [[call("c9")], "paid"]
    again = await practise(agent, record)
    assert again.status == "completed" and ledger == paid and again.calls[0].answered == "the saved answer"


# --- what it is told ------------------------------------------------------------------


@pytest.mark.asyncio
async def test_the_same_call_gets_its_answers_in_their_order_and_a_failure_stays_one():
    tools, answers = ToolRegistry(), iter([RuntimeError("503"), {"n": 1}, {"n": 2}])

    @tools.register_tool("poll", description="Polls.", idempotent=True)
    def poll() -> dict:
        answer = next(answers)
        if isinstance(answer, Exception):
            raise answer
        return answer

    def odd(messages):
        done = [m for m in messages if m["role"] == "tool"]
        return [(f"c{len(done)}", "poll", {})] if len(done) < polls else "done"

    agent, _ = await _agent(Clerk(odd))
    agent.local_tools = tools
    polls = 3
    record = await _worked(agent)
    polls = 4
    again = await practise(agent, record)
    assert [(c.status, c.result) for c in again.calls] == [
        ("error", None), ("success", {"n": 1}), ("success", {"n": 2}), ("success", {"n": 2}),
    ]


@pytest.mark.asyncio
async def test_a_question_about_something_else_has_no_answer():
    def odd(messages):
        if not any(m["role"] == "tool" for m in messages):
            return [("c1", "lookup", {"order": "6"})]
        return "sorry"

    agent, _ = await _agent()
    record = await _worked(agent)
    agent.llm_connection = Clerk(odd)
    again = await practise(agent, record)
    (asked,) = again.calls
    assert (asked.answered, asked.status, asked.result) == ("nothing saved", "error", None)
    assert again.off_the_record == 1 and not again.counts


@pytest.mark.asyncio
async def test_it_starts_from_what_the_run_knew_then_and_on_that_day():
    agent, _ = await _agent()
    await agent.run("I am ada", session_id="s1")
    record = await _worked(agent, "where is order 5?")
    await agent.run("a later message", session_id="s1")
    record["request"]["at"] = "2026-12-24T09:30:00+00:00"
    agent.llm_connection.asked.clear()
    await practise(agent, record)
    first = [m for m in agent.llm_connection.asked[0] if m["role"] != "system"]
    assert any("I am ada" in str(m["content"]) for m in first) and "a later message" not in str(first)
    assert "2026-12-24 09:30:00 UTC" in first[-1]["content"] and "where is order 5?" in first[-1]["content"]


# --- what can't be practised on, and what goes wrong -----------------------------------


@pytest.mark.asyncio
async def test_some_runs_are_not_for_practice():
    agent, _ = await _agent()
    record = await _worked(agent)
    for change, why in (
        ({"status": "awaiting_approval"}, "awaiting_approval"), ({"status": "running"}, "running"),
        ({"request": {"content": " "}}, "request"), ({"context": {"history": None, "messages": []}}, "before it began"),
        ({"tool_calls": [{"tool_call_id": "x", "tool_name": "spawn_subagents", "provider": "subagent"}]}, "other agents"),
    ):
        with pytest.raises(NotForPractice, match=why):
            await practise(agent, {**record, **change})
    with pytest.raises(NotForPractice):
        await practise(agent, None)


@pytest.mark.asyncio
async def test_a_model_that_fails_or_hangs_ends_the_practice_and_it_does_not_count():
    agent, real = await _agent()
    record = await _worked(agent)

    def fails(messages):
        raise RuntimeError("the model is down")

    agent.llm_connection = Clerk(fails)
    failed = await practise(agent, record)
    assert failed.status == "failed" and not failed.counts

    class Hangs(Clerk):
        async def llm_call(self, messages, tools=None, **kwargs):
            await asyncio.sleep(60)

    agent.llm_connection = Hangs()
    late = await asyncio.wait_for(practise(agent, record, timeout_seconds=0.3), 10)
    assert late.status != "completed" and not late.counts
    whole = asyncio.create_task(practise(agent, record))
    await asyncio.sleep(0.3)
    whole.cancel()
    with pytest.raises(asyncio.CancelledError):
        await asyncio.wait_for(whole, 10)
    assert real == ["lookup 5", "send ada"]


@pytest.mark.asyncio
async def test_a_past_run_reads_as_practice_does():
    agent, _ = await _agent()
    was = as_it_was(await _worked(agent, user_id="ada"))
    assert (was.practised, was.answer, was.status, was.user_id) == (False, "It is on its way", "completed", "ada")
    assert [c.tool for c in was.calls] == ["lookup", "send"] and was.called("lookup")[0].result["delivery_date"] == "Friday"


# --- what it costs ---------------------------------------------------------------------


@pytest.mark.asyncio
@pytest.mark.parametrize("kind", sorted(BACKENDS))
async def test_its_budget_is_kept_in_the_agents_memory_and_ends_it(kind, tmp_path):
    lesson = f"lesson_{os.urandom(4).hex()}"
    agent, _ = await _agent(store=BACKENDS[kind](tmp_path))
    record = await _worked(agent, session=lesson)
    budgets = [{"goal_id": lesson, "limits": [{"meter": "model_calls", "limit": 5, "on_exhausted": "terminate"}]}]
    first = await practise(agent, record, budgets=budgets)
    assert first.status == "completed" and first.termination_reason != "budget_exhausted"
    ledger, key = BudgetLedger(agent.memory_router), budget_key("goal", lesson, "total")
    assert (await ledger.usage(key))["model_calls"] == 3
    second = await practise(agent, record, budgets=budgets)
    assert second.termination_reason == "budget_exhausted" and not second.counts
    assert (await ledger.usage(key))["model_calls"] == 5 and not any((await ledger.reserved(key)).values())


@pytest.mark.asyncio
async def test_practice_from_inside_a_run_is_no_part_of_that_run():
    agent, real = await _agent()
    record = await _worked(agent)
    lead_tools, seen = ToolRegistry(), []

    @lead_tools.register_tool("try_it", description="Tries.")
    async def try_it() -> dict:
        seen.append(await practise(agent, record))
        return {"ok": True}

    lead, _ = await _agent(Clerk(lambda m: "done" if any(x["role"] == "tool" for x in m) else [("t1", "try_it", {})]))
    lead.local_tools = lead_tools
    done = await _worked(lead, "try")
    assert seen[0].answer == "It is on its way" and real == ["lookup 5", "send ada"]
    assert [c["tool_name"] for c in done["tool_calls"]] == ["try_it"]


@pytest.mark.asyncio
async def test_practice_leaves_the_real_agents_workers_as_they_are():
    """The copy's own factory of workers took the place of the real one in the list of
    tools they shared (2026-12-30)."""
    agent, _ = await _agent(enable_subagents=True)
    record = await _worked(agent)
    before = dict(agent.local_tools.tools)
    await practise(agent, record)
    assert agent.local_tools.tools == before and all(agent.local_tools.tools[name] is tool for name, tool in before.items())


@pytest.mark.asyncio
async def test_practice_writes_no_payload_files_and_is_no_run_in_the_counters(tmp_path, monkeypatch):
    from omnicoreagent.core.metrics import COUNTERS
    from omnicoreagent.core.telemetry.redaction import TelemetryConfig

    monkeypatch.chdir(tmp_path)
    agent, _ = await _agent()
    record = await _worked(agent)
    agent.telemetry_config = TelemetryConfig(storage="memory", offload_large_payloads=True)
    files = sorted(tmp_path.rglob("*"))

    def runs():
        return [line for line in COUNTERS.prometheus_lines() if "omniserve_runs_finished_total" in line]

    before = runs()
    await practise(agent, record)
    assert sorted(tmp_path.rglob("*")) == files and runs() == before
