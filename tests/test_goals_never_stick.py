"""A goal that can go on does, whatever happened in between.

Two reviews (2026-12-29) found goals that read `active` and never woke again:
after a question was answered the way the approvals guide shows, after a crash
between two saves, after a resume that did not finish, and after the policy
changed. A blocked goal said nothing of what it waited for.
"""

from __future__ import annotations

import asyncio
from datetime import datetime, timedelta, timezone

import pytest

from omnicoreagent import OmniServe
from omnicoreagent.background import (
    AttentionKind,
    BackgroundAgentManager,
    Goal,
    GoalClosedError,
    GoalStatus,
    NotYourGoalError,
    RunStatus,
)
from omnicoreagent.background import goals as goals_module
from omnicoreagent.background import waiting as waiting_module
from omnicoreagent.core.model_protocol import ToolRequest
from omnicoreagent.governance import GovernanceEngine, PolicyRule, build_default_policy
from omnicoreagent.governance.hashing import attach_policy_hash
from test_goals import _agent, _look_often, _until, note  # noqa: F401
from test_on_attention import _pays
from test_uncertain_repeat_asks import call


async def _seen(condition, seconds=8):
    for _ in range(int(seconds / 0.02)):
        found = await condition()
        if found:
            return found
        await asyncio.sleep(0.02)
    raise AssertionError("it never happened")


async def _manager(agent, start=True, **settings):
    manager = BackgroundAgentManager(**{"task_store": "in_memory", **settings})
    await manager.register_agent("steward", agent, replace=True)
    if start:
        await manager.start()
    return manager


async def _asking(manager, task_id="goal.g"):
    async def one():
        return [r for r in await manager.list_runs(task_id) if r.status == RunStatus.AWAITING_APPROVAL]

    return (await _seen(one))[0]


async def _approve(agent, run_id):
    (approval,) = [a for a in (await agent.get_run(run_id))["approvals"] if a["status"] == "pending"]
    await agent.resolve_approval(run_id, approval["approval_id"], decision="approve", approver="ada")


# --- a question answered the usual way ---------------------------------------


@pytest.mark.asyncio
@pytest.mark.parametrize("kind", ["goal", "task"])
async def test_agent_resume_ends_the_wait_and_the_run_keeps_its_goal(kind):
    """The approvals guide shows resolve_approval, then agent.resume."""
    turns = [[call("p1")], *([note("paid", done=True)] if kind == "goal" else []), "all paid"]
    agent = await _agent(*turns, **_pays())
    manager = await _manager(agent)
    try:
        task_id = "goal.g" if kind == "goal" else "t"
        if kind == "goal":
            await manager.goals.create("g", outcome="It is paid", created_by="ada")
        else:
            await manager.register_task(
                task_id="t", agent_id="steward", query="q", schedule={"type": "manual"}
            )
            await manager.run_now("t")
        run = await _asking(manager, task_id)
        await _approve(agent, run.run_id)

        result = await agent.resume(run.run_id)

        assert result["status"] == "success"
        ended = await manager.get_run(run.run_id)
        assert (ended.status, ended.result_preview) == (RunStatus.COMPLETED, "all paid")
        assert await manager.resume_run(run.run_id) == ended, "calling both is no error"
        if kind == "goal":
            goal = await manager.goals.get("g")
            assert goal.status == GoalStatus.WAITING, "the goal's own tools were there"
        else:
            assert (await manager.run_now("t")).status != RunStatus.SKIPPED
    finally:
        await manager.shutdown()


@pytest.mark.asyncio
async def test_the_goal_is_judged_when_a_clients_run_of_it_ends():
    agent = await _agent([call("p1")], "all paid", **_pays())
    manager = await _manager(agent, start=False)
    paid = []
    manager.goals.check(lambda: bool(paid), name="paid")
    await manager.start()
    try:
        await manager.goals.create("g", outcome="It is paid", results=[{"text": "paid", "check": "paid"}])
        run = await _asking(manager)
        await _approve(agent, run.run_id)
        paid.append(True)
        await agent.resume(run.run_id)
        assert (await manager.goals.get("g")).status == GoalStatus.MET
    finally:
        await manager.shutdown()


@pytest.mark.asyncio
async def test_a_stop_reaches_a_run_that_a_client_resumed():
    began = asyncio.Event()
    given = _pays()

    @given["tools"].register_tool("wait")
    async def wait() -> dict:
        """Waits."""
        began.set()
        await asyncio.sleep(0.3)
        return {}

    agent = await _agent([call("p1")], [ToolRequest("w", "wait", "{}")], [ToolRequest("w2", "wait", "{}")], "x", **given)
    manager = await _manager(agent)
    try:
        await manager.goals.create("g", outcome="It is paid", created_by="ada")
        run = await _asking(manager)
        await _approve(agent, run.run_id)
        resumed = asyncio.create_task(agent.resume(run.run_id))
        await asyncio.wait_for(began.wait(), 5)

        await manager.goals.stop("g", by="ada")

        with pytest.raises(ValueError, match="was stopped"):
            await asyncio.wait_for(resumed, 5)
        calls = [c["tool_call_id"] for c in (await agent.get_run(run.run_id))["tool_calls"]]
        assert "w2" not in calls, "it went on after the stop"
    finally:
        await manager.shutdown()


@pytest.mark.asyncio
async def test_a_client_that_died_while_it_went_on_leaves_the_run_to_the_worker(monkeypatch):
    monkeypatch.setattr(waiting_module, "CHECK_EVERY_SECONDS", 0.05)
    agent = await _agent([call("p1")], "all paid", **_pays())
    manager = await _manager(agent)
    try:
        await manager.goals.create("g", outcome="It is paid", created_by="ada")
        run = await _asking(manager)
        record = await agent.memory_router.get_run_state(run.run_id)
        version = record.pop("version")
        record["approvals"][0].update(status="approved", decision="approve")
        record.update(status="running", heartbeat_at="2026-01-01T00:00:00+00:00")
        await agent.memory_router.save_run_state(record, expected_version=version)

        async def done():
            return (await manager.get_run(run.run_id)).status == RunStatus.COMPLETED

        await _seen(done)
    finally:
        await manager.shutdown()


def test_over_http_a_person_answers_and_the_goal_goes_on():
    """/background/runs/{id}/resume is for staff: /runs/{id}/resume is what a user has."""
    from fastapi.testclient import TestClient
    import time

    agent = asyncio.run(_agent([call("p1")], "all paid", **_pays()))
    with TestClient(OmniServe(agent).app) as client:
        client.post("/background/agents", json={"replace": True})
        client.post("/goals", json={"goal_id": "g", "outcome": "It is paid"})
        for _ in range(100):
            waiting = [
                r for r in client.get("/background/runs").json()["runs"] if r["status"] == "awaiting_approval"
            ]
            if waiting:
                break
            time.sleep(0.05)
        run_id = waiting[0]["run_id"]
        assert client.get("/goals/g").json()["reason"] == "Waiting for approval: pay"
        approval = client.get(f"/runs/{run_id}").json()["approvals"][0]["approval_id"]
        client.post(f"/runs/{run_id}/approvals/{approval}", json={"decision": "approve", "approver": "ada"})
        assert client.post(f"/runs/{run_id}/resume").json()["status"] == "success"
        runs = client.get("/background/runs").json()["runs"]
        assert [r["status"] for r in runs if r["run_id"] == run_id] == ["completed"]
        assert client.get("/goals/g").json()["reason"] is None


# --- a crash between two saves -----------------------------------------------


class Died(BaseException):
    """Stands for the process: nothing catches it on the way out."""


@pytest.mark.asyncio
@pytest.mark.parametrize("how", ["reject", "resume", "change"])
async def test_a_crash_after_it_was_saved_as_active_does_not_leave_it_asleep(how, monkeypatch):
    agent = await _agent(*([] if how == "resume" else [note("did it", done=True), "ok"]))
    manager = await _manager(agent, start=False)
    try:
        await manager.goals.create("g", outcome="o", created_by="ada")
        if how == "resume":
            await manager.goals.stop("g")
        else:
            await manager.start()
            await _until(manager, "g", GoalStatus.WAITING)
            await manager.shutdown()
        store = manager.task_store
        assert (await store.get_schedule_state("goal.g")).paused
        real = store.set_schedule_paused

        async def die(*args, **kwargs):
            raise Died

        monkeypatch.setattr(store, "set_schedule_paused", die)
        with pytest.raises(Died):
            if how == "reject":
                await manager.goals.reject("g", "r1", "again", by="ada")
            elif how == "resume":
                await manager.goals.resume("g")
            else:
                await manager.goals.change("g", results=["something else"])
        monkeypatch.setattr(store, "set_schedule_paused", real)
        runs = len(await manager.list_runs("goal.g"))

        after = await _manager(agent, task_store=store)

        async def woke():
            return len(await after.list_runs("goal.g")) > runs

        await _seen(woke)
        assert not (await store.get_schedule_state("goal.g")).paused
        await after.shutdown()
    finally:
        await manager.shutdown()


@pytest.mark.asyncio
async def test_a_crash_before_the_wake_up_is_set_does_not_lose_it(monkeypatch):
    """The regular check is a day away: a rejection was read a day late."""
    agent = await _agent(note("did it", done=True), "ok")
    manager = await _manager(agent)
    await manager.goals.create("g", outcome="o", created_by="ada")
    await _until(manager, "g", GoalStatus.WAITING)
    await manager.shutdown()
    store = manager.task_store
    real = store.save_schedule_state

    async def die(state):
        raise Died

    monkeypatch.setattr(store, "save_schedule_state", die)
    with pytest.raises(Died):
        await manager.goals.reject("g", "r1", "again", by="ada")
    monkeypatch.setattr(store, "save_schedule_state", real)

    after = await _manager(agent, task_store=store)
    try:
        async def woke():
            return len(await after.list_runs("goal.g")) > 1

        await _seen(woke)
    finally:
        await after.shutdown()


@pytest.mark.asyncio
async def test_a_resume_that_did_not_finish_is_finished_by_the_next(monkeypatch):
    manager = await _manager(await _agent(), start=False)
    await manager.goals.create("top", outcome="o", created_by="ada")
    below = Goal(
        goal_id="below", agent_id="steward", outcome="b", created_by="steward", created_by_type="agent",
        answers_to="ada", parent_goal_id="top", origin="goal:top",
        ends_at=datetime.now(timezone.utc) + timedelta(days=9),
    )
    await manager.goals._start(below)
    await manager.goals.stop("top", by="ada")
    real = manager.task_store.save_goal

    async def fail(goal, version):
        if goal.goal_id == "below":
            raise ConnectionError("the store went away")
        return await real(goal, version)

    monkeypatch.setattr(manager.task_store, "save_goal", fail)
    with pytest.raises(ConnectionError):
        await manager.goals.resume("top", by="ada")
    monkeypatch.setattr(manager.task_store, "save_goal", real)
    with pytest.raises(NotYourGoalError):
        await manager.goals.resume("top", by="ben")

    await manager.goals.resume("top", by="ada")

    assert (await manager.goals.get("below")).status == GoalStatus.ACTIVE
    with pytest.raises(GoalClosedError, match="nothing to resume"):
        await manager.goals.resume("top", by="ada")


# --- the policy changed, or the worker has no check --------------------------


def _policy(name):
    policy = build_default_policy("permissive-dev")
    policy.rules.deny.insert(0, PolicyRule(f"no_{name}", "deny", "tool.local.call", target={"tool_name": name}))
    return GovernanceEngine(attach_policy_hash(policy))


@pytest.mark.asyncio
@pytest.mark.parametrize("how", ["resume", "change", "stop and resume"])
async def test_after_a_new_policy_whoever_set_the_goal_has_it_go_on(how, monkeypatch):
    agent, items = await _agent(), []
    manager = await _manager(agent, start=False, governance_engine=_policy("a"))
    await manager.goals.create("g", outcome="It is paid", created_by="ada")

    after = await _manager(
        agent, task_store=manager.task_store, governance_engine=_policy("b"), on_attention=items.append
    )
    try:
        async def told():
            return items

        await _seen(told)
        (item,) = items
        assert (item.kind, item.goal_id, item.person) == (AttentionKind.PAUSED, "g", "ada")
        assert 'The goal "It is paid" is paused.' in item.question and "goals.resume('g')" in item.question
        assert "different policy snapshot" in (await after.goals.get("g")).reason

        if how == "change":
            await after.goals.change("g", check_every="2d", by="ada")
        else:
            if how != "resume":
                await after.goals.stop("g", by="ada")
            await after.goals.resume("g", by="ada")

        goal = await _until(after, "g", GoalStatus.ACTIVE, runs=1)
        (run,) = await after.list_runs("goal.g")
        assert (await after.wait_for_run(run.run_id, 10)).status == RunStatus.COMPLETED
        assert (await after.goals.get("g")).reason is None and goal.met is False
    finally:
        await after.shutdown()


@pytest.mark.asyncio
async def test_the_run_that_waited_under_the_old_policy_ends(monkeypatch):
    """Whoever answered it would have had it go on under rules that are gone."""
    agent = await _agent([call("p1")], "paid", **_pays())
    manager = await _manager(agent, governance_engine=_policy("a"))
    await manager.goals.create("g", outcome="It is paid", created_by="ada")
    run = await _asking(manager, "goal.g")
    await manager.shutdown()

    after = await _manager(agent, start=False, task_store=manager.task_store, governance_engine=_policy("b"))
    try:
        await after.goals.change("g", check_every="2d", by="ada")
        assert (await after.get_run(run.run_id)).status == RunStatus.CANCELLED
    finally:
        await after.shutdown()


@pytest.mark.asyncio
async def test_a_goal_that_is_stopped_while_the_look_wakes_it_stays_asleep(monkeypatch):
    manager = await _manager(await _agent(), start=False)
    goal = await manager.goals.create("g", outcome="o", created_by="ada")
    store, real = manager.task_store, manager.task_store.set_schedule_paused
    await manager.goals._rest(goal)  # what a crash leaves: it goes on, asleep
    assert (await store.get_schedule_state("goal.g")).paused

    async def stopped_just_then(task_id, paused, **kwargs):
        monkeypatch.setattr(store, "set_schedule_paused", real)
        await manager.goals.stop("g", by="ada")
        return await real(task_id, paused, **kwargs)

    monkeypatch.setattr(store, "set_schedule_paused", stopped_just_then)
    await manager.goals._look_after(goal)
    assert (await manager.goals.get("g")).status == GoalStatus.STOPPED
    assert (await store.get_schedule_state("goal.g")).paused


@pytest.mark.asyncio
async def test_a_worker_without_the_goals_check_leaves_its_runs_to_one_that_has_it(monkeypatch, caplog):
    monkeypatch.setattr(goals_module, "NOBODY_AFTER_SECONDS", 0.5)
    first = await _manager(await _agent(), start=False)
    first.goals.check(lambda: False, name="paid")
    await first.goals.create("g", outcome="o", results=[{"text": "paid", "check": "paid"}])
    without = await _agent()
    worker = await _manager(without, task_store=first.task_store)
    await asyncio.sleep(1)
    assert without.llm_connection.calls == [], "it spent on a goal that it can't settle"
    assert caplog.text.count("no check named paid") == 1
    assert (await worker.goals.get("g")).reason == "Its run waits for a worker that has its check: paid"
    # The others' work goes on, and what it leaves is not touched.
    await worker.register_task(task_id="t", agent_id="steward", query="q", schedule={"type": "manual"})
    assert (await worker.run_now("t", wait=True)).status == RunStatus.COMPLETED
    (left,) = await worker.list_runs("goal.g")
    assert (left.status, left.lease_generation) == (RunStatus.QUEUED, 1), "claimed once, and not again"

    having = await _agent()
    other = await _manager(having, start=False, task_store=first.task_store)
    other.goals.check(lambda: False, name="paid")
    await other.start()
    try:
        async def ran():
            return having.llm_connection.calls

        await _seen(ran, seconds=2)  # at once, though the first one polls beside it
        assert (await worker.goals.get("g")).reason is None
    finally:
        await other.shutdown()
        await worker.shutdown()


# --- what it waits for --------------------------------------------------------


@pytest.mark.asyncio
async def test_a_goal_says_what_holds_it():
    agent = await _agent([call("p1")], **_pays())
    manager = await _manager(agent)
    try:
        await manager.goals.create("g", outcome="It is paid")
        await manager.goals.create("h", outcome="later")
        await _asking(manager)
        assert (await manager.goals.get("g")).reason == "Waiting for approval: pay"
        assert {g.goal_id: g.reason for g in await manager.goals.list()} == {
            "g": "Waiting for approval: pay", "h": None,
        }
        assert (await manager.task_store.get_goal("g")).reason is None, "it is read, not kept"
        await manager.pause_task("goal.h")
        assert (await manager.goals.get("h")).reason == "Its schedule is paused"
        await manager.stop_agent("steward", reason="too many emails")
        assert (await manager.goals.get("g")).reason.endswith("UTC: too many emails")
    finally:
        await manager.shutdown()
