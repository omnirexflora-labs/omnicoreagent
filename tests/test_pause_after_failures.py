"""A schedule that keeps failing stops, and says why.

On 0.8.2 (2026-12-29) a tool sent an email and then hung. Each run failed at its
deadline, the next one came on time, and 7 emails went out in 14 seconds. The
schedule had no memory of failing.
"""

from __future__ import annotations

import asyncio

import pytest

from omnicoreagent.background import BackgroundAgentManager, GoalStatus, RunStatus
from test_goals import _agent, _client, _look_often, _runs, _setup, _until  # noqa: F401

EVERY_SECOND = {"type": "interval", "seconds": 1}


class Broken:
    """A model that is down until ``fixed``."""

    def __init__(self):
        self.calls, self.fixed = 0, False

    async def llm_call(self, messages, tools=None, **kwargs):
        self.calls += 1
        if not self.fixed:
            raise RuntimeError("the model is down")
        return "done"

    async def llm_stream(self, messages, tools=None):
        yield {"type": "turn_complete", "turn": await self.llm_call(messages, tools)}


async def _broken(store="in_memory", start=True):
    agent = await _agent()
    agent.llm_connection = Broken()
    manager = BackgroundAgentManager(task_store=store)
    await manager.register_agent("steward", agent, replace=True)
    if start:
        await manager.start()
    return agent, manager


async def _task(manager, task_id="t", **more):
    await manager.register_task(
        task_id=task_id, agent_id="steward", query="q", schedule=EVERY_SECOND, replace=True, **more
    )


async def _paused(manager, task_id="t", seconds=10):
    for _ in range(int(seconds / 0.05)):
        state = await manager.task_store.get_schedule_state(task_id)
        if state.paused:
            return state.paused_reason
        await asyncio.sleep(0.05)
    raise AssertionError("it was never paused")


async def _ended(manager, task_id="t"):
    ended = (RunStatus.FAILED, RunStatus.COMPLETED, RunStatus.TIMEOUT)
    return [run for run in await manager.list_runs(task_id=task_id) if run.status in ended]


@pytest.mark.asyncio
async def test_a_task_pauses_after_three_failed_runs_and_says_why():
    agent, manager = await _broken()
    try:
        await _task(manager, pause_after_failures=3)
        reason = await _paused(manager)
        assert reason.startswith("3 runs in a row failed. The last error: ") and "model is down" in reason
        await asyncio.sleep(1.3)
        assert len(await _ended(manager)) == 3

        # Resumed, it gets three more tries, and one success clears the count.
        await manager.resume_task("t")
        await asyncio.sleep(1.2)
        assert not (await manager.task_store.get_schedule_state("t")).paused, "one more failure is not three"
        agent.llm_connection.fixed = True
        await asyncio.sleep(1.2)
        assert not (await manager.task_store.get_schedule_state("t")).paused
    finally:
        await manager.shutdown()


@pytest.mark.asyncio
async def test_a_plain_task_goes_on_unless_it_was_asked_to_pause():
    _, manager = await _broken()
    try:
        await _task(manager)
        await asyncio.sleep(4.5)
        assert len(await _ended(manager)) >= 4
        assert not (await manager.task_store.get_schedule_state("t")).paused
    finally:
        await manager.shutdown()


@pytest.mark.asyncio
async def test_the_count_and_the_pause_survive_a_restart(tmp_path):
    store = {"backend": "sql", "url": f"sqlite:///{tmp_path}/tasks.db"}
    _, first = await _broken(store)
    await _task(first, pause_after_failures=2)
    while not await _ended(first):
        await asyncio.sleep(0.05)
    await first.shutdown()
    before = len(await _ended(first))
    assert before == 1

    _, second = await _broken(store)
    try:
        await _task(second, pause_after_failures=2)  # as a program does at each start
        await _paused(second)
        assert len(await _ended(second)) == 2
    finally:
        await second.shutdown()
    # Registering it once more does not undo the pause, nor the count's start.
    _, third = await _broken(store, start=False)
    await _task(third, pause_after_failures=2)
    assert (await third.task_store.get_schedule_state("t")).paused
    await third.resume_task("t")
    since = (await third.task_store.get_task("t")).metadata["omnicoreagent.failures_count_since"]
    await _task(third, pause_after_failures=2)
    assert (await third.task_store.get_task("t")).metadata["omnicoreagent.failures_count_since"] == since
    await third.shutdown()


@pytest.mark.asyncio
async def test_a_goal_whose_runs_keep_failing_is_stopped_until_it_is_resumed():
    agent, manager = await _broken()
    try:
        await manager.goals.create("g", outcome="x", check_every=1, created_by="ada")
        goal = await _until(manager, "g", GoalStatus.STOPPED)
        assert goal.reason.startswith("3 runs in a row failed. The last error: ")
        assert len(await _runs(manager, "g")) == 3

        agent.llm_connection.fixed = True
        await manager.goals.resume("g", by="ada")
        await asyncio.sleep(1.5)
        goal = await manager.goals.get("g")
        assert goal.status == GoalStatus.ACTIVE
        assert RunStatus.COMPLETED in {run.status for run in await _runs(manager, "g")}

        await manager.goals.create("stubborn", outcome="x", pause_after_failures=None)
        task = await manager.task_store.get_task("goal.stubborn")
        assert task.metadata["omnicoreagent.pause_after_failures"] is None
    finally:
        await manager.shutdown()


@pytest.mark.asyncio
@pytest.mark.parametrize("value", [0, -1, True, "3"])
async def test_the_number_is_checked_when_it_is_given(value):
    _, manager = await _setup(start=False)
    with pytest.raises(ValueError, match="pause_after_failures"):
        await _task(manager, pause_after_failures=value)
    with pytest.raises(ValueError, match="pause_after_failures"):
        await manager.goals.create("g", outcome="x", pause_after_failures=value)


def test_it_is_set_over_http():
    agent = asyncio.run(_agent("one"))
    with _client(agent) as client:
        made = client.post("/background/tasks", json={
            "task_id": "t", "query": "q", "schedule": {"type": "manual"}, "pause_after_failures": 5})
        assert made.json()["metadata"]["omnicoreagent.pause_after_failures"] == 5
        assert client.post("/goals", json={"outcome": "x"}).json()["pause_after_failures"] == 3
        assert client.post("/goals", json={"outcome": "y", "pause_after_failures": None}).json()["pause_after_failures"] is None
