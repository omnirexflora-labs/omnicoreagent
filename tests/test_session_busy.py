"""One run at a time in a session, and a clear answer for the second message.

Found building a small persistent agent on 0.8.2 (2026-12-29). A message sent
while the agent was working in the same session raised `RuntimeError: Agent is
not in a valid state to run` (a 500 over HTTP), but only after the damage:

- it had emptied the working messages of the run in progress, which went on
  without what it had done so far, and with the refused message in its context;
- it was saved in the history, so later runs read a message that was "refused";
- two calls to the same sub-agent in one step gave the first caller the answer
  to the second one's question.

The session is now taken before anything is saved, and the refusal names the
run to steer.
"""

from __future__ import annotations

import asyncio
import json

import pytest

from omnicoreagent import OmniCoreAgent, SessionBusyError, ToolRegistry
from omnicoreagent.core.token_usage import Usage
from omnicoreagent.core.model_protocol import ModelTurn
from test_execute_tool import _MODEL
from test_run_suspend import DELETE, WRITE_AND_DELETE, RecordingModel, _agent as _governed_agent


class Slow:
    """A tool that is running until the test lets it end."""

    def __init__(self):
        self.started, self.go_on = asyncio.Event(), asyncio.Event()

    def tools(self) -> ToolRegistry:
        registry = ToolRegistry()

        @registry.register_tool("long_job")
        async def long_job() -> dict:
            """Take a while."""
            self.started.set()
            await self.go_on.wait()
            return {"result": "job done"}

        return registry


async def _agent(model, tools=None, **kwargs):
    agent = OmniCoreAgent(
        name="worker",
        system_instruction="Work.",
        model_config=_MODEL,
        local_tools=tools or ToolRegistry(),
        agent_config={"guardrail_mode": "off", "governance_config": {"enabled": False}},
        **kwargs,
    )
    await agent.initialize()
    agent.llm_connection = model
    return agent


async def _working():
    """An agent in the middle of a run in session "s"."""
    slow = Slow()
    model = RecordingModel([("t1", "long_job", "{}")], "finished the long thing", "next answer")
    agent = await _agent(model, slow.tools())
    run = asyncio.create_task(agent.run("do the long thing", session_id="s", run_id="run_live"))
    await asyncio.wait_for(slow.started.wait(), 10)
    return agent, model, slow, run


def _said(messages):
    return json.dumps(messages, default=str)


@pytest.mark.asyncio
async def test_a_second_message_is_refused_and_leaves_no_trace_of_itself():
    agent, model, slow, run = await _working()

    with pytest.raises(SessionBusyError) as refused:
        await agent.run("stop writing to Ada", session_id="s")
    slow.go_on.set()
    finished = await run

    assert (refused.value.session_id, refused.value.run_id) == ("s", "run_live")
    assert "steer('run_live', message)" in str(refused.value)
    assert isinstance(refused.value, RuntimeError), "what callers caught before"
    # The run in progress never saw it, and kept its own work.
    assert finished["response"] == "finished the long thing"
    last = model.calls[-1]
    assert "stop writing to Ada" not in _said(last)
    assert [m["role"] for m in last if m["role"] != "system"][-3:] == ["user", "assistant", "tool"]
    assert "job done" in _said(last)
    # Nor does the next one: a message that was refused was not received.
    await agent.run("and now?", session_id="s")
    assert "stop writing to Ada" not in _said(model.calls[-1])
    assert "stop writing to Ada" not in _said(await agent.memory_router.get_messages("s"))
    assert [r["status"] for r in await agent.list_runs(session_id="s")] == ["completed", "completed"]


@pytest.mark.asyncio
async def test_the_refused_message_can_be_steered_to_the_run_it_names():
    agent, model, slow, run = await _working()
    with pytest.raises(SessionBusyError) as refused:
        await agent.run("stop writing to Ada", session_id="s")

    await agent.steer(refused.value.run_id, "stop writing to Ada")
    slow.go_on.set()
    await run

    assert "stop writing to Ada" in _said(model.calls[-1])


@pytest.mark.asyncio
async def test_of_two_messages_at_the_same_moment_one_runs():
    agent = await _agent(RecordingModel("one answer"))

    results = await asyncio.gather(
        agent.run("first", session_id="s"), agent.run("second", session_id="s"), return_exceptions=True
    )

    assert results[0]["response"] == "one answer"
    assert isinstance(results[1], SessionBusyError)
    assert len(await agent.list_runs(session_id="s")) == 1


@pytest.mark.asyncio
async def test_another_session_is_not_busy_and_the_agent_says_which_run_has_one():
    agent, model, slow, run = await _working()
    model.turns.insert(0, "hello from the other session")

    assert agent.active_run_id("s") == "run_live"
    assert agent.active_run_id("other") is None
    other = await agent.run("hello", session_id="other")
    assert other["response"] == "hello from the other session"

    slow.go_on.set()
    await run
    assert agent.active_run_id("s") is None


@pytest.mark.asyncio
@pytest.mark.parametrize("ending", ["cancelled", "failed"])
async def test_a_run_that_ends_badly_frees_its_session(ending):
    agent, model, slow, run = await _working()
    if ending == "cancelled":
        run.cancel()
        with pytest.raises(asyncio.CancelledError):
            await run
    else:
        model.turns.clear()  # its next model call raises
        slow.go_on.set()
        await asyncio.gather(run, return_exceptions=True)

    assert agent.active_run_id("s") is None
    model.turns[:] = ["fine again"]
    assert (await agent.run("hello", session_id="s"))["response"] == "fine again"


@pytest.mark.asyncio
async def test_the_same_run_started_twice_is_not_a_second_message():
    agent, _model, slow, run = await _working()

    with pytest.raises(ValueError, match="run_live is already running"):
        await agent.run("do the long thing", session_id="s", run_id="run_live")

    slow.go_on.set()
    assert (await run)["status"] == "success"


@pytest.mark.asyncio
async def test_a_paused_run_cannot_cut_into_the_run_that_has_its_session(tmp_path):
    """A run waiting for a person does not hold its session. Resuming it while
    another run works there is refused, and it can be resumed afterwards."""
    model = RecordingModel(WRITE_AND_DELETE, DELETE)
    agent = await _governed_agent(tmp_path, model)
    paused = await agent.run("tidy up", session_id="s")
    (approval,) = paused["approvals"]
    await agent.resolve_approval(paused["run_id"], approval["approval_id"], decision="deny", approver="bob")
    thinking, answer = asyncio.Event(), asyncio.Event()

    async def slow_call(messages, tools=None, **kwargs):
        thinking.set()
        await answer.wait()
        return ModelTurn(content="ok", finish_reason="stop", usage=Usage(requests=1))

    agent.llm_connection = type("Slow", (), {"llm_call": staticmethod(slow_call), "estimate_cost": lambda *_: None})()
    chat = asyncio.create_task(agent.run("a question", session_id="s"))
    await asyncio.wait_for(thinking.wait(), 10)

    with pytest.raises(SessionBusyError):
        await agent.resume(paused["run_id"])
    assert await agent.claim_orphaned_runs(decided_grace_seconds=0) == [], "nor does the sweep try"
    assert (await agent.get_run(paused["run_id"]))["status"] == "awaiting_approval"

    answer.set()
    await chat
    assert (await agent.resume(paused["run_id"]))["status"] == "success"


@pytest.mark.asyncio
async def test_two_calls_to_one_sub_agent_each_get_their_own_answer():
    class Helper(RecordingModel):
        async def llm_call(self, messages, tools=None, **kwargs):
            await asyncio.sleep(0.02)
            asked = [m if isinstance(m, dict) else m.model_dump() for m in messages][-1]["content"]
            self.turns.append("answer to " + asked.split()[-1])
            return await super().llm_call(messages, tools, **kwargs)

    helper = await _agent(Helper())
    helper.name = "helper"
    asks = [(f"t{n}", "delegate_helper", json.dumps({"query": f"question {n}"})) for n in ("one", "two")]
    model = RecordingModel(asks, "both answered")
    lead = await _agent(model, sub_agents=[helper])

    await lead.run("ask both", session_id="s")

    told = {m["tool_call_id"]: _said(m) for m in model.calls[-1] if m.get("role") == "tool"}
    assert "answer to one" in told["tone"] and "answer to two" in told["ttwo"]


# --- over HTTP ---------------------------------------------------------------------


@pytest.mark.asyncio
@pytest.mark.parametrize("path", ["/run/sync", "/run"])
async def test_a_busy_session_is_a_409_that_names_the_run(path):
    import httpx

    from omnicoreagent import OmniServe, OmniServeConfig

    agent, _model, slow, run = await _working()
    server = OmniServe(agent, OmniServeConfig(request_timeout=10))
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=server.app), base_url="http://t") as client:
        answer = await client.post(path, json={"query": "stop writing to Ada", "session_id": "s"})
    slow.go_on.set()
    await run

    assert answer.status_code == 409, answer.text
    body = answer.json()
    assert body["error"] == "SessionBusy" and body["run_id"] == "run_live" and body["session_id"] == "s"
    assert "POST /runs/run_live/steer" in body["message"]
    assert "stop writing to Ada" not in _said(await agent.memory_router.get_messages("s"))
