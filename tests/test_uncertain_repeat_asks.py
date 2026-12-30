"""A repeat of a call whose outcome was lost waits for a person.

A process died right after a payment. On resume the model asked to pay again,
and with no approval rule on the tool it paid twice (10 of 10 runs of
benchmarks/crash_after_approval.py, 2026-12-27). A person is now asked before
such a repeat, even where the policy allows the tool.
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
from omnicoreagent.core.runtime.config import AgentConfig
from omnicoreagent.core.tools.governed_tool_runner import GovernedToolRunner
from omnicoreagent.core.tools.local_tools_registry import ToolRegistry
from omnicoreagent.core.tools.uncertain_repeat import repeat_scope
from omnicoreagent.core.types import ToolCallResult
from omnicoreagent.governance import (
    ApprovalResult,
    GovernanceEngine,
    PolicyEffect,
    PolicyRule,
    build_default_policy,
)
from omnicoreagent.serve import OmniServe, OmniServeConfig

_MODEL = {"provider": "openai", "model": "gpt-5.4-mini", "api_key": "k"}
PAY = {"order_id": "1042", "amount": 42}
WHY = "was cut off before its result was saved"


class Script:
    def __init__(self, *turns):
        self.turns = list(turns)
        self.calls = []

    async def llm_call(self, messages, tools=None, **kwargs):
        self.calls.append(messages)
        turn = self.turns.pop(0) if self.turns else "done"
        if isinstance(turn, str):
            return turn
        return ModelTurn(tool_calls=tuple(turn), finish_reason="tool_calls")

    async def llm_stream(self, messages, tools=None):
        yield {"type": "turn_complete", "turn": await self.llm_call(messages, tools)}


def call(call_id, tool="pay", **arguments):
    return ToolRequest(call_id, tool, json.dumps(arguments or PAY))


async def _agent(*turns, rules=None, pay=None, **governance):
    tools, ledger = ToolRegistry(), []

    @tools.register_tool("pay", description="Pays for an order.")
    def default_pay(order_id: str, amount: float) -> dict:
        ledger.append(order_id)
        return pay() if pay is not None else {"paid": amount}

    @tools.register_tool("list_payments", description="Lists payments.", idempotent=True)
    def list_payments(order_id: str) -> dict:
        return {"payments": list(ledger)}

    @tools.register_tool("web_search", description="Searches the web.")
    def web_search(query: str) -> dict:
        ledger.append("search")
        if ledger.count("search") == 1:
            raise RuntimeError("503 from the search engine")
        return {"results": []}

    policy = build_default_policy("interactive-dev")
    for effect, name in (rules or {}).items():
        getattr(policy.rules, effect).insert(
            0,
            PolicyRule(rule_id=f"{effect}_{name}", effect=PolicyEffect(effect),
                       capability="tool.local.call", target={"tool_name": name}),
        )
    agent = OmniCoreAgent(
        name="desk", system_instruction="x", model_config=_MODEL, local_tools=tools,
        agent_config={
            "guardrail_mode": "off", "enable_workspace_files": False, "run_lease_seconds": 1,
            "governance_config": {"enabled": True, "policy": policy, **governance},
        },
    )
    await agent.initialize()
    agent.llm_connection = Script(*turns)
    return agent, ledger


async def _lose_the_first_call(agent, ledger, *, run_id="r1", tool="pay", call_id="c1"):
    """A run whose process stopped while ``call_id`` was running: the record
    holds the call as started, under a lease nobody refreshes."""
    turn = agent.llm_connection.turns.pop(0)
    tracker = RunTracker(
        agent.memory_router, run_id=run_id, session_id="s", agent_name="desk", lease_seconds=1
    )
    await tracker.start(None)
    await tracker.add_message({"role": "user", "content": "pay order 1042"})
    await tracker.add_message(
        {
            "role": "assistant", "content": "",
            "metadata": {"tool_calls": [
                {"id": r.id, "type": "function", "function": {"name": r.name, "arguments": r.arguments}}
                for r in turn
            ]},
        }
    )
    await tracker.step(1)
    await tracker.tool_started(tool_call_id=call_id, tool_name=tool, provider="local", arguments=PAY)
    ledger.append("1042")
    await asyncio.sleep(1.1)


@pytest.mark.asyncio
async def test_a_repeat_after_a_crash_waits_for_a_person_with_no_approval_rule():
    agent, ledger = await _agent([call("c1")], [call("c2")], "done")
    await _lose_the_first_call(agent, ledger)

    paused = await agent.resume("r1")

    assert paused["status"] == "awaiting_approval"
    assert ledger == ["1042"]
    (approval,) = paused["approvals"]
    assert approval["tool_call_id"] == "c2"
    assert WHY in approval["reason"]
    assert "with the same arguments, may already have taken effect" in approval["warning"]

    await agent.resolve_approval("r1", approval["approval_id"], decision="deny", approver="alice")
    result = await agent.resume("r1")
    assert result["status"] == "success"
    assert ledger == ["1042"]


@pytest.mark.asyncio
async def test_different_arguments_are_a_repeat_too():
    agent, ledger = await _agent([call("c1")], [call("c2", order_id="1042", amount=42.0001)])
    await _lose_the_first_call(agent, ledger)

    paused = await agent.resume("r1")

    assert paused["status"] == "awaiting_approval"
    assert "with different arguments" in paused["approvals"][0]["warning"]


@pytest.mark.asyncio
async def test_looking_first_asks_nobody():
    agent, ledger = await _agent([call("c1")], [call("c2", "list_payments", order_id="1042")], "paid")
    await _lose_the_first_call(agent, ledger)

    result = await agent.resume("r1")

    assert result["status"] == "success"
    assert ledger == ["1042"]


async def _answer(agent, paused, decision, **fields):
    (approval,) = paused["approvals"]
    await agent.resolve_approval(
        "r1", approval["approval_id"], decision=decision, approver="alice", **fields
    )
    return await agent.resume("r1")


@pytest.mark.asyncio
async def test_a_yes_settles_it_and_later_payments_ask_nothing():
    agent, ledger = await _agent(
        [call("c1")], [call("c2")], [call("c3", order_id="7", amount=1)], [call("c4")], "done"
    )
    await _lose_the_first_call(agent, ledger)

    result = await _answer(agent, await agent.resume("r1"), "approve")

    assert result["status"] == "success"
    assert ledger == ["1042", "1042", "7", "1042"]


@pytest.mark.asyncio
async def test_a_yes_to_another_payment_does_not_settle_the_lost_one():
    """Two reviewers said yes to Ben's email, and Ada's, which had been lost,
    was sent a second time with no question (2026-12-29)."""
    agent, ledger = await _agent(
        [call("c1")], [call("c2", order_id="7", amount=1)], [call("c3", order_id="8", amount=1)],
        [call("c4")], [call("c5")], "done",
    )
    await _lose_the_first_call(agent, ledger)

    paused = await _answer(agent, await agent.resume("r1"), "approve")

    assert paused["status"] == "awaiting_approval", "it paid 1042 again and asked nobody"
    assert ledger == ["1042", "7", "8"], "the yes was to 7, and 8 needs no second question"
    (approval,) = [a for a in paused["approvals"] if a["tool_call_id"] == "c4"]
    assert "with the same arguments" in approval["reason"]
    await agent.resolve_approval("r1", approval["approval_id"], decision="approve", approver="alice")
    assert (await agent.resume("r1"))["status"] == "success"
    assert ledger == ["1042", "7", "8", "1042", "1042"], "a yes to the same payment settles it"


@pytest.mark.asyncio
async def test_a_no_settles_it_too():
    """The same payment stays refused with no new question, another one runs,
    and the model hears why, with the person's note."""
    agent, ledger = await _agent(
        [call("c1")], [call("c2")], [call("c3")], [call("c4", order_id="7", amount=1)],
        [call("c5", order_id="8", amount=1)], "done",
    )
    await _lose_the_first_call(agent, ledger)

    result = await _answer(agent, await agent.resume("r1"), "deny", note="the bank shows it")

    assert result["status"] == "success"
    assert ledger == ["1042", "7", "8"]
    told = [str(calls) for calls in agent.llm_connection.calls]
    assert any("Denied by alice: the bank shows it" in m and "do not ask for this one" in m for m in told)
    assert any("already refused in this run" in m for m in told)
    assert len((await agent.get_run("r1"))["approvals"]) == 1


@pytest.mark.asyncio
async def test_no_answer_in_time_is_a_no():
    agent, ledger = await _agent([call("c1")], [call("c2")], [call("c3")], "done")
    await _lose_the_first_call(agent, ledger)
    await agent.resume("r1")
    record = await agent.memory_router.get_run_state("r1")
    version = record.pop("version")
    record["approvals"][0]["expires_at"] = "2026-01-01T00:00:00+00:00"
    await agent.memory_router.save_run_state(record, expected_version=version)

    result = await agent.resume("r1")

    assert result["status"] == "success" and ledger == ["1042"]
    assert len((await agent.get_run("r1"))["approvals"]) == 1


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "decision, paid", [("approve", ["1042", "1042", "7"]), ("deny", ["1042", "7"])]
)
async def test_repeats_in_one_turn_are_one_question(decision, paid):
    """The same payment twice and another one: one question, and one yes never
    pays the same thing twice."""
    agent, ledger = await _agent(
        [call("c1")], [call("c2"), call("c3"), call("c4", order_id="7", amount=1)], "done"
    )
    await _lose_the_first_call(agent, ledger)
    paused = await agent.resume("r1")
    assert ledger == ["1042"]

    result = await _answer(agent, paused, decision)

    assert result["status"] == "success"
    assert sorted(ledger) == sorted(paid)


@pytest.mark.asyncio
async def test_another_lost_outcome_asks_again():
    agent, ledger = await _agent([call("c1")], [call("c2")], [call("c3")], "done")
    await _lose_the_first_call(agent, ledger)
    paused = await agent.resume("r1")
    await agent.resolve_approval(
        "r1", paused["approvals"][0]["approval_id"], decision="approve", approver="alice"
    )
    # The approved repeat runs, and its process stops too.
    record = await agent.memory_router.get_run_state("r1")
    tracker = RunTracker.from_record(agent.memory_router, record, lease_seconds=1)
    tracker.record["approvals"][0].update(
        status="used", decision="approve", used_at="2026-12-27T00:00:00+00:00"
    )
    tracker.record["status"] = "running"
    await tracker.tool_started(tool_call_id="c2", tool_name="pay", provider="local", arguments=PAY)
    ledger.append("1042")
    await asyncio.sleep(1.1)

    again = await agent.resume("r1")

    assert again["status"] == "awaiting_approval"
    assert [a["tool_call_id"] for a in again["approvals"]] == ["c3"]
    assert ledger == ["1042", "1042"]


@pytest.mark.asyncio
async def test_calls_of_the_interrupted_turn_that_never_began_still_run():
    """The model asked for both before either was lost: the second is no repeat."""
    agent, ledger = await _agent([call("c1"), call("c2", order_id="7", amount=1)], "done")
    await _lose_the_first_call(agent, ledger)

    result = await agent.resume("r1")

    assert result["status"] == "success"
    assert ledger == ["1042", "7"]


@pytest.mark.asyncio
async def test_a_tool_that_raised_and_is_tried_again_asks_nobody():
    agent, ledger = await _agent(
        [call("s1", "web_search", query="a")], [call("s2", "web_search", query="a")], "found"
    )

    result = await agent.run("search", session_id="s")

    assert result["status"] == "success"
    assert ledger == ["search", "search"]


@pytest.mark.asyncio
async def test_a_call_that_finished_is_repeated_without_a_question():
    agent, ledger = await _agent([call("c1")], [call("c2")], "done")

    result = await agent.run("pay twice", session_id="s")

    assert result["status"] == "success" and ledger == ["1042", "1042"]


@pytest.mark.asyncio
async def test_a_call_cut_off_by_its_time_limit_is_asked_about_when_repeated():
    gate = {"slow": True}

    def slow_once():
        import time

        if gate.pop("slow", None):
            time.sleep(2.6)
        return {"paid": 42}

    agent, ledger = await _agent([call("c1")], [call("c2")], "done", pay=slow_once)
    agent.agent.tool_call_timeout = 2

    paused = await agent.run("pay", session_id="s", run_id="r1")

    assert paused["status"] == "awaiting_approval"
    assert paused["approvals"][0]["tool_call_id"] == "c2"
    assert ledger == ["1042"]


@pytest.mark.asyncio
async def test_an_allow_rule_does_not_skip_the_question_and_a_deny_rule_stays_a_no():
    agent, ledger = await _agent([call("c1")], [call("c2")], rules={"allow": "pay"})
    await _lose_the_first_call(agent, ledger)
    assert (await agent.resume("r1"))["status"] == "awaiting_approval"

    agent, ledger = await _agent([call("c1")], [call("c2")], "can't", rules={"deny": "pay"})
    await _lose_the_first_call(agent, ledger)
    result = await agent.resume("r1")
    assert result["status"] == "success" and ledger == ["1042"]
    assert not (await agent.get_run("r1")).get("approvals")


@pytest.mark.asyncio
async def test_a_tool_the_policy_asks_about_is_asked_about_once():
    agent, ledger = await _agent([call("c1")], [call("c2")], "done", rules={"ask": "pay"})
    await _lose_the_first_call(agent, ledger)
    paused = await agent.resume("r1")
    (approval,) = paused["approvals"]
    assert "may already have taken effect" in approval["warning"]
    await agent.resolve_approval("r1", approval["approval_id"], decision="approve", approver="alice")

    assert (await agent.resume("r1"))["status"] == "success"
    assert ledger == ["1042", "1042"]


@pytest.mark.asyncio
async def test_off_runs_the_repeat():
    agent, ledger = await _agent([call("c1")], [call("c2")], "done", uncertain_repeat="off")
    await _lose_the_first_call(agent, ledger)

    assert (await agent.resume("r1"))["status"] == "success"
    assert ledger == ["1042", "1042"]


def test_the_setting_is_checked_and_asks_by_default():
    assert AgentConfig().governance_config["uncertain_repeat"] == "ask"
    for wrong in ("never", False, None):
        with pytest.raises(ValueError, match="uncertain_repeat must be 'ask', 'ask_always', 'skip' or 'off'"):
            AgentConfig(governance_config={"enabled": True, "uncertain_repeat": wrong})


@pytest.mark.asyncio
async def test_skip_never_waits_and_never_runs_the_same_call_again():
    agent, ledger = await _agent(
        [call("c1")], [call("c2")], [call("c3")], [call("c4", order_id="7", amount=1)], "done",
        uncertain_repeat="skip",
    )
    await _lose_the_first_call(agent, ledger)

    result = await agent.resume("r1")

    assert result["status"] == "success"
    assert ledger == ["1042", "7"]
    told = str(agent.llm_connection.calls[-1])
    assert "This agent does not repeat such a call" in told and "say that its outcome is" in told
    assert not (await agent.get_run("r1")).get("approvals")


@pytest.mark.asyncio
async def test_skip_refuses_the_first_other_call_and_lets_the_rest_through():
    """It is the likeliest second try. In the same run it stays refused."""
    agent, ledger = await _agent(
        [call("c1")], [call("c2", order_id="7", amount=1)], [call("c3", order_id="8", amount=1)],
        [call("c4", order_id="7", amount=1)], [call("c5")], "done", uncertain_repeat="skip",
    )
    await _lose_the_first_call(agent, ledger)

    assert (await agent.resume("r1"))["status"] == "success"
    assert ledger == ["1042", "8"]


@pytest.mark.asyncio
async def test_the_question_says_which_call_and_keeps_the_developers_hint_apart():
    agent, ledger = await _agent([call("c1")], [call("c2", order_id="1042", amount=41)])
    await _lose_the_first_call(agent, ledger)

    (approval,) = (await agent.resume("r1"))["approvals"]

    assert approval["reason"].startswith(
        'An earlier pay call with different arguments, {"order_id": "1042", "amount": 42} (started 20'
    )
    assert "idempotent" not in approval["reason"] + approval["warning"]
    assert "register it with idempotent=True" in approval["developer_hint"]


@pytest.mark.asyncio
async def test_with_nobody_to_ask_the_repeat_is_refused_and_the_model_told():
    agent, ledger = await _agent([call("c1")], [call("c2")], "could not", approval_mode="fail")
    await _lose_the_first_call(agent, ledger)

    result = await agent.resume("r1")

    assert result["status"] == "success" and ledger == ["1042"]
    told = str(agent.llm_connection.calls[-1])
    assert "Nobody can be asked" in told and WHY in told


@pytest.mark.asyncio
async def test_an_approver_that_answers_in_the_moment_is_asked_once():
    asked = []

    class Approver:
        async def resolve(self, approval):
            asked.append((approval.reason, approval.metadata.get("warning")))
            return ApprovalResult(approved=True, approval_id=approval.approval_id, resolved_by="on call")

    agent, ledger = await _agent(
        [call("c1")], [call("c2")], [call("c3", order_id="7", amount=1)], "done",
        approval_resolver=Approver(),
    )
    await _lose_the_first_call(agent, ledger)

    assert (await agent.resume("r1"))["status"] == "success"
    assert ledger == ["1042", "1042", "7"]
    ((reason, warning),) = asked
    assert WHY in reason and "may already have taken effect" in warning


@pytest.mark.asyncio
async def test_it_shows_over_http_and_in_a_headless_run():
    agent, ledger = await _agent([call("c1")], [call("c2")], "done")
    await _lose_the_first_call(agent, ledger)
    with TestClient(OmniServe(agent, config=OmniServeConfig()).app) as client:
        body = client.post("/runs/r1/resume").json()
    assert body["status"] == "awaiting_approval"
    assert WHY in body["approvals"][0]["reason"]

    def slow():
        import time

        time.sleep(2.6)
        return {}

    agent, ledger = await _agent([call("c1")], [call("c2")], "done", pay=slow)
    agent.agent.tool_call_timeout = 2
    outcome = await execute_headless(
        agent, HeadlessRequest(instruction="pay", approvals=ApprovalPolicy(mode="stop"))
    )
    assert outcome.status == "awaiting_approval" and int(outcome.exit_code) != 0
    assert WHY in json.dumps(outcome.result_document(), default=str)
    assert ledger == ["1042"]


# The other kinds of tool, through the runner that every call takes.


class _Tool:
    def __init__(self):
        self.ran = 0

    async def execute(self, tool_args, tool_name):
        self.ran += 1
        return {"tool_name": tool_name, "args": tool_args, "status": "success", "data": {}}


async def _second_call(first, second, *, outcome="unknown", child=None, noted=True):
    """Whether ``second`` runs after ``first`` ended with ``outcome``."""
    from omnicoreagent import MemoryRouter
    from omnicoreagent.core.run_approvals import RunApprovalResolver

    store = MemoryRouter("in_memory")
    run = RunTracker(store, run_id="r", session_id="s", agent_name="a")
    await run.start(None)

    async def start(call_id, spec):
        provider, name, arguments, server = spec
        await run.tool_started(
            tool_call_id=call_id, tool_name=name, provider=provider, arguments=arguments,
            server=server, repeat_scope=repeat_scope(provider, arguments),
        )

    await run.step(1)
    await start("c1", first)
    if noted:
        await run.note_delegation(tool_call_id="c1", name="w", child_run_id="child")
    if child is not None:
        worker = RunTracker(store, run_id="child", session_id="s", agent_name="w")
        await worker.start(None)
        for index, (provider, name) in enumerate(child):
            await worker.tool_started(tool_call_id=f"w{index}", tool_name=name, provider=provider, arguments={})
            await worker.tool_finished(tool_call_id=f"w{index}", outcome="success")
    await run.tool_finished(tool_call_id="c1", outcome=outcome)
    await run.step(2)
    await start("c2", second)
    policy = build_default_policy("permissive-dev")
    policy.rules.allow.insert(0, PolicyRule(rule_id="all", effect=PolicyEffect.ALLOW, capability="*"))
    policy.rules.ask.clear()
    policy.rules.deny.clear()
    engine = GovernanceEngine(policy, approval_resolver=RunApprovalResolver())
    provider, name, arguments, server = second
    tool = _Tool()
    async with run.active():
        await GovernedToolRunner("a", engine).execute(
            single_tool=ToolCallResult(
                tool, name, arguments, "c2", provider if provider != "subagent" else "local", server
            )
        )
    assert bool(tool.ran) != bool(run.record.get("approvals"))
    return bool(tool.ran)


@pytest.mark.asyncio
@pytest.mark.parametrize("outcome", ["unknown", "cancelled", "timeout"])
async def test_an_mcp_tool_whose_outcome_was_lost(outcome):
    transfer = ("mcp", "transfer", {"to": "a"}, "bank")
    assert not await _second_call(transfer, transfer, outcome=outcome)
    # A tool of the same name on another server is another tool.
    assert await _second_call(transfer, ("mcp", "transfer", {"to": "a"}, "files"), outcome=outcome)


@pytest.mark.asyncio
async def test_the_runtimes_own_tools_are_not_asked_about():
    pytest_run = ("sandbox", "execute", {"command": "pytest"}, None)
    assert await _second_call(pytest_run, pytest_run)
    write = ("workspace", "write_file", {"path": "a.md", "content": "x"}, None)
    assert await _second_call(write, write)
    program = ("code", "run_code", {"code": "pay()"}, None)
    assert await _second_call(program, program)


@pytest.mark.asyncio
async def test_a_skill_script_is_a_repeat_of_the_same_script_only():
    def script(name, *args):
        return ("skill", "run_skill_script", {"skill_name": "s", "script_name": name, "args": list(args)}, None)

    assert not await _second_call(script("send.py", "a"), script("send.py", "b"))
    assert await _second_call(script("send.py"), script("check.py"))


@pytest.mark.asyncio
async def test_a_delegation_is_asked_about_when_its_lost_worker_may_have_acted():
    delegate = ("subagent", "delegate_billing", {"query": "pay 1042"}, None)
    assert not await _second_call(delegate, delegate, child=[("local", "pay")])
    assert await _second_call(delegate, delegate, child=[("workspace", "write_file")])
    assert await _second_call(delegate, delegate, child=[])
    # A worker whose record can't be read may have done anything.
    assert not await _second_call(delegate, delegate, child=None)
    assert not await _second_call(delegate, delegate, noted=False)


@pytest.mark.asyncio
async def test_a_program_that_repeats_a_call_it_lost_pauses():
    pytest.importorskip("pydantic_monty", reason="code mode needs omnicoreagent[codemode]")
    import time

    tools, ledger = ToolRegistry(), []

    @tools.register_tool("pay", description="Pays for an order.")
    def pay(order_id: str) -> dict:
        ledger.append(order_id)
        if len(ledger) == 1:
            time.sleep(2.6)
        return {"paid": order_id}

    agent = OmniCoreAgent(
        name="coder", system_instruction="x", model_config=_MODEL, local_tools=tools,
        agent_config={
            "guardrail_mode": "off", "enable_workspace_files": False, "tool_call_timeout": 3,
            "code_mode": {"enabled": True, "snapshot_key": "k"},
            "governance_config": {"enabled": True, "policy": build_default_policy("interactive-dev")},
        },
    )
    await agent.initialize()
    agent.agent.tool_call_timeout = 2
    program = "pay(order_id='1042')"
    agent.llm_connection = Script(
        [ToolRequest("k1", "run_code", json.dumps({"code": program}))],
        [ToolRequest("k2", "run_code", json.dumps({"code": program}))],
        "done",
    )

    paused = await agent.run("pay", session_id="s", run_id="r1")

    assert paused["status"] == "awaiting_approval"
    (approval,) = paused["approvals"]
    assert approval["tool_name"] == "pay" and approval["tool_call_id"].startswith("k2.")
    assert "may already have taken effect" in approval["warning"]
    assert ledger == ["1042"]


@pytest.mark.asyncio
@pytest.mark.parametrize("mode", ["ask", "skip"])
async def test_a_background_run_waits_and_says_why_or_goes_on(tmp_path, mode):
    from omnicoreagent.background import BackgroundAgentManager, RunStatus
    from omnicoreagent.core.workspace.manager import Workspace

    def slow():
        import time

        time.sleep(2.6)
        return {}

    agent, ledger = await _agent([call("c1")], [call("c2")], "done", pay=slow, uncertain_repeat=mode)
    agent.agent.tool_call_timeout = 2
    workspace = Workspace.from_config(
        {"workspace_backend": "local", "workspace_dir": str(tmp_path / "bg")}
    ).ensure()
    manager = BackgroundAgentManager(task_store="in_memory", workspace=workspace, lease_seconds=30)
    await manager.register_agent("desk", agent)
    await manager.register_task(
        task_id="job", agent_id="desk", query="pay 1042", schedule={"type": "manual"},
        retry_policy={"max_retries": 1, "initial_delay_seconds": 0},
    )
    waiting = await manager.run_now("job", wait=True, timeout_seconds=15)

    assert ledger == ["1042"]
    if mode == "skip":
        assert waiting.status == RunStatus.COMPLETED
        return
    assert waiting.status == RunStatus.AWAITING_APPROVAL
    (approval,) = (await agent.get_run(waiting.run_id))["approvals"]
    assert WHY in approval["reason"]


@pytest.mark.asyncio
async def test_a_spawned_worker_has_its_leads_setting(tmp_path):
    lead = OmniCoreAgent(
        name="lead", system_instruction="x", model_config=_MODEL, local_tools=ToolRegistry(),
        agent_config={
            "guardrail_mode": "off", "enable_subagents": True,
            "workspace_config": {"workspace_dir": str(tmp_path / "ws")},
            "governance_config": {"enabled": True, "uncertain_repeat": "skip"},
        },
    )
    await lead.initialize()
    worker = lead._subagent_factory.create_subagent(name="w", role="r", task="t", output_path="/workspace/w/out.md")
    await worker.initialize()
    assert lead.agent.governance_engine.uncertain_repeat == "skip"
    assert worker.agent.governance_engine.uncertain_repeat == "skip"
