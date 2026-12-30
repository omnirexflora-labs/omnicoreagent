"""A background run that waits for a person does not wait for ever.

Found building a small persistent agent on 0.8.2 (2026-12-29): the agent woke
every second and one wake-up asked for an approval. Nobody called
`manager.resume_run`, so:

- after the approval expired, the run still read `awaiting_approval`, held its
  task's slot, and every later wake-up was skipped (4 rounds of 4);
- the same happened after a person said yes, when the process that took the
  answer did not hold the manager.

The worker now queues a waiting run again once what it waits on is decided or
expired. A client that calls `resume_run` itself still can, first or after.
"""

from __future__ import annotations

import asyncio
from datetime import datetime, timedelta, timezone

import pytest

from omnicoreagent.background import RunStatus
from omnicoreagent.background import waiting as waiting_module
from omnicoreagent.core.runs import decided_waiting
from test_approval_expiry_and_fail_mode import _expire, _refusal_for
from test_background_approvals import _manager, _setup
from test_run_suspend import DELETE, WRITE_AND_DELETE, _file


@pytest.fixture(autouse=True)
def _look_often(monkeypatch):
    monkeypatch.setattr(waiting_module, "CHECK_EVERY_SECONDS", 0.05)
    monkeypatch.setattr(waiting_module, "GRACE_SECONDS", 0.2)


async def _until(manager, run_id, *statuses, seconds=10.0):
    deadline = asyncio.get_running_loop().time() + seconds
    while True:
        run = await manager.get_run(run_id)
        if run.status in statuses or asyncio.get_running_loop().time() > deadline:
            return run
        await asyncio.sleep(0.02)


async def _waiting_run(manager, task_id="tidy"):
    await manager.start()
    run = await manager.run_now(task_id)
    run = await _until(manager, run.run_id, RunStatus.AWAITING_APPROVAL, RunStatus.AWAITING_BUDGET)
    assert run.status in {RunStatus.AWAITING_APPROVAL, RunStatus.AWAITING_BUDGET}
    return run


async def _approve(agent, run_id, decision="approve"):
    (approval,) = (await agent.get_run(run_id))["approvals"]
    await agent.resolve_approval(run_id, approval["approval_id"], decision=decision, approver="alice")


async def _queued_events(manager, run_id):
    return [e for e in await manager.get_run_events(run_id) if e["event"] == "background_run_queued"]


@pytest.mark.asyncio
async def test_a_question_nobody_answers_ends_and_the_run_finishes(tmp_path):
    agent, manager = await _setup(tmp_path, WRITE_AND_DELETE, DELETE, "could not delete it")
    try:
        waiting = await _waiting_run(manager)
        await _expire(agent, waiting.run_id)

        finished = await _until(manager, waiting.run_id, RunStatus.COMPLETED)

        assert finished.status == RunStatus.COMPLETED, "it waited for ever"
        assert _file(tmp_path, "old.txt").exists(), "an expired approval is a no"
        assert "expired" in _refusal_for(agent.llm_connection, "d1")
        assert (await _queued_events(manager, waiting.run_id))[-1]["resumed_after"] == "expired"
        next_run = await manager.run_now("tidy")
        assert next_run.status != RunStatus.SKIPPED, "the task's slot is free again"
    finally:
        await manager.shutdown()


@pytest.mark.asyncio
@pytest.mark.parametrize("decision,deleted", [("approve", True), ("deny", False)])
async def test_a_decided_run_goes_on_without_a_resume_call(tmp_path, decision, deleted):
    agent, manager = await _setup(tmp_path, WRITE_AND_DELETE, DELETE, "done")
    try:
        waiting = await _waiting_run(manager)
        await _approve(agent, waiting.run_id, decision)

        finished = await _until(manager, waiting.run_id, RunStatus.COMPLETED)

        assert finished.status == RunStatus.COMPLETED
        assert _file(tmp_path, "old.txt").exists() is not deleted
        assert finished.attempt == 2, "the same run, continued once"
    finally:
        await manager.shutdown()


@pytest.mark.asyncio
async def test_a_topped_up_budget_goes_on_without_a_resume_call(tmp_path):
    from test_budget_enforcement import _agent as _budget_agent
    from test_budget_pause import ONE_CALL, _two_turns

    model = _two_turns()
    agent = await _budget_agent(model, budgets=ONE_CALL)
    manager = _manager(tmp_path)
    await manager.register_agent("payer", agent)
    await manager.register_task(task_id="spend", agent_id="payer", query="go", schedule={"type": "manual"})
    try:
        waiting = await _waiting_run(manager, "spend")
        await asyncio.sleep(0.4)
        still = await manager.get_run(waiting.run_id)
        assert still.status == RunStatus.AWAITING_BUDGET, "nobody has answered yet"

        await agent.grant_budget(waiting.run_id, amount=2, approver="ops", note="finish this one")

        assert (await _until(manager, waiting.run_id, RunStatus.COMPLETED)).status == RunStatus.COMPLETED
        assert model.calls == 2, "the run carried on rather than starting again"
    finally:
        await manager.shutdown()


@pytest.mark.asyncio
async def test_an_open_question_is_left_alone(tmp_path):
    agent, manager = await _setup(tmp_path, WRITE_AND_DELETE, DELETE, "never")
    try:
        waiting = await _waiting_run(manager)
        await asyncio.sleep(0.5)
        assert (await manager.get_run(waiting.run_id)).status == RunStatus.AWAITING_APPROVAL
        assert len(agent.llm_connection.calls) == 2
    finally:
        await manager.shutdown()


# --- code written before this keeps working ------------------------------------


@pytest.mark.asyncio
async def test_a_client_that_resumes_the_run_itself_is_not_raced(tmp_path, monkeypatch):
    """Decide, then resume_run, as the docs showed: the worker leaves the
    client the grace period to do it."""
    monkeypatch.setattr(waiting_module, "GRACE_SECONDS", 30.0)
    agent, manager = await _setup(tmp_path, WRITE_AND_DELETE, DELETE, "done")
    try:
        waiting = await _waiting_run(manager)
        await _approve(agent, waiting.run_id)
        await asyncio.sleep(0.3)
        queued = await manager.resume_run(waiting.run_id)
        assert queued.status == RunStatus.QUEUED
        assert (await _until(manager, waiting.run_id, RunStatus.COMPLETED)).status == RunStatus.COMPLETED
    finally:
        await manager.shutdown()


@pytest.mark.asyncio
async def test_resume_run_after_the_worker_did_it_returns_the_run(tmp_path):
    """A client that decides now and resumes a minute later used to be the one
    that queued the run. It must not start failing because the worker was first."""
    agent, manager = await _setup(tmp_path, WRITE_AND_DELETE, DELETE, "done")
    try:
        waiting = await _waiting_run(manager)
        await _approve(agent, waiting.run_id)
        await _until(manager, waiting.run_id, RunStatus.COMPLETED)

        run = await manager.resume_run(waiting.run_id)

        assert run.status == RunStatus.COMPLETED
        assert len(await _queued_events(manager, waiting.run_id)) == 2, "nothing was queued again"
    finally:
        await manager.shutdown()


@pytest.mark.asyncio
async def test_it_can_be_turned_off(tmp_path):
    agent, manager = await _setup(tmp_path, WRITE_AND_DELETE, DELETE, "done")
    manager.resume_decided_runs = False
    try:
        waiting = await _waiting_run(manager)
        await _approve(agent, waiting.run_id)
        await asyncio.sleep(0.6)
        assert (await manager.get_run(waiting.run_id)).status == RunStatus.AWAITING_APPROVAL
    finally:
        await manager.shutdown()


# --- one waiting run cannot stop the worker --------------------------------------


@pytest.mark.asyncio
async def test_two_workers_queue_a_decided_run_once(tmp_path):
    agent, manager = await _setup(tmp_path, WRITE_AND_DELETE, DELETE, "done")
    await manager.initialize()
    waiting = await manager.run_now("tidy", wait=True, timeout_seconds=15)
    await _approve(agent, waiting.run_id)
    await asyncio.sleep(0.25)

    other = _manager(tmp_path)
    other.task_store = other._supervisor.task_store = manager.task_store
    other._waiting = waiting_module.WaitingRuns(other)
    await other.register_agent("keeper", agent, replace=True)
    counts = await asyncio.gather(manager._waiting.resume_decided(), other._waiting.resume_decided())

    assert sorted(counts) == [0, 1]
    assert (await manager.get_run(waiting.run_id)).status == RunStatus.QUEUED


@pytest.mark.asyncio
async def test_a_run_that_cannot_be_resumed_does_not_stop_the_others(tmp_path, monkeypatch):
    agent, manager = await _setup(tmp_path, WRITE_AND_DELETE, DELETE, "done")
    waiting = await manager.run_now("tidy", wait=True, timeout_seconds=15)
    await _approve(agent, waiting.run_id)
    await asyncio.sleep(0.25)
    orphan = waiting.model_copy(update={"run_id": "run_of_another_agent", "agent_id": "not_here"})
    manager.task_store._runs[orphan.run_id] = orphan

    assert await manager._waiting.resume_decided() == 1

    assert (await manager.get_run(waiting.run_id)).status == RunStatus.QUEUED
    assert (await manager.get_run(orphan.run_id)).status == RunStatus.AWAITING_APPROVAL


# --- what counts as decided --------------------------------------------------------


def _record(**approval):
    return {
        "run_id": "r1",
        "status": "awaiting_approval",
        "created_at": "2026-12-29T00:00:00+00:00",
        "approvals": [{"approval_id": "a1", "status": "pending", **approval}],
    }


def test_an_expired_question_counts_as_decided_only_where_it_is_asked_for():
    now = datetime.now(timezone.utc)
    record = _record(expires_at=(now - timedelta(minutes=1)).isoformat())

    # OmniServe's sweep: its client may be about to ask again.
    assert decided_waiting(record, grace_seconds=5) is None
    assert decided_waiting(record, grace_seconds=5, include_expired=True)["decision"] == "expired"
    assert decided_waiting(record, grace_seconds=120, include_expired=True) is None
    open_question = _record(expires_at=(now + timedelta(minutes=1)).isoformat())
    assert decided_waiting(open_question, grace_seconds=0, include_expired=True) is None


def test_an_answer_already_used_is_not_the_answer_waited_for():
    record = _record(status="approved", decided_at="2026-12-29T00:00:05+00:00")
    record["approvals"].insert(0, {"approval_id": "a0", "status": "used", "decided_at": "2026-12-29T00:00:01+00:00"})
    assert decided_waiting(record, grace_seconds=5)["decision"] == "approved"
