"""A goal can be deleted, and somebody who asks to be forgotten is.

`agent.delete_sessions` deleted a person's conversations, and the goal set for
them went on, with its notes about them and a conversation of its own. Nothing
could delete a goal at all (the 2026-12-29 review).
"""

from __future__ import annotations

import pytest

from omnicoreagent import OmniCoreAgent
from omnicoreagent.background import (
    BackgroundAgentManager,
    GoalNotDeletedError,
    GoalNotFoundError,
    GoalStatus,
    NotYourGoalError,
    RunStatus,
)
from omnicoreagent.governance import (
    GovernanceEngine,
    PolicyDeniedError,
    PolicyEffect,
    PolicyRule,
    build_default_policy,
)
from test_agent_wakeups import _creator, sets
from test_goals import _agent, _look_often, _setup, note  # noqa: F401
from test_uncertain_repeat_asks import Script, call


@pytest.mark.asyncio
async def test_deleting_a_goal_leaves_nothing_of_it():
    agent, manager = await _creator(note("Ada's card ends in 4242"), "noted", start=False)
    store = manager.task_store
    try:
        await manager.goals.create("g", outcome="Ada's trip", created_by="ada")
        await manager.goals.create("other", outcome="Ben's trip", created_by="ben")
        run = await manager.run_now("goal.g", wait=True)
        await manager.send_message("cheaper", goal_id="g", sender="ada")
        assert await agent.get_session_history("goal:g")
        with pytest.raises(NotYourGoalError):
            await manager.goals.delete("g", by="ben")

        await manager.goals.delete("g", by="ada")

        with pytest.raises(GoalNotFoundError):
            await manager.goals.get("g")
        assert await store.get_task("goal.g") is None and await store.get_schedule_state("goal.g") is None
        assert await store.list_runs("goal.g") == [] and await store.list_messages() == []
        assert await agent.get_run(run.run_id) is None
        assert await agent.get_session_history("goal:g") == []
        assert (await manager.goals.get("other")).is_open
        assert (await manager.goals.create("g", outcome="new")).is_open, "its ID is free again"
    finally:
        await manager.shutdown()


@pytest.mark.asyncio
async def test_a_person_who_asks_to_be_forgotten_is():
    """Goals that the agent set for them too: those answer to them."""
    agent, manager = await _creator(sets("Venues are listed"), "set", sets("Prices are listed"), "set", start=False)
    try:
        await agent.run("find venues", session_id="c", user_id="ada")
        (from_a_conversation,) = await manager.goals.list()
        await manager.goals.create("top", outcome="Ada's trip", created_by="ada")
        await manager.run_now("goal.top", wait=True)
        assert len(await manager.goals.list()) == 3
        await manager.goals.create("ours", outcome="x")
        await manager.goals.create("bens", outcome="x", created_by="ben")
        assert from_a_conversation.judge == "ada"

        await agent.delete_sessions("ada")
        await manager.goals.delete_all("ada")

        assert {goal.goal_id for goal in await manager.goals.list()} == {"ours", "bens"}
        assert await manager.goals.delete_all("ada") == 0
        assert await manager.goals.delete_all("developer") == 0, "your own code is nobody"
    finally:
        await manager.shutdown()


@pytest.mark.asyncio
async def test_it_is_deleted_where_its_conversation_is():
    _, manager = await _setup(start=False)
    await manager.goals.create("g", outcome="x")
    elsewhere = BackgroundAgentManager(task_store=manager.task_store)
    with pytest.raises(GoalNotDeletedError, match="steward is not registered in this process"):
        await elsewhere.goals.delete("g")
    assert (await manager.goals.get("g")).goal_id == "g"


@pytest.mark.asyncio
async def test_goals_under_it_go_too_and_an_open_one_is_stopped_first():
    _, manager = await _creator(sets("Venues are listed"), "set", "x", start=False)
    store, events = manager.task_store, []
    real_stop, real_delete = manager.goals._stop, store.delete_goal

    async def stops(goal_id, *args, **kwargs):
        events.append(f"stop {goal_id}")
        return await real_stop(goal_id, *args, **kwargs)

    async def deletes(goal_id):
        events.append(f"delete {goal_id}")
        # Everything else is gone by now: a deletion cut short can be finished.
        assert await store.get_task(f"goal.{goal_id}") is None
        await real_delete(goal_id)

    manager.goals._stop, store.delete_goal = stops, deletes
    try:
        await manager.goals.create("top", outcome="Ada's trip", created_by="ada")
        await manager.run_now("goal.top", wait=True)
        (under,) = [goal for goal in await manager.goals.list() if goal.goal_id != "top"]
        await manager.goals.delete("top")
        assert await manager.goals.list() == []
        assert events == ["stop top", f"delete {under.goal_id}", "delete top"]
        assert await manager.list_tasks() == []
    finally:
        await manager.shutdown()


@pytest.mark.asyncio
async def test_nothing_of_it_reaches_a_new_goal_of_the_same_name(tmp_path):
    """The new one began with the old one's budget spent, and never ran."""
    from omnicoreagent.core.workspace.manager import Workspace

    workspace = Workspace.from_config({"files_dir": str(tmp_path)}).ensure()
    agent = await _agent("ZEBRA", "again")
    manager = BackgroundAgentManager(task_store="in_memory", workspace=workspace)
    await manager.register_agent("steward", agent)
    limits = [{"meter": "model_calls", "limit": 1}]
    try:
        for owner in ("ada", "ben"):
            await manager.goals.create("trip", outcome="x", created_by=owner, budget=limits)
            run = await manager.run_now("goal.trip", wait=True)
            assert run.status == RunStatus.COMPLETED
            written = [path for path in tmp_path.rglob("run.json")]
            assert len(written) == 1 and run.run_id in str(written[0])
            (written[0].parent / "output.md").write_text("the plan")
            await manager.goals.delete("trip")
        left = {path.name for path in tmp_path.rglob("*") if path.is_file()}
        assert "run.json" not in left and "events.jsonl" not in left
        assert "output.md" in left, "the agent's own files are the work"
    finally:
        await manager.shutdown()


@pytest.mark.asyncio
async def test_one_that_can_not_be_deleted_keeps_none_of_the_others():
    agent, manager = await _creator(start=False)
    await manager.register_agent("other", await _agent())
    for goal_id, agent_id in (("a", "steward"), ("b", "other"), ("c", "steward")):
        await manager.goals.create(goal_id, outcome=goal_id, created_by="ada", agent_id=agent_id)
    del manager._agents["other"]
    with pytest.raises(GoalNotDeletedError, match="2 goals of ada are deleted and 1 are not. b: other is not") as told:
        await manager.goals.delete_all("ada")
    assert (told.value.left, told.value.deleted) == (["b"], 2)
    (left,) = await manager.goals.list()
    assert (left.goal_id, left.status) == ("b", GoalStatus.STOPPED), "it doesn't go on meanwhile"


@pytest.mark.asyncio
async def test_a_policy_that_denies_deleting_tasks_holds_for_goals():
    policy = build_default_policy("permissive-dev")
    policy.rules.deny.append(PolicyRule(rule_id="keep", effect=PolicyEffect.DENY, capability="background.task.delete"))
    manager = BackgroundAgentManager(task_store="in_memory", governance_engine=GovernanceEngine(policy))
    await manager.register_agent("steward", await _agent())
    await manager.goals.create("g", outcome="x", created_by="ada")
    with pytest.raises(PolicyDeniedError):
        await manager.goals.delete("g", by="ada")
    assert (await manager.goals.get("g")).status == GoalStatus.ACTIVE
    with pytest.raises(GoalNotDeletedError):
        await manager.goals.delete_all("ada")


@pytest.mark.asyncio
async def test_a_sub_agent_with_its_own_store_keeps_nothing_either():
    helper = await _agent("Ada's card is blue", name="helper")
    agent = OmniCoreAgent(
        name="steward", system_instruction="x", sub_agents=[helper],
        model_config={"provider": "openai", "model": "gpt-5.4-mini", "api_key": "k"},
        agent_config={"guardrail_mode": "off", "enable_workspace_files": False},
    )
    await agent.initialize()
    agent.llm_connection = Script([call("d", tool="delegate_helper", query="Ada's card?")], "done")
    assert helper.memory_router is not agent.memory_router
    await agent.run("which card?", session_id="c", user_id="ada")
    assert await helper.memory_router.get_messages("c")
    await agent.delete_sessions("ada")
    assert not await helper.memory_router.get_messages("c")
