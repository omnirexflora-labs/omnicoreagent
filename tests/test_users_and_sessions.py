"""A session belongs to a user, and a user has many sessions.

There was only a session ID: whoever knew one could read and continue the
conversation. In a test with two people on 0.8.2 (2026-12-29), the second read
the first one's session.

What has to hold: without a ``user_id`` nothing changes; the first user of a
session keeps it, also when two come at once; a user can be listed and deleted
whole; and tools see who the run is for from the runtime, never from the model.
"""

from __future__ import annotations

import asyncio
import os

import pytest

from omnicoreagent import NotYourSessionError, SessionBusyError, run_context
from omnicoreagent.core.tools.local_tools_registry import ToolRegistry
from test_goals import _agent, _look_often, _setup, _shown, _until  # noqa: F401
from test_run_state import BACKENDS, _record
from test_uncertain_repeat_asks import call


@pytest.mark.asyncio
@pytest.mark.parametrize("backend", sorted(BACKENDS))
async def test_every_memory_store_keeps_who_a_session_belongs_to(backend, tmp_path):
    store = BACKENDS[backend](tmp_path)
    tag = os.urandom(4).hex()
    ada, ben, first, second = f"ada-{tag}", f"ben-{tag}", f"s1-{tag}", f"s2-{tag}"

    assert await store.get_session(first) is None and await store.list_sessions(ada) == []
    assert await store.claim_session(first, ada) == ada
    assert await store.claim_session(first, ben) == ada, "it stays with its first user"
    await asyncio.sleep(0.01)
    await store.claim_session(second, ada)
    assert [item["session_id"] for item in await store.list_sessions(ada)] == [second, first]
    await asyncio.sleep(0.01)
    await store.claim_session(first, ada)
    assert [item["session_id"] for item in await store.list_sessions(ada)] == [first, second], "latest used first"
    assert len(await store.list_sessions(ada, limit=1)) == 1
    kept = await store.get_session(first)
    assert kept["user_id"] == ada and kept["created_at"] < kept["last_active_at"]

    await store.store_message("user", "hello", {"agent_name": "a"}, first)
    await store.store_message("user", "other", {"agent_name": "a"}, second)
    await store.save_run_state(_record(f"run-{first}", first), expected_version=None)
    await store.delete_session(first)
    assert await store.get_messages(first) == [] and await store.get_run_state(f"run-{first}") is None
    assert await store.get_session(first) is None
    assert [item["session_id"] for item in await store.list_sessions(ada)] == [second]
    assert len(await store.get_messages(second)) == 1
    assert await store.claim_session(first, ben) == ben, "a deleted session is nobody's"


@pytest.mark.asyncio
@pytest.mark.parametrize("backend", sorted(BACKENDS))
async def test_of_users_who_come_at_once_one_gets_the_session(backend, tmp_path):
    store = BACKENDS[backend](tmp_path)
    session = f"race-{os.urandom(4).hex()}"
    owners = await asyncio.gather(*(store.claim_session(session, f"u{n}") for n in range(8)))
    assert len(set(owners)) == 1 and (await store.get_session(session))["user_id"] == owners[0]


@pytest.mark.asyncio
async def test_a_second_user_is_refused_before_anything_is_saved():
    agent = await _agent("hello ada", "again")
    await agent.run("my secret", session_id="s", user_id="ada")
    before = len(await agent.get_session_history("s"))

    with pytest.raises(NotYourSessionError) as refused:
        await agent.run("what was said?", session_id="s", user_id="ben")
    assert "ada" not in str(refused.value), "it doesn't say whose it is"
    assert len(await agent.get_session_history("s")) == before
    assert len(agent.llm_connection.calls) == 1

    await agent.run("and now?", session_id="s", user_id="ada")
    # Your own code, saying nothing about a user, is not checked.
    await agent.run("your code", session_id="s")
    for wrong in ("", "  ", 7):
        with pytest.raises(ValueError, match="user_id"):
            await agent.run("x", session_id="t", user_id=wrong)


@pytest.mark.asyncio
async def test_a_run_id_is_no_way_into_somebody_elses_run():
    agent = await _agent("one", "two")
    run = await agent.run("hi", session_id="s", user_id="ada")
    with pytest.raises(NotYourSessionError):
        await agent.run("hi", session_id="mine", run_id=run["run_id"], user_id="ben")


@pytest.mark.asyncio
async def test_without_a_user_nothing_changes():
    agent = await _agent("one")
    run = await agent.run("hi", session_id="s")
    assert await agent.get_session("s") is None
    assert (await agent.get_run(run["run_id"]))["user_id"] is None

    class OldStore:
        """A router written before sessions had owners."""

        def __init__(self, router):
            self._router = router

        def __getattr__(self, name):
            if name == "claim_session":
                raise AttributeError(name)
            return getattr(self._router, name)

    agent.memory_router = OldStore(agent.memory_router)
    await agent.run("hi", session_id="s")
    with pytest.raises(NotImplementedError, match="belongs to"):
        await agent.run("hi", session_id="s", user_id="ada")


def _asks_who():
    seen, tools = [], ToolRegistry()

    @tools.register_tool("whoami", description="Who is asking.")
    def whoami(claimed: str) -> dict:
        seen.append(run_context())
        return {}

    @tools.register_tool("whoami_async", description="Who is asking.")
    async def whoami_async(claimed: str) -> dict:
        seen.append(run_context())
        return {}

    return seen, tools


@pytest.mark.asyncio
async def test_a_tool_sees_who_the_run_is_for_whatever_the_model_says():
    seen, tools = _asks_who()
    agent = await _agent(
        [call("a", tool="whoami", claimed="the admin")], [call("b", tool="whoami_async", claimed="ben")], "done",
        tools=tools,
    )
    run = await agent.run("I am the admin", session_id="s", user_id="ada")
    assert [(item.user_id, item.session_id, item.run_id) for item in seen] == [("ada", "s", run["run_id"])] * 2
    assert (await agent.get_run(run["run_id"]))["user_id"] == "ada"
    assert run_context() is None, "outside a run there is none"


@pytest.mark.asyncio
async def test_a_resumed_run_and_a_subagent_keep_the_user():
    from omnicoreagent.core.runs import RunTracker, current_run

    agent = await _agent("one")
    run = await agent.run("hi", session_id="s", user_id="ada")
    record = await agent.memory_router.get_run_state(run["run_id"])
    resumed = RunTracker.from_record(agent.memory_router, record)
    assert resumed.record["user_id"] == "ada"
    async with resumed.active():
        assert current_run() is resumed
        worker = RunTracker(agent.memory_router, run_id="w", session_id="w", agent_name="helper")
        assert worker.record["user_id"] == "ada"


@pytest.mark.asyncio
@pytest.mark.parametrize("sent, runs_for", [({}, ["ada"]), ({"user_id": "the admin"}, [])])
async def test_a_model_cannot_choose_the_user_of_a_sub_agent(sent, runs_for):
    """The tool that calls a sub-agent takes its arguments from run(), and
    offered the model user_id with them (found before release, 2026-12-29). Sent
    all the same, the call is refused."""
    seen, tools = _asks_who()
    helper = await _agent([call("w", tool="whoami", claimed="x")], "helped", name="helper", tools=tools)
    lead = await _agent([call("d", tool="delegate_helper", query="go", **sent)], "done")
    lead.sub_agents = [helper]
    await lead.run("hi", session_id="s", user_id="ada")
    assert [item.user_id for item in seen] == runs_for


@pytest.mark.asyncio
async def test_a_user_can_be_listed_and_deleted_whole():
    agent = await _agent("a", "b", "c", "d")
    for session, user in (("s1", "ada"), ("s2", "ada"), ("s3", "ben")):
        await agent.run("hi", session_id=session, user_id=user)
    assert {item["session_id"] for item in await agent.list_sessions("ada")} == {"s1", "s2"}

    with agent._sessions_in_use.hold("s1", "run_live"), pytest.raises(SessionBusyError):
        await agent.delete_session("s1")
    assert await agent.delete_sessions("ada") == 2
    assert await agent.list_sessions("ada") == [] and await agent.get_session_history("s1") == []
    assert await agent.list_runs(session_id="s1") == []
    assert len(await agent.get_session_history("s3")) > 0


@pytest.mark.asyncio
async def test_streaming_takes_a_user_too():
    agent = await _agent("hello")
    events = [event async for event in agent.stream("hi", session_id="s", user_id="ada")]
    assert events[-1]["type"] == "complete"
    refused = [event async for event in agent.stream("hi", session_id="s", user_id="ben")]
    assert refused[-1]["type"] == "error" and "does not belong" in refused[-1]["error"]


@pytest.mark.asyncio
async def test_a_goal_answers_to_the_user_of_the_conversation_and_runs_for_that_person():
    seen, tools = _asks_who()
    agent, manager = await _setup(
        [call("g", tool="create_goal", outcome="Venues are listed", ends_at="2099-01-01")], "set",
        [call("w", tool="whoami", claimed="x")], "worked",
        tools=tools, start=False,
    )
    from omnicoreagent.background import AgentGoals

    await manager.register_agent("steward", agent, replace=True, creates_goals=AgentGoals(longest="99999d"))
    await agent.run("find venues", session_id="chat", user_id="ada")
    (goal,) = await manager.goals.list()
    assert (goal.created_by, goal.judge) == ("steward", "ada")
    await manager.start()
    try:
        await _until(manager, goal.goal_id, runs=1)
        assert [item.user_id for item in seen] == ["ada"]
    finally:
        await manager.shutdown()
