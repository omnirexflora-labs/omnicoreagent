"""Old records are removed once a day, not once in the life of a process.

Found building a small persistent agent on 0.8.2 (2026-12-29). The retention
windows were applied when an agent started its first run and never again, so a
server that stayed up kept every trace and run record from then on; and
nothing at all removed the background manager's runs. 240 wake-ups of a small
agent left 88.6 MB.
"""

from __future__ import annotations

import asyncio
from datetime import datetime, timedelta, timezone

import pytest

from omnicoreagent.background import BackgroundAgentManager, InMemoryTaskStore, RunStatus
from omnicoreagent.background import manager as manager_module
from omnicoreagent.core.runtime import omnicore_agent as agent_module
from test_background_approvals import _manager
from test_background_task_store_contract import agent_spec, background_run, task_spec
from test_run_retention import _agent, _seed


# --- the agent's traces and run records ---------------------------------------------


@pytest.mark.asyncio
async def test_an_agent_that_stays_up_applies_its_windows_again_the_next_day(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    clock = [1000.0]
    monkeypatch.setattr(agent_module.time, "monotonic", lambda: clock[0])
    agent = await _agent()
    await agent.run("day one")
    await _seed(agent, "went_past_its_window", "completed", 31)

    clock[0] += 60 * 60 * 23
    await agent.run("still the same day")
    assert await agent.get_run("went_past_its_window") is not None
    status = agent.telemetry_retention_status()
    assert (status["automatic_runs"], status["runs"]["automatic_runs"]) == (1, 1)

    clock[0] += 60 * 60 * 2
    await agent.run("the next day")
    assert await agent.get_run("went_past_its_window") is None
    status = agent.telemetry_retention_status()
    assert (status["automatic_runs"], status["runs"]["automatic_runs"]) == (2, 2)
    assert status["runs"]["last_cleanup"]["runs_removed"] == 1


# --- the background manager's runs ----------------------------------------------------


async def _with_an_old_run(manager, days=40):
    await manager.task_store.save_agent(agent_spec())
    await manager.task_store.save_task(task_spec("t"))
    old = background_run("t", queued_at=datetime.now(timezone.utc) - timedelta(days=days))
    old = old.model_copy(update={"status": RunStatus.COMPLETED, "finished_at": old.queued_at})
    manager.task_store._runs[old.run_id] = old
    return old


async def _worked(manager, seconds=0.4):
    await manager.start()
    try:
        await asyncio.sleep(seconds)
    finally:
        await manager.shutdown()


@pytest.mark.asyncio
async def test_background_runs_are_all_kept_unless_a_window_is_set(tmp_path):
    manager = _manager(tmp_path)
    old = await _with_an_old_run(manager, days=4000)

    await _worked(manager)

    assert await manager.get_run(old.run_id) is not None
    assert await manager.prune_runs() == 0


@pytest.mark.asyncio
async def test_a_started_manager_removes_runs_past_their_window_every_day(tmp_path, monkeypatch):
    monkeypatch.setattr(manager_module, "_CLEAN_UP_EVERY_SECONDS", 0.1)
    manager = _manager(tmp_path)
    manager.run_history_days = 30
    first = await _with_an_old_run(manager)
    recent = await _with_an_old_run(manager, days=3)
    await manager.start()
    try:
        await asyncio.sleep(0.3)
        assert await manager.get_run(first.run_id) is None
        assert await manager.get_run(recent.run_id) is not None
        later = await _with_an_old_run(manager)
        await asyncio.sleep(0.4)
        assert await manager.get_run(later.run_id) is None, "not only when it starts"
    finally:
        await manager.shutdown()


@pytest.mark.asyncio
async def test_pruning_by_hand_takes_the_window_it_is_given(tmp_path):
    manager = _manager(tmp_path)
    old = await _with_an_old_run(manager)

    assert await manager.prune_runs(days=60) == 0
    assert await manager.prune_runs(days=30) == 1
    assert await manager.get_run(old.run_id) is None


@pytest.mark.asyncio
async def test_a_store_that_cannot_clean_up_does_not_stop_the_worker(tmp_path):
    """A task store written before clean-up existed has no way to do it."""

    class Older(InMemoryTaskStore):
        async def delete_finished_runs(self, before):
            raise NotImplementedError("no delete_finished_runs")

    manager = BackgroundAgentManager(
        task_store=Older(), workspace=_manager(tmp_path)._workspace_io.resolve(), run_history_days=30
    )
    old = await _with_an_old_run(manager)

    await manager.start()
    try:
        await asyncio.sleep(0.3)
        assert manager._worker_task is not None and not manager._worker_task.done()
        assert await manager.get_run(old.run_id) is not None
    finally:
        await manager.shutdown()


@pytest.mark.parametrize("days", [0, -1, 1.5, True, "30"])
def test_the_history_window_must_be_whole_days_or_none(days):
    with pytest.raises(ValueError, match="run_history_days"):
        BackgroundAgentManager(run_history_days=days)


def test_a_server_takes_the_window_from_its_environment(monkeypatch):
    from omnicoreagent import OmniServeConfig

    assert OmniServeConfig().background_run_history_days is None
    monkeypatch.setenv("OMNICOREAGENT_BACKGROUND_RUN_HISTORY_DAYS", "90")
    assert OmniServeConfig().background_run_history_days == 90
