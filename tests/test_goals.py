"""Goals: work that lasts longer than one run, judged by its outcome.

A small persistent agent built on 0.8.2 (2026-12-29) needed 83 lines of its own
to know what it was working toward, what was done and when to stop. A task is a
question and a schedule: every run starts from the same question.

What has to hold: the same `manager.goals` whoever sets the goal; done and left
come from the results; a check decides where there is one, and otherwise the
person who set the goal; the agent never settles its own; nothing moves the bar
but the person who set it; and a crash at any point loses nothing.
"""

from __future__ import annotations

import asyncio
import json
from datetime import datetime, timedelta, timezone

import pytest

from omnicoreagent import OmniCoreAgent
from omnicoreagent.background import (
    BackgroundAgentManager,
    Goal,
    GoalAlreadyExistsError,
    GoalClosedError,
    GoalConflictError,
    GoalNotFoundError,
    GoalResult,
    GoalStatus,
    NotYourGoalError,
    RunStatus,
)
from omnicoreagent.background import goals as goals_module
from omnicoreagent.background.goals import goal_brief
from omnicoreagent.core.tools.local_tools_registry import ToolRegistry
from omnicoreagent.governance import build_default_policy
from test_uncertain_repeat_asks import Script, call


@pytest.fixture(autouse=True)
def _look_often(monkeypatch):
    monkeypatch.setattr(goals_module, "LOOK_EVERY_SECONDS", 0.05)


def note(text, call_id="n1", **more):
    return [call(call_id, tool="note_progress", text=text, **more)]


async def _agent(*turns, name="steward", tools=None, **config):
    agent = OmniCoreAgent(
        name=name, system_instruction="x", local_tools=tools,
        model_config={"provider": "openai", "model": "gpt-5.4-mini", "api_key": "k"},
        agent_config={"guardrail_mode": "off", "enable_workspace_files": False, **config},
    )
    await agent.initialize()
    agent.llm_connection = Script(*turns)
    return agent


async def _setup(*turns, store="in_memory", start=True, **config):
    agent = await _agent(*turns, **config)
    manager = BackgroundAgentManager(task_store=store)
    await manager.register_agent("steward", agent, replace=True)
    if start:
        await manager.start()
    return agent, manager


async def _until(manager, goal_id, *statuses, runs=None, seconds=10.0):
    """The goal once it has one of the statuses, or once ``runs`` have ended."""
    deadline = asyncio.get_running_loop().time() + seconds
    while True:
        goal = await manager.goals.get(goal_id)
        ended = [
            run for run in await manager.list_runs(task_id=goal.task_id)
            if run.status not in {RunStatus.QUEUED, RunStatus.CLAIMED, RunStatus.RUNNING, RunStatus.SKIPPED}
        ]
        if (statuses and goal.status in statuses) or (runs is not None and len(ended) >= runs):
            await asyncio.sleep(0.1)  # what follows the run's end
            return await manager.goals.get(goal_id)
        assert asyncio.get_running_loop().time() < deadline, (goal.status, goal.reason, ended)
        await asyncio.sleep(0.02)


def _shown(agent, index=-1):
    return str(agent.llm_connection.calls[index])


async def _runs(manager, goal_id):
    return await manager.list_runs(task_id=f"goal.{goal_id}")


# --- the developer sets it, and a function decides --------------------------


@pytest.mark.asyncio
async def test_a_function_decides_and_the_goal_ends_when_every_result_is_met():
    agent, manager = await _setup("Ada and Ben are asked.", "Both said yes.")
    said_yes = [1, 5]

    @manager.goals.check
    async def count_accepted():
        return said_yes.pop(0) if len(said_yes) > 1 else said_yes[0]

    try:
        goal = await manager.goals.create(
            "docs-reviewers",
            outcome="Five people have agreed to review the docs",
            results=[GoalResult(text="Five people said yes", target=5, check="count_accepted")],
            ends_at="2099-01-29",
        )
        assert goal.agent_id == "steward", "the only registered agent"
        assert (goal.status, goal.created_by) == (GoalStatus.ACTIVE, "developer")
        assert [item.text for item in goal.left] == ["Five people said yes"] and goal.done == []

        met = await _until(manager, "docs-reviewers", GoalStatus.MET)

        assert met.done[0].value == 5 and met.done[0].met_by == "count_accepted"
        assert met.left == [] and met.met and met.closed_at is not None
        state = await manager.task_store.get_schedule_state(goal.task_id)
        assert state.paused and "met" in state.paused_reason
        shown = _shown(agent, 0)
        assert "Your goal: Five people have agreed to review the docs" in shown
        assert "NOT MET YET. 1 of 5 so far. A check decides it." in shown
        assert "Wake-up note:" in shown
    finally:
        await manager.shutdown()


@pytest.mark.asyncio
async def test_a_goal_that_is_already_met_does_not_wake_the_agent():
    agent, manager = await _setup("never asked")
    manager.goals.check(lambda: True, name="already")
    try:
        await manager.goals.create("g", outcome="The page is up", results=[{"text": "It answers", "check": "already"}])
        await _until(manager, "g", GoalStatus.MET)
        assert agent.llm_connection.calls == []
        (run,) = await _runs(manager, "g")
        assert run.status == RunStatus.CANCELLED and "its goal is met" in run.error
    finally:
        await manager.shutdown()


@pytest.mark.asyncio
@pytest.mark.parametrize("says", [None, "yes", 3, RuntimeError("the CRM is down")])
async def test_a_check_that_cannot_tell_changes_nothing(says):
    _, manager = await _setup("looked")

    def odd():
        if isinstance(says, Exception):
            raise says
        return says

    manager.goals.check(odd)
    try:
        await manager.goals.create("g", outcome="x", results=[{"text": "y", "check": "odd"}])
        goal = await _until(manager, "g", runs=1)
        assert goal.status == GoalStatus.ACTIVE and len(goal.left) == 1
    finally:
        await manager.shutdown()


@pytest.mark.asyncio
async def test_an_agents_claim_does_not_settle_a_result_that_has_a_check():
    agent, manager = await _setup(note("All five said yes, trust me", done=True), "done")
    manager.goals.check(lambda goal: len(goal.notes) > 99, name="count")
    try:
        await manager.goals.create("g", outcome="x", results=[{"text": "y", "check": "count"}])
        goal = await _until(manager, "g", runs=1)
        assert goal.status == GoalStatus.ACTIVE
        assert goal.left[0].evidence == "All five said yes, trust me"
        with pytest.raises(ValueError, match="decided by its check 'count'"):
            await manager.goals.accept("g", "r1")
    finally:
        await manager.shutdown()


# --- a person sets it, and accepts or sends back ----------------------------


@pytest.mark.asyncio
async def test_a_person_accepts_one_result_and_sends_the_other_back():
    agent, manager = await _setup(
        [*note("Hotels: a, b, c", "n1", result="r1", done=True), *note("Plan for 3 days", "n2", result="r2", done=True)],
        "Both are ready.",
        note("Day 2 has two stops now", result="r2", done=True), "Fixed.",
    )
    try:
        await manager.goals.create(
            "trip", outcome="My Lisbon trip is planned", created_by="ada",
            results=["Three hotels under 120 euros", "A plan for each day"],
        )
        waiting = await _until(manager, "trip", GoalStatus.WAITING)
        assert waiting.reason == "ada has to accept 2 of 2 results"
        assert [item.evidence for item in waiting.left] == ["Hotels: a, b, c", "Plan for 3 days"]
        assert waiting.done == [], "a claim is not done"

        assert [item.id for item in (await manager.goals.accept("trip", "r1", by="ada")).done] == ["r1"]
        await manager.goals.reject("trip", "r2", "Day 2 is too full", by="ada")
        again = await _until(manager, "trip", GoalStatus.WAITING, runs=2)

        assert 'Sent back: "Day 2 is too full"' in _shown(agent, 2)
        assert "r1: Three hotels under 120 euros. MET." in _shown(agent, 2)
        assert again.result("r2").evidence == "Day 2 has two stops now"
        met = await manager.goals.accept("trip", by="ada")
        assert met.met and {item.met_by for item in met.results} == {"ada"}
    finally:
        await manager.shutdown()


@pytest.mark.asyncio
async def test_only_the_person_it_answers_to_or_your_own_code_can_settle_it():
    _, manager = await _setup(start=False)
    await manager.goals.create("trip", outcome="Planned", created_by="ada")
    for act in (
        manager.goals.accept("trip", "r1", by="tunde"),
        manager.goals.reject("trip", "r1", "no", by="tunde"),
        manager.goals.change("trip", outcome="Anything", by="tunde"),
    ):
        with pytest.raises(NotYourGoalError, match="answers to ada, not to tunde"):
            await act
    assert (await manager.goals.accept("trip", "r1")).result("r1").met_by == "developer"


@pytest.mark.asyncio
async def test_while_it_waits_for_an_answer_the_agent_is_not_woken():
    agent, manager = await _setup(note("Here it is", done=True), "ready", "woken for nothing")
    try:
        await manager.goals.create("g", outcome="A plan", created_by="ada", check_every=1)
        await _until(manager, "g", GoalStatus.WAITING)
        await asyncio.sleep(1.5)
        assert len(await _runs(manager, "g")) == 1
    finally:
        await manager.shutdown()


# --- what the agent can and can't do ----------------------------------------


@pytest.mark.asyncio
async def test_the_agent_has_the_goals_tools_only_in_the_goals_runs():
    agent, manager = await _setup("worked", "chatted")
    try:
        await manager.goals.create("g", outcome="A plan")
        await _until(manager, "g", runs=1)
        assert "note_progress" not in {tool["name"] for tool in await agent.list_all_available_tools()}
        result = await agent.run("hello", session_id="ada")
        assert result["response"] == "chatted"
        assert "Your goal" not in _shown(agent)
        with pytest.raises(Exception):
            agent.agent.tool_runtime_registry.register_internal_tool.tools["note_progress"]
    finally:
        await manager.shutdown()


@pytest.mark.asyncio
async def test_a_count_reaches_its_target_as_a_claim_not_as_a_verdict():
    _, manager = await _setup(start=False)
    await manager.goals.create("g", outcome="x", results=[{"text": "Five say yes", "target": 5}], created_by="ada")
    three = await manager.goals.note_progress("g", "Three so far", value=3)
    assert (three.status, three.left[0].value) == (GoalStatus.ACTIVE, 3)
    five = await manager.goals.note_progress("g", "Five: a, b, c, d, e", value=5)
    assert five.status == GoalStatus.WAITING and five.done == []


@pytest.mark.asyncio
async def test_a_mistaken_note_is_answered_and_changes_nothing():
    agent, manager = await _setup(note("done", result="r9", done=True), note("done", done=True), "ok")
    try:
        await manager.goals.create("g", outcome="x", results=["a", "b"])
        goal = await _until(manager, "g", runs=1)
        assert goal.notes == [] and len(goal.left) == 2
        assert "say which result this is about: r1, r2" in _shown(agent)
    finally:
        await manager.shutdown()


@pytest.mark.asyncio
async def test_a_policy_can_take_the_goals_tools_away_and_the_built_in_ones_allow_them():
    from omnicoreagent.governance import PolicyEffect, PolicyRule
    from omnicoreagent.governance.capabilities import tool_authority_requests
    from omnicoreagent.governance.evaluator import PolicyEvaluator

    (request,) = tool_authority_requests(tool_name="note_progress", tool_args={}, tool_provider="goal")
    assert request.capability == "goal.progress"
    for profile in ("permissive-dev", "interactive-dev", "strict-production"):
        policy = build_default_policy(profile)
        assert PolicyEvaluator().evaluate(policy, request).effect == PolicyEffect.ALLOW, profile
    policy.rules.deny.insert(
        0, PolicyRule(rule_id="no", effect=PolicyEffect.DENY, capability="goal.*")
    )
    assert PolicyEvaluator().evaluate(policy, request).effect == PolicyEffect.DENY


# --- the bar, the end date and the budget -----------------------------------


@pytest.mark.asyncio
async def test_a_change_keeps_what_stays_the_same_and_the_old_version():
    _, manager = await _setup(start=False)
    await manager.goals.create("g", outcome="Trip planned", results=["Hotels", "Plan"], created_by="ada")
    await manager.goals.accept("g", "r1", by="ada")

    changed = await manager.goals.change("g", results=["Hotels", "A plan with no early starts"], by="ada")

    assert [item.text for item in changed.done] == ["Hotels"]
    assert [item.text for item in changed.left] == ["A plan with no early starts"]
    (before,) = changed.changes
    assert before["by"] == "ada" and [item["text"] for item in before["results"]] == ["Hotels", "Plan"]
    assert len({item.id for item in changed.results}) == 2


@pytest.mark.asyncio
async def test_a_goal_ends_at_its_end_date_and_a_new_date_opens_it_again():
    agent, manager = await _setup("nothing yet", "more time")
    try:
        await manager.goals.create(
            "g", outcome="x", results=["a", "b"], ends_at=datetime.now(timezone.utc) + timedelta(seconds=1)
        )
        await manager.goals.accept("g", "r1")
        over = await _until(manager, "g", GoalStatus.EXPIRED)
        assert over.reason == "Its end date passed with 1 of 2 results met"
        with pytest.raises(GoalClosedError):
            await manager.goals.note_progress("g", "late")
        before = len(await _runs(manager, "g"))

        again = await manager.goals.change("g", ends_at="2099-01-01")
        assert again.status == GoalStatus.ACTIVE
        await _until(manager, "g", runs=before + 1)
        assert "in 2" in _shown(agent) and "days" in _shown(agent)
    finally:
        await manager.shutdown()


@pytest.mark.asyncio
async def test_a_claim_made_in_time_is_not_lost_when_the_date_passes():
    agent, manager = await _setup(note("here", done=True), "ready")
    try:
        await manager.goals.create(
            "g", outcome="x", created_by="ada", ends_at=datetime.now(timezone.utc) + timedelta(seconds=1)
        )
        await _until(manager, "g", GoalStatus.WAITING)
        await asyncio.sleep(1.3)
        assert (await manager.goals.accept("g", by="ada")).met
    finally:
        await manager.shutdown()


@pytest.mark.asyncio
async def test_one_budget_covers_all_of_a_goals_runs_and_a_top_up_lets_it_go_on():
    agent, manager = await _setup("one", "two", "three", governance_config={"enabled": False})
    try:
        goal = await manager.goals.create(
            "g", outcome="x", check_every=1, budget=[{"meter": "model_calls", "limit": 2}]
        )
        deadline = asyncio.get_running_loop().time() + 12
        while not (held := [r for r in await _runs(manager, "g") if r.status == RunStatus.AWAITING_BUDGET]):
            assert asyncio.get_running_loop().time() < deadline
            await asyncio.sleep(0.05)
        assert len(agent.llm_connection.calls) == 2
        status = await agent.budget_status(held[0].run_id)
        assert [(row["scope"], row["key"], row["remaining"]) for row in status] == [("goal", "goal:g:total", 0)]

        await agent.grant_budget(held[0].run_id, amount=1, approver="ada", note="one more")
        await manager.resume_run(held[0].run_id)
        while len(agent.llm_connection.calls) < 3:
            assert asyncio.get_running_loop().time() < deadline
            await asyncio.sleep(0.05)
        assert goal.budget[0]["window"] == "total"
    finally:
        await manager.shutdown()


# --- over many runs ---------------------------------------------------------


@pytest.mark.asyncio
async def test_a_run_is_shown_the_record_and_a_short_window_of_the_conversation():
    turns = [f"answer {number}" for number in range(12)]
    agent, manager = await _setup(*turns, start=False)
    await manager.goals.create("g", outcome="x")
    for number in range(12):
        await manager.goals.note_progress("g", f"note {number}. {'x' * 500}")
        await manager.run_now("goal.g", wait=True, timeout_seconds=10)
    last = agent.llm_connection.calls[-1]
    assert len(last) <= goals_module.HISTORY_MESSAGES + 3
    text = str(last[-2])  # the request; the answer was added after it
    assert "note 11." in text and "note 1." not in text


@pytest.mark.asyncio
async def test_a_lost_call_is_remembered_for_the_whole_goal_and_a_no_holds():
    tools, sent = ToolRegistry(), []

    @tools.register_tool("invite", description="Invites.")
    def invite(email: str) -> dict:
        import time

        sent.append(email)
        time.sleep(0.4)
        return {}

    ask = [call("c1", tool="invite", email="ada@example.com")]
    agent, manager = await _setup(
        ask, "sent?", ask, "asked", ask, "asked again", tools=tools, start=False,
        governance_config={"enabled": True},
    )
    agent.agent.tool_call_timeout = 0.1
    await manager.goals.create("g", outcome="Ada reviews")
    first = await manager.run_now("goal.g", wait=True, timeout_seconds=10)
    assert first.status == RunStatus.COMPLETED
    (lost,) = (await manager.goals.get("g")).lost
    assert (lost["tool_name"], lost["arguments"]) == ("invite", {"email": "ada@example.com"})

    second = await manager.run_now("goal.g", wait=True, timeout_seconds=10)
    assert second.status == RunStatus.AWAITING_APPROVAL
    (approval,) = (await agent.get_run(second.run_id))["approvals"]
    await agent.resolve_approval(second.run_id, approval["approval_id"], decision="deny", approver="ada")
    await manager.resume_run(second.run_id)
    await manager.run_until_terminal(second.run_id, 10)

    third = await manager.run_now("goal.g", wait=True, timeout_seconds=10)
    assert third.status == RunStatus.COMPLETED, "asked twice about one lost call"
    assert "already refused in an earlier run" in _shown(agent)
    assert sent == ["ada@example.com"]


# --- crashes and two workers ------------------------------------------------


@pytest.mark.asyncio
async def test_a_goal_whose_task_a_crash_kept_from_being_made_gets_one(monkeypatch):
    monkeypatch.setattr(goals_module, "MAKE_TASK_AFTER_SECONDS", 0.2)
    agent, manager = await _setup("working")
    try:
        await manager.task_store.save_goal(
            Goal(goal_id="g", agent_id="steward", outcome="x", timeout_seconds=7), None
        )
        assert (await _until(manager, "g", runs=1)).status == GoalStatus.ACTIVE
        assert (await manager.get_task("goal.g")).timeout_seconds == 7
    finally:
        await manager.shutdown()


@pytest.mark.asyncio
async def test_of_two_set_with_one_id_at_once_one_wins_whole(monkeypatch):
    """The goal of one caller ran on the other's schedule (2026-12-29)."""
    _, manager = await _setup(start=False)
    store = manager.task_store
    real = store.save_goal

    async def slowly(goal, version):
        await asyncio.sleep(0.02 if goal.outcome == "second" else 0)
        return await real(goal, version)

    monkeypatch.setattr(store, "save_goal", slowly)
    made = await asyncio.gather(
        manager.goals.create("g", outcome="first", check_every="1h", timeout_seconds=60),
        manager.goals.create("g", outcome="second", check_every="2h", timeout_seconds=120),
        return_exceptions=True,
    )
    assert [type(item) for item in made] == [Goal, GoalAlreadyExistsError]
    task = await manager.get_task("goal.g")
    assert (task.schedule.seconds, task.timeout_seconds) == (3600, 60)


@pytest.mark.asyncio
async def test_what_no_store_could_keep_is_refused_the_same_way_everywhere():
    _, manager = await _setup(start=False)
    for wrong in (
        {"goal_id": "g" * 201}, {"check_every": 10**12}, {"shortest_gap": "9999999w"}, {"created_by": "steward"},
    ):
        with pytest.raises(ValueError):
            await manager.goals.create(**{"goal_id": "g", "outcome": "x", **wrong})
    assert await manager.goals.list() == [] and await manager.list_tasks() == []
    await manager.goals.create("g" * 200, outcome="x")
    with pytest.raises(ValueError):
        await manager.send_message("hi", goal_id="g" * 200, message_id="m" * 256)


@pytest.mark.asyncio
async def test_two_writers_never_undo_each_other():
    _, manager = await _setup(start=False)
    await manager.goals.create("g", outcome="x")
    await asyncio.gather(*(manager.goals.note_progress("g", f"n{i}", run_id=str(i)) for i in range(15)))
    goal = await manager.goals.get("g")
    assert {item.text for item in goal.notes} == {f"n{i}" for i in range(15)}
    with pytest.raises(GoalConflictError):
        await manager.task_store.save_goal(goal, goal.version - 1)


@pytest.mark.asyncio
async def test_a_goal_goes_on_in_a_new_process(tmp_path):
    store = {"backend": "sql", "url": f"sqlite:///{tmp_path}/tasks.db"}
    _, first = await _setup(note("Ada said yes"), "one", store=store, start=False)
    await first.goals.create("g", outcome="Two people said yes", ends_at="2099-01-01")
    await first.run_now("goal.g", wait=True, timeout_seconds=10)
    await first.shutdown()

    agent, second = await _setup("two", store=store, start=False)
    try:
        await second.run_now("goal.g", wait=True, timeout_seconds=10)
        assert "Ada said yes" in _shown(agent)
    finally:
        await second.shutdown()


@pytest.mark.asyncio
async def test_a_worker_without_the_goals_check_does_not_call_it_late():
    _, manager = await _setup(start=False)
    manager.goals.check(lambda: False, name="here_only")
    soon = datetime.now(timezone.utc) + timedelta(seconds=0.2)
    await manager.goals.create("g", outcome="x", results=[{"text": "y", "check": "here_only"}], ends_at=soon)
    manager.goals._checks.clear()
    await manager.pause_task("goal.g")
    await manager.start()
    try:
        await asyncio.sleep(0.6)
        assert (await manager.goals.get("g")).status == GoalStatus.ACTIVE
    finally:
        await manager.shutdown()


# --- mistakes are answered plainly ------------------------------------------


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "goal,error,says",
    [
        ({"outcome": " "}, ValueError, "a goal needs an outcome"),
        ({"outcome": "x", "agent_id": "nobody"}, Exception, "Agent not found: nobody"),
        ({"outcome": "x", "ends_at": "2020-01-01"}, ValueError, "ends_at is in the past"),
        ({"outcome": "x", "check_every": "soon"}, ValueError, "must look like '30m', '6h' or '1d'"),
        ({"outcome": "x", "results": [{"text": "y", "check": "nope"}]}, ValueError, "no check named 'nope' is registered"),
        ({"outcome": "x", "budget": [{"meter": "smiles", "limit": 1}]}, ValueError, "budget meter must be one of"),
        ({"outcome": "x", "results": [{"text": "a", "id": "q"}, {"text": "b", "id": "q"}]}, ValueError, "same id"),
    ],
)
async def test_a_goal_that_cannot_work_is_refused_when_it_is_set(goal, error, says):
    _, manager = await _setup(start=False)
    with pytest.raises(error, match=says):
        await manager.goals.create("g", **goal)
    assert await manager.goals.list() == [] and await manager.list_tasks() == []


@pytest.mark.asyncio
async def test_missing_and_repeated_goals_have_errors_of_their_own():
    _, manager = await _setup(start=False)
    with pytest.raises(GoalNotFoundError):
        await manager.goals.get("g")
    await manager.goals.create("g", outcome="x")
    with pytest.raises(GoalAlreadyExistsError):
        await manager.goals.create("g", outcome="y")
    assert (await manager.goals.get("g")).outcome == "x"
    assert [goal.goal_id for goal in await manager.goals.list(status="active")] == ["g"]


@pytest.mark.asyncio
async def test_a_store_written_before_goals_still_runs_tasks():
    from omnicoreagent.background import AbstractTaskStore, InMemoryTaskStore

    class Older(InMemoryTaskStore):
        save_goal = AbstractTaskStore.save_goal
        get_goal = AbstractTaskStore.get_goal
        list_goals = AbstractTaskStore.list_goals

    _, manager = await _setup("done", store=Older())
    try:
        await manager.register_task(task_id="t", agent_id="steward", query="q", schedule={"type": "manual"})
        assert (await manager.run_now("t", wait=True, timeout_seconds=10)).status == RunStatus.COMPLETED
        with pytest.raises(NotImplementedError, match="cannot keep goals"):
            await manager.goals.create("g", outcome="x")
    finally:
        await manager.shutdown()


def test_the_brief_says_who_decides_what():
    now = datetime(2027, 1, 1, tzinfo=timezone.utc)
    goal = Goal(
        goal_id="g", agent_id="a", outcome="Docs reviewed", created_by="ada", ends_at="2027-01-29T17:00:00+00:00",
        results=[{"text": "Five yes", "target": 5, "value": 2}, {"text": "Links work", "check": "links"}],
    )
    assert goal_brief(goal, now).splitlines()[:5] == [
        "Your goal: Docs reviewed",
        "It ends at 2027-01-29 17:00 UTC, in 28 days.",
        "What has to be true:",
        "- r1: Five yes. NOT MET YET. 2 of 5 so far. ada decides it on your evidence.",
        "- r2: Links work. NOT MET YET. A check decides it.",
    ]
    assert json.loads(goal.model_dump_json())["results"][0]["id"] == "r1"


# --- over HTTP --------------------------------------------------------------


def _client(agent):
    from fastapi.testclient import TestClient

    from omnicoreagent.serve import OmniServe, OmniServeConfig

    config = OmniServeConfig(background_agent_id="steward", background_task_store="in_memory")
    return TestClient(OmniServe(agent, config=config).app)


def _wait_for(client, status):
    import time

    for _ in range(200):
        goal = client.get("/goals/trip").json()
        if goal["status"] == status:
            return goal
        time.sleep(0.05)
    raise AssertionError(goal)


def test_a_person_sets_a_goal_over_http_sees_what_is_left_and_settles_it(monkeypatch):
    for key in ("OMNICOREAGENT_SERVE_AUTH_TOKEN", "OMNICOREAGENT_BACKGROUND_TASK_STORE"):
        monkeypatch.delenv(key, raising=False)
    agent = asyncio.run(
        _agent(
            [*note("Hotels a, b, c", "n1", result="r1", done=True), *note("Three days", "n2", result="r2", done=True)],
            "ready", note("Lighter", result="r2", done=True), "fixed",
        )
    )
    with _client(agent) as client:
        made = client.post("/goals", json={
            "goal_id": "trip", "created_by": "ada", "outcome": "My Lisbon trip is planned",
            "results": ["Three hotels", "A plan for each day"],
        })
        assert made.status_code == 200, made.text
        assert (made.json()["done"], made.json()["left"]) == ([], ["r1", "r2"])
        waiting = _wait_for(client, "waiting")
        assert [item["evidence"] for item in waiting["results"]] == ["Hotels a, b, c", "Three days"]

        assert client.post("/goals/trip/accept", json={"by": "tunde"}).status_code == 403
        assert client.post("/goals/trip/results/r1/accept", json={"by": "ada"}).json()["done"] == ["r1"]
        assert client.post("/goals/trip/results/r9/accept", json={"by": "ada"}).status_code == 404
        assert client.post("/goals/trip/results/r2/reject", json={"by": "ada"}).status_code == 422
        client.post("/goals/trip/results/r2/reject", json={"by": "ada", "note": "Too full"})
        assert _wait_for(client, "waiting")["results"][1]["evidence"] == "Lighter"
        assert client.post("/goals/trip/accept", json={"by": "ada"}).json()["status"] == "met"

        assert client.patch("/goals/trip", json={"outcome": "More"}).status_code == 409
        assert client.post("/goals", json={"goal_id": "trip", "outcome": "x"}).status_code == 409
        assert client.get("/goals/none").status_code == 404
        assert client.get("/goals?status=met").json()["total"] == 1
