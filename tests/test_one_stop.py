"""One call stops a goal or an agent, and it stays stopped.

On 0.8.2 (2026-12-29) every task of an agent was paused while one of its runs was
busy. The run went on and planned more work, and 6 seconds later there were 5
runs. Pausing everything and cancelling every run did hold, by hand.

The stop is saved before anything is cancelled. Then it is read where work
starts: when a schedule is due, when a run is claimed, and before each tool call.
"""

from __future__ import annotations

import asyncio
import random

import pytest

from omnicoreagent import OmniCoreAgent
from omnicoreagent.background import (
    AgentStop,
    AgentStoppedError,
    BackgroundAgentManager,
    Goal,
    GoalClosedError,
    GoalStatus,
    NotYourGoalError,
    RunStatus,
)
from omnicoreagent.background import goals as goals_module
from omnicoreagent.core.tools.local_tools_registry import ToolRegistry
from test_goals import _agent, _look_often, _runs, _setup, _shown, _until  # noqa: F401
from test_run_record_survives_trouble import Script
from test_uncertain_repeat_asks import call


class Busy:
    """A tool that takes a while and counts what it did."""

    def __init__(self, seconds=0.3):
        self.started, self.finished, self.tools = 0, 0, ToolRegistry()

        @self.tools.register_tool("work", description="Works.")
        async def work(n: int = 0) -> dict:
            self.started += 1
            await asyncio.sleep(seconds)
            self.finished += 1
            return {}

    async def wait(self, started=1):
        for _ in range(400):
            if self.started >= started:
                return
            await asyncio.sleep(0.01)
        raise AssertionError("it never started")


def works(times=20):
    return [[call(f"w{n}", tool="work", n=n)] for n in range(times)]


@pytest.mark.asyncio
async def test_stopping_a_goal_ends_its_run_and_nothing_of_it_starts_again():
    busy = Busy()
    _, manager = await _setup(*works(), tools=busy.tools)
    try:
        await manager.goals.create("g", outcome="x", check_every=1)
        await busy.wait()

        goal = await manager.goals.stop("g", reason="wrong person")

        assert (goal.status, goal.reason) == (GoalStatus.STOPPED, "Stopped by developer: wrong person")
        (run,) = await _runs(manager, "g")
        assert run.status == RunStatus.CANCELLED
        assert [item["tool_name"] for item in goal.lost] == ["work"], "the call it cut off is named"
        await asyncio.sleep(1.4)
        assert busy.started == 1 and len(await _runs(manager, "g")) == 1
        again = await manager.goals.stop("g")
        assert again.reason == goal.reason, "stopping twice changes nothing"
        with pytest.raises(GoalClosedError, match="is stopped"):
            await manager.goals.note_progress("g", "still here")
    finally:
        await manager.shutdown()


@pytest.mark.asyncio
async def test_a_stopped_goal_goes_on_only_when_told_to():
    agent, manager = await _setup("one", "two")
    try:
        await manager.goals.create("g", outcome="x", created_by="ada")
        await _until(manager, "g", runs=1)
        with pytest.raises(NotYourGoalError):
            await manager.goals.stop("g", by="tunde")
        await manager.goals.stop("g", by="ada")
        with pytest.raises(NotYourGoalError):
            await manager.goals.resume("g", by="tunde")

        assert (await manager.goals.resume("g", by="ada")).status == GoalStatus.ACTIVE
        await _until(manager, "g", runs=2)
        assert len(agent.llm_connection.calls) == 2
        with pytest.raises(GoalClosedError, match="is active"):
            await manager.goals.resume("g")
    finally:
        await manager.shutdown()


async def _family(manager):
    """top -> middle -> low, and a goal of its own beside them."""
    await manager.goals.create("top", outcome="x")
    for name, above in (("middle", "top"), ("low", "middle")):
        await manager.task_store.save_goal(
            Goal(goal_id=name, agent_id="steward", outcome="x", parent_goal_id=above,
                 created_by="steward", created_by_type="agent"), None,
        )
    await manager.goals.create("other", outcome="x")


async def _statuses(manager):
    return {goal.goal_id: goal.status.value for goal in await manager.goals.list()}


@pytest.mark.asyncio
async def test_stopping_a_goal_stops_every_goal_under_it_and_resume_brings_them_back():
    _, manager = await _setup(start=False)
    await _family(manager)
    await manager.goals.stop("low")

    await manager.goals.stop("top")
    assert await _statuses(manager) == {
        "top": "stopped", "middle": "stopped", "low": "stopped", "other": "active",
    }
    assert (await manager.goals.get("middle")).reason == "The goal above it was stopped"

    await manager.goals.resume("top")
    assert await _statuses(manager) == {
        "top": "active", "middle": "active", "low": "stopped", "other": "active",
    }, "the one that was stopped on its own stays so"


@pytest.mark.asyncio
async def test_a_goal_the_stop_did_not_reach_is_stopped_at_the_next_look():
    """The process died between the stop of a goal and the stop of those under it."""
    _, manager = await _setup(start=False)
    await _family(manager)
    top = await manager.goals.get("top")
    top.status = GoalStatus.STOPPED
    await manager.task_store.save_goal(top, top.version)

    await manager.goals.look()
    assert await _statuses(manager) == {
        "top": "stopped", "middle": "stopped", "low": "stopped", "other": "active",
    }
    with pytest.raises(GoalClosedError, match="under top, which is stopped"):
        await manager.goals.resume("middle")
    await manager.goals.resume("top")
    assert set((await _statuses(manager)).values()) == {"active"}


@pytest.mark.asyncio
async def test_a_goal_that_is_met_stops_the_goals_under_it():
    _, manager = await _setup(start=False)
    await _family(manager)
    await manager.goals.accept("top", "r1")
    assert await _statuses(manager) == {
        "top": "met", "middle": "stopped", "low": "stopped", "other": "active",
    }


@pytest.mark.asyncio
async def test_stopping_an_agent_holds_its_schedules_runs_and_goals_until_it_is_resumed():
    busy = Busy()
    agent, manager = await _setup(*works(), tools=busy.tools)
    try:
        await manager.register_task(
            task_id="nightly", agent_id="steward", query="q", schedule={"type": "interval", "seconds": 1}
        )
        await manager.register_task(
            task_id="by_hand", agent_id="steward", query="q", schedule={"type": "interval", "seconds": 1}
        )
        await manager.pause_task("by_hand")
        await manager.goals.create("g", outcome="x")
        await busy.wait()

        lost = await manager.stop_agent("steward", reason="too many emails")

        assert [item["tool_name"] for item in lost] == ["work"]
        before = busy.started
        await asyncio.sleep(1.5)
        assert busy.started == before
        for start in (manager.run_now("nightly"), manager.enqueue_event_run("nightly", {"topic": "t", "payload": {}})):
            with pytest.raises(AgentStoppedError, match="too many emails.*resume_agent"):
                await start

        await manager.resume_agent("steward")
        await busy.wait(started=before + 1)
        assert (await manager.task_store.get_schedule_state("by_hand")).paused, "a person paused it"
        with pytest.raises(Exception, match="Agent not found"):
            await manager.stop_agent("nobody")
    finally:
        await manager.shutdown()


@pytest.mark.asyncio
async def test_a_restart_does_not_bring_a_stopped_agent_back(tmp_path):
    store = {"backend": "sql", "url": f"sqlite:///{tmp_path}/tasks.db"}
    _, first = await _setup(store=store, start=False)
    await first.register_task(task_id="t", agent_id="steward", query="q", schedule={"type": "interval", "seconds": 1})
    await first.goals.create("g", outcome="x")
    await first.stop_agent("steward")
    await first.shutdown()

    # The new process registers the agent and its task again, as it always does.
    agent, second = await _setup("woken", store=store, start=False)
    await second.register_task(
        task_id="t2", agent_id="steward", query="q", schedule={"type": "interval", "seconds": 1}, replace=True
    )
    await second.start()
    try:
        await asyncio.sleep(1.6)
        assert agent.llm_connection.calls == []
        state = await second.task_store.get_schedule_state("t2")
        assert state.paused and "Agent stopped" in state.paused_reason
    finally:
        await second.shutdown()


@pytest.mark.asyncio
@pytest.mark.parametrize("what", ["goal", "agent"])
async def test_a_run_in_another_process_starts_no_further_tool_call(tmp_path, what):
    """A cancel from another process is noticed at the next heartbeat, a quarter
    of the lease later: 7.5 seconds here. The next tool call asks first."""
    store = {"backend": "sql", "url": f"sqlite:///{tmp_path}/tasks.db"}
    busy = Busy(seconds=0.2)
    _, runner = await _setup(*works(), store=store, tools=busy.tools)
    other = BackgroundAgentManager(task_store=store)
    try:
        await runner.goals.create("g", outcome="x")
        await busy.wait()
        if what == "goal":
            await other.goals.stop("g", wait_seconds=3)
        else:
            await other.stop_agent("steward", wait_seconds=3)
        assert busy.started <= 2 and busy.finished == busy.started, "the call in progress ended"
        (run,) = await _runs(runner, "g")
        assert run.status == RunStatus.CANCELLED
    finally:
        await runner.shutdown()
        await other.shutdown()


@pytest.mark.asyncio
@pytest.mark.parametrize("seed", range(6))
async def test_a_stop_at_any_moment_holds(seed, monkeypatch):
    monkeypatch.setattr(goals_module, "LOOK_EVERY_SECONDS", 0.02)
    busy = Busy(seconds=0.02)
    _, manager = await _setup(*works(200), tools=busy.tools)
    try:
        await _family(manager)
        await asyncio.sleep(random.Random(seed).random() * 0.5)
        if seed % 2:
            await manager.stop_agent("steward")
        else:
            await manager.goals.stop("top")
            await manager.goals.stop("other")
        after = busy.started
        await asyncio.sleep(0.4)
        assert busy.started == after
        assert await manager.task_store.list_active_runs() == []
    finally:
        await manager.shutdown()


@pytest.mark.asyncio
async def test_a_policy_that_asks_about_background_work_never_holds_up_a_stop():
    from omnicoreagent.governance import GovernanceEngine, PolicyEffect, PolicyRule, build_default_policy

    _, manager = await _setup(start=False)
    await manager.goals.create("g", outcome="x")
    policy = build_default_policy("permissive-dev")
    policy.rules.ask.insert(0, PolicyRule(rule_id="ask", effect=PolicyEffect.ASK, capability="background.*"))
    manager.governance_engine = GovernanceEngine(policy)
    assert (await manager.goals.stop("g")).status == GoalStatus.STOPPED
    assert await manager.stop_agent("steward") == []


def test_stop_and_resume_over_http():
    from test_goals import _client

    agent = asyncio.run(_agent("one", "two", "three"))
    with _client(agent) as client:
        client.post("/goals", json={"goal_id": "trip", "outcome": "x", "created_by": "ada"})
        assert client.post("/goals/trip/stop", json={"by": "tunde"}).status_code == 403
        assert client.post("/goals/trip/stop", json={"by": "ada", "reason": "later"}).json()["reason"] == "Stopped by ada: later"
        assert client.post("/goals/trip/resume", json={"by": "ada"}).json()["status"] == "active"
        client.post("/background/tasks", json={"task_id": "t", "query": "q", "schedule": {"type": "manual"}})
        assert client.post("/background/agents/steward/stop").json() == {"status": "stopped", "lost": []}
        refused = client.post("/background/tasks/t/run", json={})
        assert refused.status_code == 409 and "Agent stopped" in refused.json()["detail"]
        assert client.post("/background/agents/steward/resume").json()["status"] == "resumed"
        assert client.post("/background/tasks/t/run", json={"wait": True}).status_code == 200
        assert client.post("/background/agents/nobody/stop").status_code == 404


@pytest.mark.asyncio
async def test_a_run_that_was_claimed_just_before_the_stop_does_not_start():
    agent, manager = await _setup("never", start=False)
    try:
        await manager.goals.create("g", outcome="x")
        run = await manager.run_now("goal.g")
        claimed = await manager.task_store.claim_run(run.run_id, manager.worker_id, 30)
        # The stop reaches the store, and not this run: its cancel came too late.
        await manager.task_store.save_agent_stop(AgentStop(agent_id="steward", reason="enough"))
        await manager._run_claimed(claimed)
        ended = await manager.get_run(run.run_id)
        assert ended.status == RunStatus.CANCELLED and "enough" in ended.error
        assert agent.llm_connection.calls == []
    finally:
        await manager.shutdown()


@pytest.mark.asyncio
async def test_a_stop_from_another_process_reaches_a_sub_agent_too(tmp_path):
    store = {"backend": "sql", "url": f"sqlite:///{tmp_path}/tasks.db"}
    busy = Busy(seconds=0.2)
    helper = await _agent(*works(), name="helper", tools=busy.tools)
    lead = OmniCoreAgent(
        name="steward", system_instruction="x", sub_agents=[helper],
        model_config={"provider": "openai", "model": "gpt-5.4-mini", "api_key": "k"},
        agent_config={"guardrail_mode": "off", "enable_workspace_files": False},
    )
    await lead.initialize()
    lead.llm_connection = Script([call("d", tool="delegate_helper", query="work")], "done")
    runner = BackgroundAgentManager(task_store=store)
    await runner.register_agent("steward", lead)
    await runner.start()
    other = BackgroundAgentManager(task_store=store)
    try:
        await runner.goals.create("g", outcome="x")
        await busy.wait()
        await other.goals.stop("g", wait_seconds=3)
        assert busy.started <= 2, "the sub-agent went on"
    finally:
        await runner.shutdown()
        await other.shutdown()
