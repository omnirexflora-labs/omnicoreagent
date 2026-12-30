"""What the eighth review on 2026-12-30 found in the reads of a run's record: a
memory that is back at the wrong moment, that never answers, or whose app has a
``get_run`` of its own."""

from __future__ import annotations

import asyncio
from types import SimpleNamespace

import pytest

from omnicoreagent import OmniCoreAgent
from omnicoreagent.background import RunStatus, supervisor as supervisor_module
from test_a_pause_a_deploy_and_a_stop import _sends
from test_a_run_ends_as_its_record_says import _attempts, _is, _manager, _task
from test_goals import _agent
from test_goals_never_stick import _seen
from test_uncertain_repeat_asks import call


def _reads(agent, answer):
    """The store's read of a run's record, through ``answer(run_id, read)``."""
    memory = agent.memory_router.memory_store
    read = memory.get_run_state
    memory.get_run_state = lambda run_id: answer(run_id, read)


@pytest.mark.asyncio
@pytest.mark.parametrize("failed_reads", range(2, 9))
async def test_a_memory_that_is_back_at_any_moment_gives_the_record(failed_reads):
    """Three reads failed, a fourth one was fine, and its answer was thrown away:
    the retry began without the record, and paid again."""
    agent, left = await _agent("x"), [failed_reads]

    async def answer(run_id, read):
        if left[0]:
            left[0] -= 1
            raise ConnectionError("away")
        return {"run_id": run_id, "status": "failed"}

    _reads(agent, answer)
    manager = await _manager(agent)

    async def nobody_cancelled(run_id):
        return False

    running = SimpleNamespace(agent=agent, run=SimpleNamespace(run_id="r"), attempt=None, before=None, before_known=True)
    supervisor = SimpleNamespace(task_store=SimpleNamespace(is_cancel_requested=nobody_cancelled))
    assert await type(manager._supervisor)._read_what_it_did(supervisor, running) is True
    assert running.before["status"] == "failed" and running.before_known


@pytest.mark.asyncio
@pytest.mark.parametrize("failed_reads", range(3, 14, 2))
async def test_a_retry_pays_nothing_twice_when_the_memory_flaps(failed_reads):
    sent, left = [], [failed_reads]
    agent = await _agent([call("c1", tool="send", to="ada")], [call("c2", tool="send", to="ada")], "sent", tools=_sends(sent))
    think, failed = agent.llm_connection.llm_call, []

    async def llm_call(*args, **kwargs):
        if sent and not failed:
            failed.append(1)
            raise ConnectionError("the model is away")
        return await think(*args, **kwargs)

    async def answer(run_id, read):
        if failed and left[0]:
            left[0] -= 1
            raise ConnectionError("the memory is away")
        return await read(run_id)

    agent.llm_connection.llm_call = llm_call
    _reads(agent, answer)
    manager = await _manager(agent)
    await _task(manager)
    try:
        run = await manager.run_now("t", wait=True, timeout_seconds=20)
        assert sent == ["ada"] and run.status == RunStatus.FAILED and "Not retried" in run.error
    finally:
        await manager.shutdown()


@pytest.mark.asyncio
@pytest.mark.parametrize("cancelled", [False, True])
async def test_a_memory_that_never_answers_does_not_hold_the_run(cancelled, monkeypatch):
    monkeypatch.setattr(supervisor_module, "READ_TRIES_FOR", 0.3)
    agent = await _agent("x", "y", "z")
    tries, hangs = [], []

    async def llm_call(*args, **kwargs):
        tries.append(1)
        raise ConnectionError("the model is away")

    async def answer(run_id, read):
        if hangs:
            await asyncio.sleep(3600)
        return await read(run_id)

    agent.llm_connection.llm_call = llm_call
    _reads(agent, answer)
    manager = await _manager(agent)
    await _task(manager, retry_policy={"max_retries": 1, "retry_on": ["exception"], "initial_delay_seconds": 1})
    await manager.start()
    try:
        run = await manager.run_now("t")
        await _seen(lambda: _attempts(manager, run.run_id, 1, RunStatus.QUEUED))
        hangs.append(1)
        await _seen(lambda: _attempts(manager, run.run_id, 2, RunStatus.RUNNING))
        if cancelled:
            await manager.cancel_run(run.run_id)
        ends = RunStatus.CANCELLED if cancelled else RunStatus.FAILED
        await _seen(lambda: _is(manager, run.run_id, ends), 8)
        assert len(tries) == 1
        assert (await manager.list_attempts(run.run_id))[-1].status.value == ends.value
    finally:
        hangs.clear()
        await manager.shutdown()


@pytest.mark.asyncio
async def test_an_apps_own_get_run_that_raises_for_an_unknown_run_stops_no_goal(monkeypatch):
    """It read as a memory that is away, so the goal's next runs did not begin."""
    monkeypatch.setattr(supervisor_module, "READ_TRIES_FOR", 0.3)

    class Theirs(OmniCoreAgent):
        async def get_run(self, run_id):
            record = await super().get_run(run_id)
            if record is None:
                raise LookupError(run_id)
            return record

    agent = await _agent("fine", "fine")
    agent.__class__ = Theirs
    manager = await _manager(agent)
    await manager.goals.create("g", outcome="o", check_every="1d")
    try:
        first = await manager.run_now("goal.g")
        await manager.cancel_run(first.run_id)  # in the queue: it has no record
        run = await manager.run_now("goal.g", wait=True, timeout_seconds=10)
        assert run.status == RunStatus.COMPLETED, run.error
    finally:
        await manager.shutdown()


@pytest.mark.asyncio
@pytest.mark.parametrize("damage", ["not text", "never comes back"])
async def test_damaged_records_of_earlier_runs_cost_one_wait(damage, monkeypatch):
    monkeypatch.setattr(supervisor_module, "READ_TRIES_FOR", 1.0)
    agent = await _agent(*["fine"] * 5)
    manager = await _manager(agent)
    await manager.goals.create("g", outcome="o", check_every="1d")
    broken = []

    async def answer(run_id, read):
        if run_id in broken:
            if damage == "not text":
                b"\xff".decode()
            raise ConnectionError("this one can't be read")
        return await read(run_id)

    try:
        for _ in range(3):
            broken.append((await manager.run_now("goal.g", wait=True, timeout_seconds=10)).run_id)
        _reads(agent, answer)
        began = asyncio.get_running_loop().time()
        run = await manager.run_now("goal.g", wait=True, timeout_seconds=20)
        assert run.status == RunStatus.COMPLETED, run.error
        # It took one wait for each of them, and twice over: 6 seconds.
        assert asyncio.get_running_loop().time() - began < (0.9 if damage == "not text" else 4.5)
    finally:
        await manager.shutdown()
