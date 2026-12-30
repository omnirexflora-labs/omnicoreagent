"""A session's message history that can't be read is not a new session. The SQL,
Redis and MongoDB stores logged the error and gave an empty list, so the agent
answered with nothing of the conversation, and only the log said why. The read
raises now, and the run fails and says so (the user's choice, 2026-12-30)."""

from __future__ import annotations

import os

import pytest

from omnicoreagent.background import RunStatus
from omnicoreagent.core.memory_store import HistoryUnreadableError
from omnicoreagent.core.runtime import omnicore_agent as agent_module
from test_a_run_ends_as_its_record_says import _manager, _task
from test_request_never_lost import _tools
from test_run_recovery import _agent
from test_run_state import BACKENDS
from test_run_suspend import RecordingModel

STORES = ["sql", "redis", "mongodb"]


@pytest.fixture(autouse=True)
def _no_waiting(monkeypatch):
    monkeypatch.setattr(agent_module, "STORE_READ_RETRY_DELAYS", (0, 0))


async def _break(kind, store, session):
    """Something real goes wrong with this session's messages; the runs' records
    in the same store can still be read. Returns what puts it right."""
    if kind == "sql":
        from sqlalchemy import text

        engine = store._sql_manager.get_engine()

        def rename(old, new):
            with engine.begin() as connection:
                connection.execute(text(f"ALTER TABLE {old} RENAME TO {new}"))

        rename("messages", "messages_away")

        async def mend():
            rename("messages_away", "messages")

    elif kind == "redis":
        client, key = await store._get_client(), f"omnicoreagent_memory:{session}"
        await client.rename(key, f"{key}:away")
        await client.set(key, "not a list of messages")

        async def mend():
            await client.delete(key)
            await client.rename(f"{key}:away", key)

    else:
        # One of this agent's own: a read asks for those alone.
        said = await store.collection.find_one({"session_id": session})
        await store.collection.insert_one(
            {"session_id": session, "id": "broken", "timestamp": "0", "msg_metadata": said["msg_metadata"]}
        )

        async def mend():
            await store.collection.delete_one({"session_id": session, "id": "broken"})

    return mend


@pytest.mark.asyncio
@pytest.mark.parametrize("kind", STORES)
async def test_the_run_fails_and_says_why_and_the_next_one_knows_all(kind, tmp_path):
    session, store = f"s_{os.urandom(4).hex()}", BACKENDS[kind](tmp_path)
    model = RecordingModel("noted", "never asked", "your order is 77")
    agent = await _agent(model, _tools())
    agent.memory_router.memory_store = store
    await agent.run("my order is 77", session_id=session)
    mend = await _break(kind, store, session)
    try:
        with pytest.raises(HistoryUnreadableError, match=f"history of session '{session}' could not be read"):
            await agent.run("which order?", session_id=session, run_id=f"{session}_r")
        with pytest.raises(HistoryUnreadableError):
            await agent.get_session_history(session)
    finally:
        await mend()
    assert len(model.calls) == 1, "it answered without the conversation"
    record = await agent.get_run(f"{session}_r")
    assert record["status"] == "failed" and record["error"]["type"] == "HistoryUnreadableError"
    await agent.run("which order?", session_id=session)
    assert any("my order is 77" in str(m.get("content")) for m in model.calls[-1])


@pytest.mark.asyncio
@pytest.mark.parametrize("kind", ["in_memory", *STORES])
async def test_a_session_without_messages_is_still_an_empty_one(kind, tmp_path):
    session, store = f"s_{os.urandom(4).hex()}", BACKENDS[kind](tmp_path)
    assert await store.get_messages(session, "a") == []
    agent = await _agent(RecordingModel("hello"), _tools())
    agent.memory_router.memory_store = store
    assert (await agent.run("hi", session_id=session))["response"] == "hello"
    # And one that was cleared is empty again.
    await store.clear_memory(session)
    assert await agent.get_session_history(session) == []


@pytest.mark.asyncio
@pytest.mark.parametrize("comes_back", [True, False])
async def test_a_background_run_says_why_and_a_retry_answers_once_it_is_back(comes_back, tmp_path):
    from omnicoreagent.core.memory_store.redis_memory import RedisMemoryStore

    class Client:
        """Redis restarts: each read of the messages is refused, ``left`` times."""

        left = 4 if comes_back else 99

        async def zrange(self, *args):
            if self.left:
                self.left -= 1
                raise ConnectionError("Error 111 connecting to localhost:6379. Connection refused.")
            return []

    redis = RedisMemoryStore.__new__(RedisMemoryStore)
    redis._connection_manager, redis._redis_client = None, Client()
    redis.memory_config, redis.summary_config, redis.summarize_fn = {}, None, None
    model = RecordingModel("done")
    agent = await _agent(model, _tools())
    agent.memory_router.memory_store.get_messages = redis.get_messages
    manager = await _manager(agent)
    await _task(manager, retry_policy={"max_retries": 1, "retry_on": ["exception"], "initial_delay_seconds": 0})
    try:
        run = await manager.run_now("t", wait=True, timeout_seconds=10)
        if comes_back:
            assert run.status == RunStatus.COMPLETED and run.result_preview == "done", run.error
        else:
            assert run.status == RunStatus.FAILED and model.calls == []
            assert "could not be read from the memory store" in run.error and "Connection refused" in run.error
    finally:
        await manager.shutdown()


@pytest.mark.asyncio
@pytest.mark.parametrize("kind", ["sql", "mongodb"])
async def test_a_long_session_is_read_to_its_end(kind, tmp_path):
    """MongoDB gave the first thousand messages, the oldest: an agent whose session
    grew past that never saw what was said last."""
    session, store = f"s_{os.urandom(4).hex()}", BACKENDS[kind](tmp_path)
    await store.store_message("user", "the first", {"agent_name": "a"}, session)
    if kind == "mongodb":
        await store.collection.insert_many(
            {
                "id": f"{session}_{n}", "role": "user", "content": str(n), "msg_metadata": {"agent_name": "a"},
                "session_id": session, "timestamp": f"2026-12-30T00:00:{n:05d}", "status": "active",
            }
            for n in range(1100)
        )
    else:
        for n in range(20):
            await store.store_message("user", str(n), {"agent_name": "a"}, session)
    await store.store_message("user", "the last", {"agent_name": "a"}, session)
    messages = await store.get_messages(session, "a")
    assert len(messages) == (1102 if kind == "mongodb" else 22)
    assert "the last" in [m["content"] for m in messages]


@pytest.mark.asyncio
async def test_one_damaged_entry_does_not_cost_a_session_its_history(tmp_path):
    session, store = f"s_{os.urandom(4).hex()}", BACKENDS["redis"](tmp_path)
    await store.store_message("user", "my order is 77", {"agent_name": "desk"}, session)
    client = await store._get_client()
    await client.zadd(f"omnicoreagent_memory:{session}", {
        '"no message"': 1.0, '{"id": ["a", "list"], "role": "user", "content": "x"}': 2.0, "[" * 100_000: 3.0,
    })
    (message,) = await store.get_messages(session, "desk")
    assert message["content"] == "my order is 77"
    # Nor any other session its summaries: marking walks through all of them.
    broken = f"omnicoreagent_memory:broken_{session}"
    await client.set(broken, "not a list of messages")
    try:
        await store.mark_messages_summarized([message["id"]], summary_id="s", retention_policy="keep")
        assert await store.get_messages(session, "desk") == []
    finally:
        await client.delete(broken)
