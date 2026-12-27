"""A repeat of a call that may already have taken effect says so to the approver.

A process died right after an approved payment. On resume the model asked to
pay again, and the second approval looked exactly like the first: nothing said
that the first payment may have gone through. A person who said yes again paid
twice (30 of 30 runs, 2026-12-27).
"""

from __future__ import annotations

import asyncio
import json

import pytest
from fastapi.testclient import TestClient

from omnicoreagent import OmniCoreAgent
from omnicoreagent.cli.headless import ApprovalPolicy, HeadlessRequest, execute_headless
from omnicoreagent.core.model_protocol import ModelTurn, ToolRequest
from omnicoreagent.core.runs import RunTracker
from omnicoreagent.core.tools.local_tools_registry import ToolRegistry
from omnicoreagent.governance import (
    ApprovalResult,
    PolicyEffect,
    PolicyRule,
    build_default_policy,
)
from omnicoreagent.serve import OmniServe, OmniServeConfig

_MODEL = {"provider": "openai", "model": "gpt-5.4-mini", "api_key": "k"}
PAY = {"order_id": "1042", "amount": 42}


class Script:
    def __init__(self, *turns):
        self.turns = list(turns)

    async def llm_call(self, messages, tools=None, **kwargs):
        turn = self.turns.pop(0) if self.turns else "done"
        if isinstance(turn, str):
            return turn
        return ModelTurn(tool_calls=tuple(turn), finish_reason="tool_calls")

    async def llm_stream(self, messages, tools=None):
        yield {"type": "turn_complete", "turn": await self.llm_call(messages, tools)}


def pay_call(call_id, **changed):
    return ToolRequest(call_id, "pay", json.dumps({**PAY, **changed}))


async def _agent(*turns, resolver=None, pay=None, name="desk"):
    tools, ledger = ToolRegistry(), []

    @tools.register_tool("pay", description="Pays for an order.")
    def default_pay(order_id: str, amount: float) -> dict:
        ledger.append(order_id)
        if pay is not None:
            return pay()
        return {"paid": amount}

    policy = build_default_policy("interactive-dev")
    policy.rules.ask.append(
        PolicyRule(
            rule_id="ask_before_pay", effect=PolicyEffect.ASK, capability="tool.local.call",
            target={"tool_name": "pay"}, reason="Payments need a person.",
        )
    )
    governance = {"enabled": True, "policy": policy}
    if resolver is not None:
        governance["approval_resolver"] = resolver
    agent = OmniCoreAgent(
        name=name, system_instruction="x", model_config=_MODEL, local_tools=tools,
        agent_config={
            "guardrail_mode": "off", "enable_workspace_files": False,
            "run_lease_seconds": 1, "governance_config": governance,
        },
    )
    await agent.initialize()
    agent.llm_connection = Script(*turns)
    return agent, ledger


async def _approve_first_then_lose_the_process(agent, run_id="r1"):
    """The first payment is approved, runs, and its process stops before the
    result is saved: the record holds the call as started, under a dead lease."""
    first = await agent.run("pay order 1042", session_id="s", run_id=run_id)
    assert first["status"] == "awaiting_approval"
    assert first["approvals"][0]["warning"] is None
    await agent.resolve_approval(
        run_id, first["approvals"][0]["approval_id"], decision="approve", approver="alice"
    )
    record = await agent.memory_router.get_run_state(run_id)
    tracker = RunTracker.from_record(agent.memory_router, record, lease_seconds=1)
    for approval in tracker.record["approvals"]:
        approval.update(status="used", decision="approve", used_at="2026-12-27T00:00:00+00:00")
    await tracker.tool_started(
        tool_call_id="c1", tool_name="pay", provider="local", arguments=PAY
    )
    await asyncio.sleep(1.2)


@pytest.mark.asyncio
async def test_the_second_approval_says_the_first_payment_may_have_gone_through():
    agent, _ = await _agent([pay_call("c1")], [pay_call("c2")], "done")
    await _approve_first_then_lose_the_process(agent)

    second = await agent.resume("r1")

    assert second["status"] == "awaiting_approval"
    (approval,) = second["approvals"]
    assert approval["tool_call_id"] == "c2"
    assert "may already have taken effect" in approval["warning"]
    assert "same arguments" in approval["warning"]
    (earlier,) = approval["earlier_calls"]
    assert earlier["tool_call_id"] == "c1"
    assert earlier["outcome"] == "unknown"
    assert earlier["same_arguments"] is True
    # A person in another process reads the record, not the run's result.
    waiting = next(
        a for a in (await agent.get_run("r1"))["approvals"] if a["status"] == "pending"
    )
    assert waiting["warning"] == approval["warning"]


@pytest.mark.asyncio
async def test_other_arguments_are_named_as_different():
    agent, _ = await _agent([pay_call("c1")], [pay_call("c2", amount=42.5)], "done")
    await _approve_first_then_lose_the_process(agent)

    (approval,) = (await agent.resume("r1"))["approvals"]

    assert "different arguments" in approval["warning"]
    assert approval["earlier_calls"][0]["same_arguments"] is False


@pytest.mark.asyncio
async def test_a_repeat_of_a_call_that_finished_says_it_already_ran():
    agent, ledger = await _agent([pay_call("c1")], [pay_call("c2")], "done")
    first = await agent.run("pay", session_id="s", run_id="r1")
    await agent.resolve_approval(
        "r1", first["approvals"][0]["approval_id"], decision="approve", approver="alice"
    )

    (approval,) = (await agent.resume("r1"))["approvals"]

    assert ledger == ["1042"]
    assert "already completed" in approval["warning"]
    assert approval["earlier_calls"][0]["outcome"] == "success"


@pytest.mark.asyncio
async def test_a_payment_that_raised_is_named_as_uncertain():
    def broken():
        raise RuntimeError("connection reset after the charge was sent")

    agent, _ = await _agent([pay_call("c1")], [pay_call("c2")], "done", pay=broken)
    first = await agent.run("pay", session_id="s", run_id="r1")
    await agent.resolve_approval(
        "r1", first["approvals"][0]["approval_id"], decision="approve", approver="alice"
    )

    (approval,) = (await agent.resume("r1"))["approvals"]

    assert "may already have taken effect" in approval["warning"]


@pytest.mark.asyncio
async def test_a_different_payment_after_a_finished_one_has_no_warning():
    agent, _ = await _agent([pay_call("c1")], [pay_call("c2", order_id="7")], "done")
    first = await agent.run("pay", session_id="s", run_id="r1")
    await agent.resolve_approval(
        "r1", first["approvals"][0]["approval_id"], decision="approve", approver="alice"
    )

    (approval,) = (await agent.resume("r1"))["approvals"]

    assert approval["warning"] is None
    assert approval["earlier_calls"] == []


@pytest.mark.asyncio
async def test_two_payments_asked_for_together_do_not_warn_about_each_other():
    agent, _ = await _agent([pay_call("c1"), pay_call("c2", order_id="7")], "done")

    result = await agent.run("pay both", session_id="s", run_id="r1")

    assert [a["warning"] for a in result["approvals"]] == [None, None]


@pytest.mark.asyncio
async def test_an_approver_that_answers_in_the_moment_is_told_too():
    seen = []

    class Approver:
        async def resolve(self, approval):
            seen.append(dict(approval.metadata))
            return ApprovalResult(
                approved=True, approval_id=approval.approval_id, resolved_by="on call"
            )

    agent, ledger = await _agent([pay_call("c1")], [pay_call("c2")], "done", resolver=Approver())
    await agent.run("pay", session_id="s", run_id="r1")

    assert ledger == ["1042", "1042"]
    assert not seen[0].get("warning")
    assert "already completed" in seen[1]["warning"]


@pytest.mark.asyncio
async def test_the_warning_shows_over_http():
    agent, _ = await _agent([pay_call("c1")], [pay_call("c2")], "done")
    await _approve_first_then_lose_the_process(agent)
    await agent.resume("r1")

    with TestClient(OmniServe(agent, config=OmniServeConfig()).app) as client:
        approvals = client.get("/runs/r1").json()["approvals"]

    waiting = next(a for a in approvals if a["status"] == "pending")
    assert "may already have taken effect" in waiting["warning"]
    assert waiting["earlier_calls"][0]["tool_call_id"] == "c1"


@pytest.mark.asyncio
async def test_a_headless_run_keeps_the_warning_with_its_automatic_decision():
    agent, _ = await _agent([pay_call("c1")], [pay_call("c2")], "done")

    outcome = await execute_headless(
        agent, HeadlessRequest(instruction="pay", approvals=ApprovalPolicy(mode="allow"))
    )

    assert outcome.status == "success"
    assert [bool(d.get("warning")) for d in outcome.cli_decisions] == [False, True]
