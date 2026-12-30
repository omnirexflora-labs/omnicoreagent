"""A goal can be deleted, and somebody who asks to be forgotten is.

`agent.delete_sessions` deleted a person's conversations, and the goal set for
them went on, with its notes about them and a conversation of its own. Nothing
could delete a goal at all (the 2026-12-29 review).
"""

from __future__ import annotations

import pytest

from omnicoreagent.background import (
    AgentNotFoundError,
    BackgroundAgentManager,
    GoalNotFoundError,
    NotYourGoalError,
)
from test_agent_wakeups import _creator, sets
from test_goals import _agent, _look_often, _setup, note  # noqa: F401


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
    with pytest.raises(AgentNotFoundError, match="steward is not registered in this process"):
        await elsewhere.goals.delete("g")
    assert (await manager.goals.get("g")).goal_id == "g"
