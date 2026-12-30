"""An agent chooses when it wakes next, and sets goals of its own, within limits.

An agent on 0.8.2 (2026-12-29) was given a tool that planned its next run. Each
run planned two more, and there were 49 tasks in 8 seconds. Nothing limited it.
A crash right after such a call left the run waiting for a person, only to plan
a wake-up.

What has to hold: one next wake-up, never sooner than the shortest gap nor past
the end; the regular check comes anyway; a goal the agent sets has an end date,
spends its parent's budget, answers to somebody else, and there are only a few.
"""

from __future__ import annotations

import asyncio
from datetime import datetime, timedelta, timezone

import pytest

from omnicoreagent.background import (
    AgentGoals,
    BackgroundAgentManager,
    GoalStatus,
)
from omnicoreagent.background.goals import goal_brief
from omnicoreagent.governance import build_default_policy
from test_goals import _agent, _client, _look_often, _runs, _setup, _shown, _until  # noqa: F401
from test_uncertain_repeat_asks import call


def now():
    return datetime.now(timezone.utc)


def wake(when, why="look again", call_id="w1"):
    return [call(call_id, tool="set_next_wakeup", when=when, why=why)]


def sets(outcome="A list of venues exists", call_id="g1", ends_at=None, **more):
    ends_at = ends_at or (now() + timedelta(days=7)).isoformat()
    return [call(call_id, tool="create_goal", outcome=outcome, ends_at=ends_at, **more)]


async def _creator(*turns, limits=True, start=True, store="in_memory", **config):
    agent = await _agent(*turns, **config)
    manager = BackgroundAgentManager(task_store=store)
    await manager.register_agent("steward", agent, replace=True, creates_goals=limits)
    if start:
        await manager.start()
    return agent, manager


def _tools(agent):
    """The tools the model was last offered."""
    return {tool["function"]["name"] for tool in agent.llm_connection.offered[-1] or []}


def _watch(agent):
    script, agent.llm_connection.offered = agent.llm_connection, []
    llm_call = script.llm_call

    async def watched(messages, tools=None, **kwargs):
        script.offered.append(tools)
        return await llm_call(messages, tools, **kwargs)

    script.llm_call = watched


# --- the next wake-up --------------------------------------------------------


@pytest.mark.asyncio
async def test_the_agent_is_woken_when_it_asked_and_told_why():
    agent, manager = await _setup(wake("1s", "Ada answers on Tuesday"), "waiting for Ada", "looked again")
    try:
        await manager.goals.create("g", outcome="x", check_every="1d", shortest_gap=1)
        goal = await _until(manager, "g", runs=2)
        assert "You asked to be woken now: Ada answers on Tuesday" in _shown(agent)
        assert (goal.next_wakeup, goal.wakeup_reason, goal.woke_for) == (None, None, None)
        first, second = sorted(await _runs(manager, "g"), key=lambda run: run.triggered_at)
        assert (second.triggered_at - first.triggered_at).total_seconds() >= 1
    finally:
        await manager.shutdown()


@pytest.mark.asyncio
async def test_there_is_one_next_wakeup_and_it_keeps_to_the_limits():
    _, manager = await _setup(start=False)
    goals = manager.goals
    ends = now() + timedelta(days=2)
    await goals.create("g", outcome="x", ends_at=ends)

    soon = await goals.set_next_wakeup("g", "10s", "first")
    assert timedelta(seconds=290) < soon.next_wakeup - now() <= timedelta(minutes=5), "the shortest gap"
    moved = await goals.set_next_wakeup("g", (now() + timedelta(days=1)).isoformat(), "second")
    assert moved.wakeup_reason == "second" and moved.next_wakeup - now() > timedelta(hours=23)
    assert "You are woken next at" in goal_brief(moved) and "second" in goal_brief(moved)

    for when, why, said in (
        ("3d", "x", "your goal ends at"),
        ("2020-01-01", "x", "has passed"),
        ("next Tuesday", "x", "must look like"),
        ("1h", " ", "say why"),
    ):
        with pytest.raises(ValueError, match=said):
            await goals.set_next_wakeup("g", when, why)
    assert (await goals.get("g")).wakeup_reason == "second", "a refused one changes nothing"
    # A time with no zone is UTC, as the tool says.
    naive = (now() + timedelta(hours=3)).replace(tzinfo=None, microsecond=0)
    assert (await goals.set_next_wakeup("g", naive.isoformat(), "x")).next_wakeup == naive.replace(tzinfo=timezone.utc)


@pytest.mark.asyncio
async def test_an_agent_that_asks_every_time_wakes_once_per_gap():
    """The runaway agent: every run asks to be woken at once."""
    agent, manager = await _setup(*[turn for n in range(40) for turn in (wake("1s", call_id=f"w{n}"), "again")])
    try:
        await manager.goals.create("g", outcome="x", shortest_gap=1)
        await asyncio.sleep(3.5)
        assert 3 <= len(await _runs(manager, "g")) <= 4
    finally:
        await manager.shutdown()


@pytest.mark.asyncio
async def test_the_regular_check_comes_even_when_the_agent_asked_for_later():
    _, manager = await _setup(wake("1d", "tomorrow"), "one", "two")
    try:
        await manager.goals.create("g", outcome="x", check_every=1, shortest_gap=1)
        goal = await _until(manager, "g", runs=2)
        assert goal.wakeup_reason == "tomorrow", "and what it asked for still stands"
    finally:
        await manager.shutdown()


@pytest.mark.asyncio
async def test_a_wakeup_survives_a_restart_and_a_stop_holds_it(tmp_path):
    store = {"backend": "sql", "url": f"sqlite:///{tmp_path}/tasks.db"}
    _, first = await _setup(store=store, start=False)
    await first.goals.create("g", outcome="x", shortest_gap=1)
    await first.goals.create("held", outcome="x", shortest_gap=1)
    for goal_id in ("g", "held"):
        goal = await first.goals.set_next_wakeup(goal_id, "1s", "after the restart")
        # Only the wake-up it asked for, not its start or its regular check.
        state = await first.task_store.get_schedule_state(goal.task_id)
        await first.task_store.save_schedule_state(
            state.model_copy(update={"next_due_at": now() + timedelta(days=1)})
        )
    await first.goals.stop("held")
    await first.shutdown()

    agent, second = await _setup("back", store=store)
    try:
        await _until(second, "g", runs=1)
        assert "You asked to be woken now: after the restart" in _shown(agent)
        assert await _runs(second, "held") == []
    finally:
        await second.shutdown()


# --- goals the agent sets ----------------------------------------------------


@pytest.mark.asyncio
async def test_only_an_agent_that_your_code_lets_can_set_a_goal():
    agent, manager = await _setup("hello", start=False)
    _watch(agent)
    three = {"create_goal", "my_goals", "stop_goal"}
    for creates_goals, offered in ((None, False), (True, True), (None, True), (False, False)):
        # None: a server registers its agent again, and says nothing about goals.
        await manager.register_agent("steward", agent, replace=True, creates_goals=creates_goals)
        await agent.run("hi", session_id="s1")
        assert (_tools(agent) & three) == (three if offered else set())


@pytest.mark.asyncio
async def test_a_goal_from_a_conversation_is_worked_on_after_it_and_judged_by_someone_else():
    agent, manager = await _creator(
        sets("Three venues are listed", results=[{"text": "Three venues", "target": 3}], check_every="6h"),
        "I will look for venues.",
        [call("n1", tool="note_progress", text="Alma, Rua Nova, Casa Azul", value=3)],
        "Found three.",
    )
    try:
        await agent.run("Find me three venues this week", session_id="chat-1")
        (goal,) = await manager.goals.list()
        assert (goal.created_by, goal.created_by_type, goal.judge) == ("steward", "agent", "developer")
        assert goal.check_every_seconds == 6 * 3600 and goal.parent_goal_id is None

        goal = await _until(manager, goal.goal_id, GoalStatus.WAITING)
        assert goal.reason == "developer has to accept 1 of 1 results"
        assert (await manager.goals.accept(goal.goal_id)).met
    finally:
        await manager.shutdown()


@pytest.mark.asyncio
async def test_the_agent_sees_what_it_set_and_can_stop_it():
    agent, manager = await _creator(
        sets("One"), sets("Two", "g2"), "both set",
        [call("l1", tool="my_goals")], "two are open",
        start=False,
    )
    await agent.run("set two", session_id="chat-1")
    await agent.run("how are they going?", session_id="chat-1")
    shown = _shown(agent)
    assert "One" in shown and "Two" in shown and "left" in shown
    one = next(goal for goal in await manager.goals.list() if goal.outcome == "One")
    mine = await manager.goals.create("yours", outcome="set by your code")

    from test_uncertain_repeat_asks import Script

    agent.llm_connection = Script(
        [call("s1", tool="stop_goal", goal_id=one.goal_id, reason="not needed")],
        [call("s2", tool="stop_goal", goal_id=mine.goal_id, reason="not needed")], "done",
        [call("s3", tool="my_goals")], "none",
    )
    await agent.run("stop them", session_id="chat-1")
    stopped = await manager.goals.get(one.goal_id)
    assert (stopped.status, stopped.reason) == (GoalStatus.STOPPED, "Stopped by steward: not needed")
    assert (await manager.goals.get("yours")).status == GoalStatus.ACTIVE, "not the agent's to stop"
    assert "is not a goal you set in this work" in _shown(agent)

    await agent.run("what have I got?", session_id="chat-2")
    assert "One" not in _shown(agent) and "Two" not in _shown(agent), "another conversation's goals"


@pytest.mark.asyncio
async def test_a_goal_set_while_working_on_one_is_part_of_it():
    agent, manager = await _creator(sets("A list of venues exists", "g1"), "set", "worked")
    ends = now() + timedelta(days=30)
    try:
        await manager.goals.create(
            "event", outcome="The event is booked", created_by="ada", ends_at=ends,
            budget=[{"meter": "model_calls", "limit": 100}],
        )
        await _until(manager, "event", runs=1)
        below = next(goal for goal in await manager.goals.list() if goal.goal_id != "event")
        assert (below.parent_goal_id, below.judge) == ("event", "ada")
        assert [limit["goal_id"] for limit in await manager.goals.budgets_of(below)] == ["event"]
        # Set during background work: it waits for the shortest gap.
        assert await _runs(manager, below.goal_id) == []
        state = await manager.task_store.get_schedule_state(below.task_id)
        assert timedelta(minutes=4) < state.next_due_at - now() <= timedelta(minutes=5)

        await manager.goals.stop("event", by="ada")
        assert (await manager.goals.get(below.goal_id)).status == GoalStatus.STOPPED
    finally:
        await manager.shutdown()


async def _by_agent(manager, name="n", above=None, **more):
    given = dict(
        agent_id="steward", origin="goal:top", above=above, starts_now=False, outcome=name,
        results=None, ends_at=(above.ends_at if above else now() + timedelta(days=5)).isoformat(), check_every="1d",
    )
    return await manager.goals._create_by_agent(f"goal_{name}", **{**given, **more})


@pytest.mark.asyncio
async def test_the_limits_of_what_an_agent_can_set():
    _, manager = await _creator(limits=AgentGoals(at_most=2, longest="10d", budget=[{"meter": "model_calls", "limit": 9}]), start=False)
    top = await manager.goals.create("top", outcome="x", ends_at=now() + timedelta(days=6))
    for more, said in (
        ({"above": top, "ends_at": (now() + timedelta(days=7)).isoformat()}, "can't end later"),
        ({"ends_at": (now() + timedelta(days=11)).isoformat()}, "can last 10d at most"),
        ({"ends_at": (now() - timedelta(days=1)).isoformat()}, "in the past"),
        ({"check_every": "1m"}, "can't be shorter than 5m"),
        ({"outcome": " "}, "needs an outcome"),
    ):
        with pytest.raises(ValueError, match=said):
            await _by_agent(manager, **more)
    first = await _by_agent(manager, "a", above=top)
    assert first.budget[0]["limit"] == 9
    assert (await _by_agent(manager, "a", above=top)).version == first.version, "asked again, the same goal"
    again = await manager.goals._create_by_agent(
        "goal_z", agent_id="steward", origin="goal:top", above=top, starts_now=False, outcome="A",
        results=None, ends_at=top.ends_at.isoformat(), check_every="1d",
    )
    assert again.goal_id == "goal_a", "a later run that sets the same goal gets the one there is"
    await _by_agent(manager, "b", above=first)
    with pytest.raises(ValueError, match="2 goals you set are still open, and 2 is the most"):
        await _by_agent(manager, "c", above=first)
    # Side by side, too: two calls of one turn run at once.
    both = await asyncio.gather(
        *(_by_agent(manager, name, origin="session:s") for name in "defg"), return_exceptions=True
    )
    assert sum(isinstance(item, ValueError) for item in both) == 2
    await manager.goals.stop("goal_a")
    await _by_agent(manager, "c", above=top)

    await manager.goals.stop("top")
    late = await _by_agent(manager, "late", above=top, origin="goal:other")
    assert late.status == GoalStatus.STOPPED, "the goal above it was stopped just before"


@pytest.mark.asyncio
async def test_a_runaway_agent_keeps_to_a_few_goals():
    """Every run sets two more goals. On 0.8.2 that made 49 tasks in 8 seconds."""
    count = iter(range(10_000))
    turns = [turn for _ in range(60) for turn in (
        [*sets(f"g{next(count)}", "a"), *sets(f"g{next(count)}", "b")], "more")]
    _, manager = await _creator(*turns)
    try:
        await manager.goals.create("top", outcome="x", check_every=1)
        await asyncio.sleep(4)
        goals = await manager.goals.list()
        assert len(goals) == 6, "the first one, and the five it may have open"
    finally:
        await manager.shutdown()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "profile, effect", [("permissive-dev", "allow"), ("interactive-dev", "ask"), ("strict-production", "deny")]
)
async def test_a_policy_decides_whether_the_agent_may_set_goals(profile, effect):
    agent, manager = await _creator(
        sets("One"), "done", start=False,
        governance_config={"enabled": True, "policy": build_default_policy(profile)},
    )
    result = await agent.run("set one", session_id="s")
    made = await manager.goals.list()
    assert len(made) == (1 if effect == "allow" else 0)
    assert (result["status"] == "awaiting_approval") == (effect == "ask")


@pytest.mark.asyncio
async def test_choosing_a_wakeup_asks_nobody_in_the_interactive_profile():
    from omnicoreagent.governance import GovernanceEngine
    from omnicoreagent.governance.capabilities import tool_capability_name

    engine = GovernanceEngine(build_default_policy("interactive-dev"))
    rules = engine.policy.rules
    name = tool_capability_name(tool_name="set_next_wakeup", tool_provider="goal")
    assert name in {rule.capability for rule in rules.allow}
    assert tool_capability_name(tool_name="create_goal", tool_provider="goal") == "goal.create"
    assert tool_capability_name(tool_name="stop_goal", tool_provider="goal") == "goal.progress"


def test_the_wakeup_and_the_gap_over_http():
    agent = asyncio.run(_agent("one"))
    with _client(agent) as client:
        made = client.post("/goals", json={"goal_id": "g", "outcome": "x", "shortest_gap": "10m"}).json()
        assert made["shortest_gap_seconds"] == 600 and made["next_wakeup"] is None
        assert client.patch("/goals/g", json={"shortest_gap": "1h"}).json()["shortest_gap_seconds"] == 3600
        assert client.post("/goals", json={"outcome": "x", "shortest_gap": "soon"}).status_code == 422


@pytest.mark.asyncio
async def test_an_agent_can_not_choose_what_checks_its_goal():
    """The tool's own schema refuses it, and so does what the tool does."""
    _, manager = await _creator(start=False)
    manager.goals.check(lambda: True, name="easy")
    goal = await manager.goals._create_by_agent(
        "g", agent_id="steward", origin="session:c", above=None, starts_now=False, outcome="x",
        results=[{"text": "done", "check": "easy"}], ends_at=(now() + timedelta(days=1)).isoformat(),
        check_every="1d",
    )
    assert goal.results[0].check is None


@pytest.mark.asyncio
async def test_two_servers_do_not_get_past_how_many_goals_an_agent_may_have(monkeypatch):
    agent, one = await _creator(limits=AgentGoals(at_most=3), start=False)
    two = BackgroundAgentManager(task_store=one.task_store)
    await two.register_agent("steward", agent, replace=True, creates_goals=AgentGoals(at_most=3))

    real = one.task_store.save_goal

    async def slowly(goal, version):
        await asyncio.sleep(0.02)
        return await real(goal, version)

    monkeypatch.setattr(one.task_store, "save_goal", slowly)

    async def sets_one(manager, number):
        return await manager.goals._create_by_agent(
            f"g{number}", agent_id="steward", origin="session:c", above=None, starts_now=False,
            outcome=f"o{number}", results=None, ends_at=(now() + timedelta(days=1)).isoformat(), check_every="1d",
        )

    made = await asyncio.gather(*(sets_one((one, two)[n % 2], n) for n in range(8)), return_exceptions=True)
    is_open = [goal for goal in await one.goals.list() if goal.is_open]
    assert 1 <= len(is_open) <= 3
    assert all(isinstance(item, ValueError) for item in made if isinstance(item, Exception))
