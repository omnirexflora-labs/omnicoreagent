"""Your app is told when a person is needed, and a crash loses none of it.

Building a small persistent agent on 0.8.2 (2026-12-29), the news that a run was
waiting was on the telemetry stream, and the app had to write its own listener.
Nobody was told of a budget that ran out or of a schedule that stopped.
"""

from __future__ import annotations

import asyncio
from datetime import datetime, timedelta, timezone
import time

import pytest

from omnicoreagent.background import (
    AttentionKind,
    BackgroundAgentManager,
    GoalClosedError,
    GoalStatus,
    RunStatus,
)
from omnicoreagent.background import attention as attention_module
from omnicoreagent.background.models import Notice
from omnicoreagent.governance import PolicyEffect, PolicyRule, build_default_policy
from test_goals import _agent, _look_often, _until, note  # noqa: F401
from test_pause_after_failures import EVERY_SECOND, Broken
from test_uncertain_repeat_asks import call
from omnicoreagent.core.tools.local_tools_registry import ToolRegistry


@pytest.fixture(autouse=True)
def _deliver_often(monkeypatch):
    monkeypatch.setattr(attention_module, "LOOK_EVERY_SECONDS", 0.05)


async def _setup(*turns, tell, store="in_memory", start=True, **config):
    agent = await _agent(*turns, **config)
    manager = BackgroundAgentManager(task_store=store, on_attention=tell)
    await manager.register_agent("steward", agent, replace=True)
    if start:
        await manager.start()
    return agent, manager


async def _told(items, count=1, seconds=8):
    for _ in range(int(seconds / 0.05)):
        if len(items) >= count:
            await asyncio.sleep(0.3)  # and no more than that
            assert len(items) == count, items
            return items
        await asyncio.sleep(0.05)
    raise AssertionError(f"told {items}")


def _pays(**governance):
    tools = ToolRegistry()

    @tools.register_tool("pay", description="Pays.")
    def pay(order_id: str, amount: float) -> dict:
        return {}

    policy = build_default_policy("permissive-dev")
    policy.rules.ask.insert(0, PolicyRule(rule_id="ask", effect=PolicyEffect.ASK, target={"tool_name": "pay"}, capability="tool.local.call"))
    return {"tools": tools, "governance_config": {"enabled": True, "policy": policy}}


@pytest.mark.asyncio
async def test_an_approval_is_told_with_what_an_app_needs_to_answer_it():
    items = []

    async def tell(item):
        items.append(item)

    agent, manager = await _setup([call("p1")], "paid", tell=tell, **_pays())
    try:
        await manager.goals.create("g", outcome="The order is paid", created_by="ada")
        (item,) = await _told(items)
        assert (item.kind, item.goal_id, item.person) == (AttentionKind.APPROVAL, "g", "ada")
        assert item.question.startswith("May steward do this? pay {")
        (approval,) = item.approvals
        await agent.resolve_approval(item.run_id, approval["approval_id"], decision="approve", approver="ada")
        await manager.resume_run(item.run_id)
        await _until(manager, "g", runs=1)
        run = await manager.task_store.get_run(item.run_id)
        assert run.status == RunStatus.COMPLETED
        assert await manager.task_store.claim_notice() is None, "nothing is left to tell"
    finally:
        await manager.shutdown()


@pytest.mark.asyncio
async def test_a_look_between_the_notice_and_its_state_tells_it_all_the_same():
    items = []

    async def tell(item):
        items.append(item)

    agent, manager = await _setup([call("p1")], "paid", tell=tell, start=False, **_pays())
    attendant = manager._supervisor.attendant
    real = attendant.about_run

    async def slowly(*args):
        await real(*args)
        await asyncio.sleep(0.2)

    attendant.about_run = slowly
    await manager.start()
    try:
        await manager.goals.create("g", outcome="The order is paid", created_by="ada")
        await _told(items)
    finally:
        await manager.shutdown()


@pytest.mark.asyncio
async def test_a_question_that_was_answered_before_it_was_told_is_not_told():
    items = []
    agent, manager = await _setup([call("p1")], "paid", tell=items.append, start=False, **_pays())
    await manager.goals.create("g", outcome="The order is paid", created_by="ada")
    run = await manager.run_now("goal.g", wait=True)
    (approval,) = (await agent.get_run(run.run_id))["approvals"]
    await agent.resolve_approval(run.run_id, approval["approval_id"], decision="approve", approver="ada")
    assert await manager._supervisor.attendant.deliver() == 0 and items == []
    await manager.shutdown()


@pytest.mark.asyncio
@pytest.mark.parametrize("policy_asks_too", [False, True])
async def test_the_question_says_that_it_may_have_happened_already(policy_asks_too):
    """Without that, somebody says yes, and the order is paid twice."""
    items, paid = [], []
    given = _pays()
    if not policy_asks_too:
        given["governance_config"]["policy"].rules.ask.pop(0)

    def pay(order_id: str, amount: float) -> dict:
        paid.append(order_id)
        if len(paid) == 1:
            time.sleep(0.5)  # it was paid, and the answer never came back
        return {}

    given["tools"].register_tool("pay", description="Pays.")(pay)
    turns = [[call("p1")], "sent?", [call("p2")], "paid", [call("p3", order_id="7", amount=1)], "paid"]
    agent, manager = await _setup(*turns, tell=items.append, start=False, **given)
    agent.agent.tool_call_timeout = 0.15

    async def wake(yes):
        items.clear()
        run = await manager.run_now("goal.g", wait=True)
        if yes:
            assert run.status == RunStatus.AWAITING_APPROVAL
            await manager._attendant.deliver()
            (approval,) = items[0].approvals
            await agent.resolve_approval(run.run_id, approval["approval_id"], decision="approve", approver="ada")
            await manager.resume_run(run.run_id)
            run = await manager.run_until_terminal(run.run_id, 20)
        assert run.status == RunStatus.COMPLETED, run.error
        return items[0] if yes else None

    try:
        await manager.goals.create("g", outcome="The orders are paid", created_by="ada")
        first = await wake(yes=policy_asks_too)
        assert first is None or first.question.endswith("42}"), "nothing to warn of yet"
        assert [call["tool_name"] for call in (await manager.goals.get("g")).lost] == ["pay"]

        again = await wake(yes=True)

        assert again.question.endswith(
            "An earlier pay call in an earlier run, with the same arguments, may already have "
            "taken effect: its outcome is unknown. Check before you approve this one."
        )
        (approval,) = again.approvals
        assert approval["warning"] in again.question and approval["reason"]
        assert approval["earlier_calls"][0]["same_arguments"] is True
        assert (await manager.goals.get("g")).lost == [], "the yes settled it"
        later = await wake(yes=policy_asks_too)
        assert later is None or "may already" not in later.question
    finally:
        await manager.shutdown()


@pytest.mark.asyncio
async def test_a_goal_to_accept_and_a_goal_that_is_over_are_told():
    items = []
    # A plain function is fine too.
    _, manager = await _setup(note("Alma, Rua Nova", done=True), "ready", tell=items.append)
    try:
        await manager.goals.create("g", outcome="Hotels are listed", created_by="ada")
        (claim,) = await _told(items)
        assert claim.kind == AttentionKind.ACCEPT and claim.person == "ada"
        assert "Is this done? Hotels are listed." in claim.question and "Alma, Rua Nova" in claim.question
        await manager.goals.accept("g")
        _, over = await _told(items, 2)
        assert over.kind == AttentionKind.GOAL_OVER and over.question == 'The goal "Hotels are listed" is met'
        assert claim.id != over.id
        # A stop is no news to whoever asked for it.
        await manager.goals.create("h", outcome="x")
        await manager.goals.stop("h")
        await _told(items, 2)
    finally:
        await manager.shutdown()


@pytest.mark.asyncio
async def test_of_two_that_end_a_goal_at_once_the_one_too_late_takes_nothing_back():
    """Two processes saw the goal met in the same moment. The one whose save
    came second deleted the notice of the first, and the app never heard
    (a long run with faults, 2026-12-30)."""
    items = []
    _, manager = await _setup(note("listed", done=True), "ready", tell=items.append)
    try:
        await manager.goals.create("g", outcome="Hotels are listed")
        await _told(items)
        store = manager.task_store
        save, beaten = store.save_goal, []

        async def save_goal(goal, version):
            if goal.status == GoalStatus.MET and not beaten:
                beaten.append(True)
                await manager.goals.accept("g")
            return await save(goal, version)

        store.save_goal = save_goal
        try:
            await manager.goals.accept("g")
        except GoalClosedError:
            pass  # it was met already
        assert beaten
        _, over = await _told(items, 2)
        assert over.kind == AttentionKind.GOAL_OVER
        assert await store.claim_notice() is None
    finally:
        await manager.shutdown()


@pytest.mark.asyncio
async def test_a_budget_that_ran_out_is_told():
    items = []
    _, manager = await _setup(note("one"), note("two", "n2"), "done", tell=items.append)
    try:
        await manager.goals.create("g", outcome="x", budget=[{"meter": "model_calls", "limit": 1}])
        (item,) = await _told(items)
        assert item.kind == AttentionKind.BUDGET and "ran out of budget" in item.question, item
    finally:
        await manager.shutdown()


@pytest.mark.asyncio
async def test_a_schedule_and_a_goal_that_stopped_for_failures_are_told():
    items = []
    agent, manager = await _setup(tell=items.append)
    agent.llm_connection = Broken()
    try:
        await manager.register_task(
            task_id="t", agent_id="steward", query="q", schedule=EVERY_SECOND, pause_after_failures=1
        )
        (item,) = await _told(items)
        assert (item.kind, item.task_id) == (AttentionKind.PAUSED, "t")
        assert "Task t is paused. 1 run in a row failed." in item.question
        await manager.goals.create("g", outcome="x", pause_after_failures=1)
        _, goal = await _told(items, 2)
        assert goal.kind == AttentionKind.PAUSED
        assert goal.question.startswith('The goal "x" is stopped until somebody resumes it. 1 run in a row')
    finally:
        await manager.shutdown()


@pytest.mark.asyncio
async def test_a_function_that_fails_is_called_again(monkeypatch):
    from omnicoreagent.background.store import base

    monkeypatch.setattr(base, "_NOTICE_CLAIM_SECONDS", 0.2)
    tries = []

    async def tell(item):
        tries.append(item.id)
        if len(tries) < 3:
            raise ConnectionError("the chat is down")

    _, manager = await _setup(note("x", done=True), "ready", tell=tell)
    try:
        await manager.goals.create("g", outcome="x")
        await _told(tries, 3)
        assert len(set(tries)) == 1, "the same id each time, so a repeat can be left out"
    finally:
        await manager.shutdown()


@pytest.mark.asyncio
async def test_a_function_that_hangs_holds_up_no_agent():
    async def tell(item):
        await asyncio.sleep(60)

    _, manager = await _setup(note("x", done=True), "ready", "other work", tell=tell)
    try:
        await manager.goals.create("g", outcome="x")
        await _until(manager, "g", GoalStatus.WAITING)
        await manager.goals.create("h", outcome="y")
        await _until(manager, "h", runs=1)
    finally:
        await asyncio.wait_for(manager.shutdown(), 5)


@pytest.mark.asyncio
async def test_a_long_run_does_not_hold_up_the_news():
    items, tools, busy = [], ToolRegistry(), asyncio.Event()

    @tools.register_tool("work", description="Works.")
    async def work(n: int) -> dict:
        busy.set()
        await asyncio.sleep(3)
        return {}

    _, manager = await _setup([call("w", tool="work", n=1)], "done", tell=items.append, tools=tools)
    try:
        await manager.goals.create("long", outcome="x")
        await asyncio.wait_for(busy.wait(), 5)
        await manager.task_store.save_goal(
            (await manager.goals.get("long")).model_copy(update={"goal_id": "g", "version": 0}), None
        )
        await manager.goals.accept("g", "r1")
        await _told(items, seconds=2)
    finally:
        await manager.shutdown()


@pytest.mark.asyncio
async def test_what_a_dead_process_did_not_tell_is_told_by_the_next(tmp_path):
    store = {"backend": "sql", "url": f"sqlite:///{tmp_path}/tasks.db"}
    # Not started: it saves the news and never delivers it, as one that died.
    _, first = await _setup(tell=lambda item: None, store=store, start=False)
    await first.goals.create("g", outcome="x")
    await first.goals.accept("g", "r1")
    # Died before the state was saved: about nothing, and dropped in the end.
    ghost = Notice(
        key="goal:g:expired:9", agent_id="steward", task_id="goal.g", goal_id="g", state="expired",
        created_at=datetime.now(timezone.utc) - timedelta(minutes=5),
    )
    await first.task_store.save_notice(ghost)
    await first.shutdown()

    items = []
    _, second = await _setup(tell=items.append, store=store)
    try:
        (item,) = await _told(items)
        assert item.question == 'The goal "x" is met'
        store_ = second.task_store
        assert await store_.claim_notice() is None
        with_ghost = [n async for n in _notices(store_)]
        assert with_ghost == []
    finally:
        await second.shutdown()


async def _notices(store):
    from sqlalchemy import select

    backend = getattr(store, "_store", store)
    table = backend._tables.notices
    with backend._connection() as connection:
        for row in connection.execute(select(table.c.notice_key)):
            yield row[0]


@pytest.mark.asyncio
async def test_without_a_function_nothing_is_kept_and_it_says_so_once(monkeypatch):
    from omnicoreagent.background import attention

    said = []
    monkeypatch.setattr(attention.logger, "warning", said.append)
    _, manager = await _setup(note("x", done=True), "ready", tell=None)
    try:
        await manager.goals.create("g", outcome="x")
        await _until(manager, "g", GoalStatus.WAITING)
        await manager.goals.accept("g")
        assert await manager.task_store.claim_notice() is None
        assert len([line for line in said if "has no on_attention" in line]) == 1
    finally:
        await manager.shutdown()
    with pytest.raises(TypeError, match="on_attention"):
        BackgroundAgentManager(task_store="in_memory", on_attention="tell")


@pytest.mark.asyncio
@pytest.mark.parametrize("what", ["goal", "task"])
async def test_the_notice_is_saved_before_the_state_it_is_about(what, monkeypatch):
    """The other way round, a process that dies in between tells nobody."""
    agent, manager = await _setup(Broken(), Broken(), tell=lambda item: None, start=False)
    store, order = manager.task_store, []

    def watch(name, says):
        real = getattr(store, name)

        async def watched(*args, **kwargs):
            if says(*args):
                order.append(name)
            return await real(*args, **kwargs)

        monkeypatch.setattr(store, name, watched)

    watch("save_notice", lambda notice: True)
    watch("save_goal", lambda goal, version: goal.status == GoalStatus.MET)
    watch("set_schedule_paused", lambda task_id, paused: paused and task_id == "t")
    try:
        if what == "goal":
            await manager.goals.create("g", outcome="x")
            await manager.goals.note_progress("g", "did it", done=True)
            order.clear()
            await manager.goals.accept("g")
            assert order == ["save_notice", "save_goal"]
        else:
            await manager.register_task(
                task_id="t", agent_id="steward", query="q", schedule={"type": "manual"}, pause_after_failures=1
            )
            await manager.run_now("t", wait=True)
            assert order == ["save_notice", "set_schedule_paused"]
    finally:
        await manager.shutdown()


@pytest.mark.asyncio
async def test_a_notice_whose_save_failed_is_saved_again():
    """The database had restarted. The save of the notice met the old connection,
    the save of the goal the new one, and nobody heard that it was met."""
    items = []
    agent, manager = await _setup("done", tell=items.append)
    save, tries = manager.task_store.save_notice, []

    async def save_notice(notice):
        tries.append(notice.key)
        if len(tries) < 3:
            raise ConnectionError("terminating connection due to administrator command")
        await save(notice)

    manager.task_store.save_notice = save_notice
    try:
        await manager.goals.create("g", outcome="x")
        await manager.goals.note_progress("g", "did it", done=True)
        (item,) = await _told(items)
        assert item.kind == AttentionKind.ACCEPT and len(set(tries)) == 1
    finally:
        await manager.shutdown()
