"""``agent.resume`` and a worker, after the same answer.

A run that a client went on with while it waited in the queue ran a second time
from the start: two emails, also for a plain task that uses nothing new. And
its next question reached nobody (the second review, 2026-12-29).
"""

from __future__ import annotations

import asyncio

import pytest

from omnicoreagent.background import AttentionKind, RunStatus
from omnicoreagent.background import attention as attention_module
from omnicoreagent.background import supervisor as supervisor_module
from omnicoreagent.background import waiting as waiting_module
from omnicoreagent.core.sessions import SessionBusyError
from omnicoreagent.core.tools.local_tools_registry import ToolRegistry
from omnicoreagent.governance import PolicyEffect, PolicyRule, build_default_policy
from test_goals import _agent, _look_often  # noqa: F401
from test_goals_never_stick import _approve, _asking, _manager, _seen
from test_uncertain_repeat_asks import call


@pytest.fixture(autouse=True)
def _soon(monkeypatch):
    monkeypatch.setattr(attention_module, "LOOK_EVERY_SECONDS", 0.05)
    monkeypatch.setattr(waiting_module, "CHECK_EVERY_SECONDS", 0.05)


async def _emails_then_ships(*turns, ship_seconds=0.0, start=True, on_attention=None, answered=True, **task):
    """An agent that emails, then asks before it ships. The task is asked about."""
    tools, did = ToolRegistry(), []

    @tools.register_tool("email")
    def email(to: str) -> dict:
        """Sends."""
        did.append("email")
        return {}

    @tools.register_tool("ship")
    async def ship(n: int) -> dict:
        """Ships."""
        did.append(f"ship {n}")
        await asyncio.sleep(ship_seconds)
        return {}

    policy = build_default_policy("permissive-dev")
    policy.rules.ask.insert(0, PolicyRule(rule_id="ask_ship", effect=PolicyEffect.ASK,
                                          capability="tool.local.call", target={"tool_name": "ship"}))
    first = [[call("e1", tool="email", to="ada")], [call("s1", tool="ship", n=1)]]
    # Whatever runs it a second time from the start does all of it again.
    agent = await _agent(
        *first, *(turns or ["shipped"]), *first, "again", tools=tools, tool_call_timeout=60,
        governance_config={"enabled": True, "policy": policy},
    )
    manager = await _manager(agent, on_attention=on_attention)
    await manager.register_task(
        task_id="t", agent_id="steward", query="q", schedule={"type": "manual"}, **task
    )
    await manager.run_now("t")
    run = await _asking(manager, "t")
    if not start:
        await manager.shutdown()
    if answered:
        await _approve(agent, run.run_id)
    return agent, manager, run.run_id, did


@pytest.mark.asyncio
async def test_a_run_that_a_worker_has_queued_already_goes_on_once():
    agent, manager, run_id, did = await _emails_then_ships(start=False)
    try:
        await manager.resume_run(run_id)
        assert (await manager.get_run(run_id)).status == RunStatus.QUEUED

        assert (await agent.resume(run_id))["status"] == "success"
        assert (await manager.get_run(run_id)).status == RunStatus.COMPLETED
        await manager.start()
        await asyncio.sleep(0.5)

        assert did == ["email", "ship 1"]
        assert (await manager.get_run(run_id)).status == RunStatus.COMPLETED
    finally:
        await manager.shutdown()


@pytest.mark.asyncio
@pytest.mark.parametrize("ship_seconds", [0.0, 0.5])
@pytest.mark.parametrize("moment", ["claimed", "about to run"])
async def test_of_a_client_and_a_worker_at_the_same_moment_one_has_it(moment, ship_seconds, monkeypatch):
    """The approved call was made, and then both sides had failed."""
    agent, manager, run_id, did = await _emails_then_ships(start=False, ship_seconds=ship_seconds)
    supervisor, clients = manager._supervisor, []
    if moment == "claimed":
        # The client had it first: it is at work when the worker claims it.
        await manager.resume_run(run_id)
        claimed = await manager.task_store.claim_run(run_id, manager.worker_id, 30)
        record = await agent.get_run(run_id)
        clients.append(asyncio.create_task(agent.run(None, session_id=record["session_id"], run_id=run_id)))
        await _seen(lambda: _is(agent, run_id, "running"))
        await manager._run_claimed(claimed)
    else:
        real = supervisor.run_agent_with_run_context

        async def the_client_first(**given):
            record = await agent.get_run(run_id)
            clients.append(asyncio.create_task(agent.run(None, session_id=record["session_id"], run_id=run_id)))
            await _seen(lambda: _is(agent, run_id, "running"))
            return await real(**given)

        monkeypatch.setattr(supervisor, "run_agent_with_run_context", the_client_first)
        await manager.resume_run(run_id)
        await manager._execute_one()
        monkeypatch.undo()
    assert (await clients[0])["status"] == "success"
    await manager.start()
    try:
        async def over():
            run = await manager.get_run(run_id)
            return run.status == RunStatus.COMPLETED and run

        assert (await _seen(over)).result_preview == "shipped"
        assert did == ["email", "ship 1"]
        assert (await agent.get_run(run_id))["status"] == "completed"
    finally:
        await manager.shutdown()


async def _is(agent, run_id, status):
    return (await agent.get_run(run_id))["status"] in {status, "completed"}


@pytest.mark.asyncio
async def test_a_client_that_comes_after_the_worker_is_told_so():
    agent, manager, run_id, did = await _emails_then_ships(ship_seconds=0.5)
    try:
        await manager.resume_run(run_id)

        async def at_work():
            return "ship 1" in did

        await _seen(at_work)
        with pytest.raises(ValueError, match="running in another process|going on already"):
            await agent.resume(run_id)
        assert (await manager.wait_for_run(run_id, 10)).status == RunStatus.COMPLETED
        assert did == ["email", "ship 1"]
    finally:
        await manager.shutdown()


@pytest.mark.asyncio
@pytest.mark.parametrize("died", [False, True])
async def test_the_next_question_of_a_run_a_client_went_on_with_is_told(died, monkeypatch):
    told = []
    agent, manager, run_id, did = await _emails_then_ships(
        [call("s2", tool="ship", n=2)], "shipped twice", on_attention=told.append, answered=False
    )
    try:
        async def first():
            return told

        await _seen(first)
        await _approve(agent, run_id)
        if died:
            # The client's process is gone before it brings the run up to date.
            async def dies(run):
                return None

            monkeypatch.setattr(manager._supervisor, "_after_the_client", dies)
        assert (await agent.resume(run_id))["status"] == "awaiting_approval"

        async def both():
            return len(told) == 2

        await _seen(both)
        assert [item.kind for item in told] == [AttentionKind.APPROVAL] * 2
        assert '{"n": 2}' in told[1].question and told[0].id != told[1].id
        await _approve(agent, run_id)
        await agent.resume(run_id)
        monkeypatch.undo()

        async def over():
            return (await manager.get_run(run_id)).status == RunStatus.COMPLETED

        await _seen(over)
        assert did == ["email", "ship 1", "ship 2"] and len(told) == 2
    finally:
        await manager.shutdown()


@pytest.mark.asyncio
async def test_the_deadline_holds_for_a_run_that_a_client_resumed():
    agent, manager, run_id, _ = await _emails_then_ships(ship_seconds=30, timeout_seconds=1)
    try:
        with pytest.raises(asyncio.TimeoutError):
            await agent.resume(run_id)
        assert (await manager.get_run(run_id)).status == RunStatus.TIMEOUT
    finally:
        await manager.shutdown()


@pytest.mark.asyncio
async def test_a_client_is_told_which_worker_has_it():
    agent, manager, run_id, did = await _emails_then_ships(start=False)
    try:
        await manager.resume_run(run_id)
        assert await manager.task_store.claim_run(run_id, "another-worker", 30)
        with pytest.raises(ValueError, match="a background worker took it up. manager.wait_for_run"):
            await agent.resume(run_id)
        assert did == ["email"]
    finally:
        await manager.shutdown()


@pytest.mark.asyncio
@pytest.mark.parametrize("found", ["by the client", "by another worker"])
async def test_a_worker_that_died_with_it_leaves_it_to_go_on_once(found):
    """Its mark was gone, so the client went on, and a worker began again."""
    agent, manager, run_id, did = await _emails_then_ships(start=False)
    store, supervisor = manager.task_store, manager._supervisor
    try:
        await manager.resume_run(run_id)
        claimed = await store.claim_run(run_id, "dead", 0.2)
        await store.transition_run(
            run_id, {RunStatus.CLAIMED}, RunStatus.RUNNING,
            {"attempt": 2, "metadata": {k: v for k, v in claimed.metadata.items() if k != waiting_module.WAITED_KEY}},
            "dead", claimed.lease_token,
        )
        await asyncio.sleep(0.3)
        if found == "by another worker":
            await supervisor.recover_expired_runs()
            assert (await manager.get_run(run_id)).status == RunStatus.QUEUED
        assert (await agent.resume(run_id))["status"] == "success"
        assert (await manager.get_run(run_id)).status == RunStatus.COMPLETED
        await manager.start()
        await asyncio.sleep(0.5)
        assert did == ["email", "ship 1"]
    finally:
        await manager.shutdown()


async def _waits_for_its_retry(*turns, seconds=3, on_attention=None):
    """A run that hit its deadline once, after its approved call."""
    agent, manager, run_id, did = await _emails_then_ships(
        *turns, timeout_seconds=1, start=False, on_attention=on_attention,
        retry_policy={
            "max_retries": 2, "retry_on": ["timeout"],
            "initial_delay_seconds": seconds, "max_delay_seconds": seconds,
        },
    )
    real, slow = agent.llm_connection.llm_call, [True]

    async def llm_call(*args, **kwargs):
        if slow and slow.pop():
            await asyncio.sleep(5)
        return await real(*args, **kwargs)

    agent.llm_connection.llm_call = llm_call
    await manager.resume_run(run_id)
    await manager.start()

    async def queued_again():
        run = await manager.get_run(run_id)
        return run.status == RunStatus.QUEUED and run.attempt == 2

    await _seen(queued_again)
    return agent, manager, run_id, did


@pytest.mark.asyncio
@pytest.mark.parametrize("knows_the_manager", [True, False])
async def test_a_run_past_its_deadline_goes_on_once_with_a_client(knows_the_manager):
    agent, manager, run_id, did = await _waits_for_its_retry(seconds=1)
    if not knows_the_manager:  # a client in a process without one
        agent._resume_in_background = None
    try:
        assert (await agent.resume(run_id))["status"] == "success"

        async def over():
            return (await manager.get_run(run_id)).status == RunStatus.COMPLETED

        await _seen(over)
        await asyncio.sleep(1.2)
        assert (await manager.get_run(run_id)).status == RunStatus.COMPLETED
        assert did == ["email", "ship 1"]
    finally:
        await manager.shutdown()


@pytest.mark.asyncio
@pytest.mark.parametrize("knows_the_manager", [True, False])
async def test_a_run_cancelled_before_its_retry_is_not_resumed(knows_the_manager):
    """Its record said "timeout", which a client can go on with, and it did."""
    agent, manager, run_id, did = await _waits_for_its_retry()
    if not knows_the_manager:
        agent._resume_in_background = None
    try:
        await manager.cancel_run(run_id)
        with pytest.raises(ValueError, match="cancelled"):
            await agent.resume(run_id)
        assert did == ["email", "ship 1"]
        assert (await manager.get_run(run_id)).status == RunStatus.CANCELLED
    finally:
        await manager.shutdown()


@pytest.mark.asyncio
async def test_a_client_that_got_nowhere_leaves_the_retry_as_it_was():
    """The run ended as a timeout, with two tries left."""
    agent, manager, run_id, did = await _waits_for_its_retry(seconds=1)
    try:
        session = (await agent.get_run(run_id))["session_id"]
        with agent._sessions_in_use.hold(session, "another"):
            with pytest.raises(SessionBusyError):
                await agent.resume(run_id)
        assert (await manager.get_run(run_id)).status == RunStatus.QUEUED
        assert (await manager.wait_for_run(run_id, 10)).status == RunStatus.COMPLETED
        assert did == ["email", "ship 1"]
    finally:
        await manager.shutdown()


@pytest.mark.asyncio
async def test_a_question_that_a_client_without_a_manager_ran_into_is_told():
    told = []
    agent, manager, run_id, did = await _waits_for_its_retry(
        [call("s2", tool="ship", n=2)], "shipped twice", seconds=1, on_attention=told.append
    )
    agent._resume_in_background = None
    try:
        assert (await agent.resume(run_id))["status"] == "awaiting_approval"

        async def asked():
            return [item for item in told if '{"n": 2}' in item.question]

        await _seen(asked)
        assert (await manager.get_run(run_id)).status == RunStatus.AWAITING_APPROVAL
        assert did == ["email", "ship 1"]
    finally:
        await manager.shutdown()


@pytest.mark.asyncio
async def test_a_worker_waits_while_a_client_is_at_work(monkeypatch):
    monkeypatch.setattr(supervisor_module, "CLIENT_AT_WORK_SECONDS", 0.2)
    agent, manager, run_id, did = await _waits_for_its_retry(seconds=1)
    agent._resume_in_background = None
    real = agent.llm_connection.llm_call

    async def slowly(*args, **kwargs):
        await asyncio.sleep(2)
        return await real(*args, **kwargs)

    agent.llm_connection.llm_call = slowly
    try:
        assert (await agent.resume(run_id))["status"] == "success"
        assert (await manager.wait_for_run(run_id, 10)).status == RunStatus.COMPLETED
        assert did == ["email", "ship 1"] and len(await manager.list_attempts(run_id)) == 2
    finally:
        await manager.shutdown()


@pytest.mark.asyncio
async def test_a_cancel_between_the_two_does_not_leave_it_waiting(monkeypatch):
    """It waited for good, and its task never ran again."""
    agent, manager, run_id, did = await _emails_then_ships(start=False, ship_seconds=0.5)
    supervisor, clients = manager._supervisor, []
    real = supervisor.run_agent_with_run_context

    async def the_client_first(**given):
        record = await agent.get_run(run_id)
        clients.append(asyncio.create_task(agent.run(None, session_id=record["session_id"], run_id=run_id)))
        await _seen(lambda: _is(agent, run_id, "running"))
        await manager.task_store.request_cancel(run_id)  # from another process
        return await real(**given)

    monkeypatch.setattr(supervisor, "run_agent_with_run_context", the_client_first)
    await manager.resume_run(run_id)
    await manager._execute_one()
    monkeypatch.undo()
    await asyncio.gather(*clients, return_exceptions=True)
    await manager.start()
    try:
        async def over():
            return (await manager.get_run(run_id)).status == RunStatus.CANCELLED

        await _seen(over)
        assert (await manager.run_now("t")).status != RunStatus.SKIPPED
    finally:
        await manager.shutdown()


@pytest.mark.asyncio
async def test_a_cancel_holds_though_the_run_moves_just_then(monkeypatch):
    agent, manager, run_id, did = await _emails_then_ships(start=False)
    store = manager.task_store
    real, moved = store.transition_run, []

    async def moves(run_id, expected, status, *args):
        if status == RunStatus.CANCELLED and not moved:
            moved.append(await real(run_id, {RunStatus.QUEUED}, RunStatus.AWAITING_APPROVAL, {}, None, None))
        return await real(run_id, expected, status, *args)

    await manager.resume_run(run_id)
    monkeypatch.setattr(store, "transition_run", moves)
    await manager.cancel_run(run_id)
    assert moved and (await manager.get_run(run_id)).status == RunStatus.CANCELLED
    await manager.shutdown()


@pytest.mark.asyncio
@pytest.mark.parametrize("started", [False, True])
async def test_where_the_app_resumes_every_run_itself_none_is_stuck(started, monkeypatch):
    agent, manager, run_id, did = await _emails_then_ships(start=False)
    manager.resume_decided_runs = False

    async def dies(run):
        return None

    monkeypatch.setattr(manager._supervisor, "_after_the_client", dies)
    assert (await agent.resume(run_id))["status"] == "success"
    assert (await manager.get_run(run_id)).status == RunStatus.AWAITING_APPROVAL
    try:
        if started:
            await manager.start()

            async def over():
                return (await manager.get_run(run_id)).status == RunStatus.COMPLETED

            await _seen(over)
        else:
            assert (await manager.resume_run(run_id)).status == RunStatus.COMPLETED
        assert did == ["email", "ship 1"]
    finally:
        await manager.shutdown()


@pytest.mark.asyncio
async def test_where_the_app_resumes_every_run_itself_an_answer_waits_for_it(monkeypatch):
    monkeypatch.setattr(waiting_module, "GRACE_SECONDS", 0.0)
    agent, manager, run_id, did = await _emails_then_ships(start=False)
    manager.resume_decided_runs = False
    await manager.start()
    try:
        await asyncio.sleep(0.5)
        assert (await manager.get_run(run_id)).status == RunStatus.AWAITING_APPROVAL and did == ["email"]
    finally:
        await manager.shutdown()
