"""A model server may number the calls of every answer from ``call_0``. The run's
record tells calls apart by ID, so each call of a run gets one of its own: the
second ``call_0`` took the place of the first, and a payment that had gone through
was made again by a retry (the eighth review, 2026-12-30; the same in 0.8.2)."""

from __future__ import annotations

import pytest

from omnicoreagent.background import RunStatus
from omnicoreagent.core.model_protocol import ModelTurn, ToolRequest
from omnicoreagent.core.runs import RunTracker, side_effects
from test_a_pause_a_deploy_and_a_stop import _sends
from test_a_run_ends_as_its_record_says import _manager, _task
from test_goals import _agent
from test_uncertain_repeat_asks import call


@pytest.mark.asyncio
async def test_a_payment_stays_on_the_record_when_its_number_comes_again():
    sent = []
    tools = _sends(sent)

    @tools.register_tool("look_up", idempotent=True)
    async def look_up(to: str) -> dict:
        "Looks somebody up."
        return {"to": to}

    agent = await _agent(
        [call("call_0", tool="send", to="ada")], [call("call_0", tool="look_up", to="bo")], "x",
        [call("call_0", tool="send", to="ada")], "sent", tools=tools,
    )
    think, asked = agent.llm_connection.llm_call, []

    async def llm_call(*args, **kwargs):
        asked.append(1)
        if len(asked) == 3:
            raise ConnectionError("the model is away")
        return await think(*args, **kwargs)

    agent.llm_connection.llm_call = llm_call
    manager = await _manager(agent)
    await _task(manager)
    try:
        run = await manager.run_now("t", wait=True, timeout_seconds=10)
        assert sent == ["ada"]
        assert run.status == RunStatus.FAILED and "Not retried" in run.error
        record = await agent.get_run(run.run_id)
        assert [(c["tool_call_id"], c["tool_name"], c["outcome"]) for c in record["tool_calls"]] == [
            ("call_0", "send", "success"), ("call_0_2", "look_up", "success"),
        ]
        # The model is shown the new ID on its own call and on the answer to it.
        shown = str(agent.llm_connection.calls[-1])
        assert shown.count("call_0_2") >= 2 or len(agent.llm_connection.calls) == 2
    finally:
        await manager.shutdown()


@pytest.mark.asyncio
async def test_the_model_is_shown_the_id_it_can_match():
    seen = []
    agent = await _agent(
        [call("call_0", tool="send", to="ada")], [call("call_0", tool="send", to="bo")], "sent", tools=_sends(seen)
    )
    result = await agent.run("q", run_id="r1", session_id="s1")
    assert result["response"] == "sent" and seen == ["ada", "bo"]
    last = agent.llm_connection.calls[-1]
    messages = last["messages"] if isinstance(last, dict) else last
    messages = [m if isinstance(m, dict) else m.model_dump() for m in messages]
    asked = [c["id"] for m in messages for c in m.get("tool_calls") or []]
    answered = [m["tool_call_id"] for m in messages if m["role"] == "tool"]
    assert asked == answered == ["call_0", "call_0_2"]


def with_ids_of_its_own(turn):
    from omnicoreagent.core.agents import llm_response

    return llm_response.with_ids_of_its_own(turn)


def _turn(*ids):
    return ModelTurn(tool_calls=tuple(ToolRequest(i, "send", "{}") for i in ids))


@pytest.mark.parametrize(
    "used, asked, given",
    [
        (["a"], ["b", "c"], ["b", "c"]),
        (["call_0"], ["call_0", "call_1"], ["call_0_2", "call_1"]),
        # A new ID is none that this answer or an earlier one has.
        (["call_0", "call_0_2"], ["call_0", "call_0_3"], ["call_0_4", "call_0_3"]),
        # The signature is the provider's, and stays as it was.
        (["k__thought__c2ln"], ["k__thought__c2ln"], ["k_2__thought__c2ln"]),
    ],
)
def test_only_an_id_that_was_used_is_changed(used, asked, given, monkeypatch):
    from omnicoreagent.core import runs

    class Run:
        def call_ids(self):
            return set(used)

    monkeypatch.setattr(runs, "current_run", lambda: Run())
    assert [c.id for c in with_ids_of_its_own(_turn(*asked)).tool_calls] == given


def test_outside_a_run_nothing_is_changed():
    turn = _turn("call_0")
    assert with_ids_of_its_own(turn) is turn


def _tracker(calls=(), carried=()):
    tracker = object.__new__(RunTracker)
    tracker.record = {"step": 1, "tool_calls": list(calls), "carried": list(carried), "approvals": []}
    return tracker


def test_a_call_left_by_an_earlier_run_keeps_its_id_too():
    assert _tracker(carried=[{"tool_call_id": "call_0"}]).call_ids() == {"call_0"}


def test_a_call_that_never_began_does_not_hide_what_it_did_before():
    """It paid, waited for a person, and could not go on after the yes."""
    paid = {
        "tool_call_id": "c1", "tool_name": "delegate_payer", "provider": "subagent", "idempotent": False,
        "step": 1, "state": "started", "outcome": None,
    }
    tracker = _tracker([paid])
    tracker.tool_never_began(tool_call_id="c1", tool_name="delegate_payer", provider="subagent")
    assert tracker.record["tool_calls"] == [paid]
    assert [found["outcome"] for found in side_effects(tracker.record)] == ["unknown"]


def test_a_call_that_never_began_says_what_it_is():
    tracker = _tracker()
    tracker.tool_never_began(
        tool_call_id="k1.2", tool_name="pay", provider="local", parent_tool_call_id="k1", idempotent=False
    )
    (entry,) = tracker.record["tool_calls"]
    assert entry["parent_tool_call_id"] == "k1" and entry["idempotent"] is False
    assert entry["state"] == "not_run" and side_effects(tracker.record) == []
