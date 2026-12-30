"""A worker that shuts down in the middle of a plain task's run used to fail the
run, where a kill did not: a deploy cost more than a crash. Since 0.9.0 the next
worker goes on with it, as it does with a goal's (the user's choice, 2026-12-30)."""

from __future__ import annotations

import asyncio
import time

import pytest

from omnicoreagent.background import RunStatus
from test_a_pause_a_deploy_and_a_stop import _asks_before_sending, _begins, _model, _over, _sends, looks_soon  # noqa: F401
from test_a_run_ends_as_its_record_says import _manager
from test_goals import _agent
from test_goals_never_stick import _seen
from test_uncertain_repeat_asks import call


async def _register(manager, **options):
    await manager.register_task(
        task_id="t", agent_id="steward", query="q", schedule={"type": "manual"}, **options
    )


@pytest.fixture
def store(tmp_path):
    return {"backend": "sql", "url": f"sqlite:///{tmp_path / 'tasks.db'}"}


async def _statuses(manager, run_id):
    return [item.status.value for item in await manager.list_attempts(run_id)]


@pytest.mark.asyncio
@pytest.mark.parametrize("how", ["shutdown", "the loop is cancelled", "three workers"])
async def test_it_goes_on_with_the_next_worker(how, store):
    """However the worker ends, short of a kill, and with no retries at all."""
    sent = []
    agent = await _agent([call("c1", tool="send", to="ada")], "all sent", tools=_sends(sent))
    _model(agent, None, 30)
    first = await _manager(agent, store, workers=3 if how == "three workers" else 1)
    await _register(first)
    await first.start()
    run_id = await _begins(first, "t", sent)
    if how == "the loop is cancelled":  # Ctrl-C with no shutdown()
        first._worker_task.cancel()
        await asyncio.gather(first._worker_task, return_exceptions=True)
        first._worker_task = None
        assert (await first.get_run(run_id)).status == RunStatus.QUEUED
    await first.shutdown()
    second = await _manager(agent, store)
    await second.start()
    try:
        ended = await _over(second, run_id)
        assert (ended.status, ended.result_preview) == (RunStatus.COMPLETED, "all sent"), ended.error
        assert await _statuses(second, run_id) == ["interrupted", "completed"] and sent == ["ada"]
    finally:
        await second.shutdown()


@pytest.mark.asyncio
async def test_it_goes_on_through_several_deploys(store):
    sent = []
    agent = await _agent(
        *[[call(f"c{n}", tool="send", to=name)] for n, name in enumerate(["ada", "bo", "cy"])], "all sent",
        tools=_sends(sent),
    )
    think, slow = agent.llm_connection.llm_call, [30, 30, 30]

    async def llm_call(*args, **kwargs):
        if sent and slow and len(sent) == 4 - len(slow):
            slow.pop()
            await asyncio.sleep(30)
        return await think(*args, **kwargs)

    agent.llm_connection.llm_call = llm_call
    manager = await _manager(agent, store)
    await _register(manager)
    await manager.start()
    run_id = (await manager.run_now("t")).run_id
    for times in (1, 2, 3):
        async def has_sent(times=times):
            return len(sent) == times and len(slow) == 3 - times

        await _seen(has_sent)
        await manager.shutdown()
        manager = await _manager(agent, store)
        await manager.start()
    try:
        ended = await _over(manager, run_id)
        assert ended.status == RunStatus.COMPLETED, ended.error
        assert sent == ["ada", "bo", "cy"]
        assert await _statuses(manager, run_id) == ["interrupted"] * 3 + ["completed"]
    finally:
        await manager.shutdown()


@pytest.mark.asyncio
@pytest.mark.parametrize("retries", [0, 2])
@pytest.mark.parametrize("sends", [False, True])
async def test_an_agent_whose_memory_went_with_its_process(retries, sends, store):
    """The default memory is in the process. A run that had changed nothing starts
    over, as its retry always did. One that had sent an email doesn't."""
    sent = []
    first_turns = ([call("c1", tool="send", to="ada")], "x") if sends else ("x",)
    agent = await _agent(*first_turns, tools=_sends(sent))
    _model(agent, *([None] if sends else []), 30)
    first = await _manager(agent, store)
    await _register(first, retry_policy={"max_retries": retries, "initial_delay_seconds": 0})
    await first.start()
    if sends:
        run_id = await _begins(first, "t", sent)
    else:
        run_id = (await first.run_now("t")).run_id

        async def thinks():
            return (await agent.get_run(run_id) or {}).get("status") == "running"

        await _seen(thinks)
        await asyncio.sleep(0.2)
    await first.shutdown()
    again = await _agent([call("c9", tool="send", to="ada")], "sent now", tools=_sends(sent))
    second = await _manager(again, store)
    await second.start()
    try:
        ended = await _over(second, run_id)
        assert sent == ["ada"]
        if sends:
            assert ended.status == RunStatus.FAILED and "no record of it" in ended.error
            assert again.llm_connection.calls == []
        else:
            assert (ended.status, ended.result_preview) == (RunStatus.COMPLETED, "sent now"), ended.error
    finally:
        await second.shutdown()


@pytest.mark.asyncio
async def test_a_call_that_was_cut_off_is_not_made_again(store):
    from omnicoreagent.core.tools.local_tools_registry import ToolRegistry

    sent, tools = [], ToolRegistry()

    @tools.register_tool("send")
    async def send(to: str) -> dict:
        "Sends an email."
        sent.append(to)
        await asyncio.sleep(30)
        return {"sent": to}

    agent = await _agent([call("c1", tool="send", to="ada")], "I'll check first", tools=tools)
    first = await _manager(agent, store)
    await _register(first)
    await first.start()
    run_id = (await first.run_now("t")).run_id

    async def has_sent():
        return sent

    await _seen(has_sent)
    await first.shutdown()
    second = await _manager(agent, store)
    await second.start()
    try:
        ended = await _over(second, run_id)
        assert ended.status == RunStatus.COMPLETED and ended.result_preview == "I'll check first", ended.error
        assert sent == ["ada"] and "taken effect" in str(agent.llm_connection.calls[-1])
    finally:
        await second.shutdown()


@pytest.mark.asyncio
async def test_a_cancelled_run_stays_cancelled(store):
    sent = []
    agent = await _agent([call("c1", tool="send", to="ada")], "x", tools=_sends(sent))
    _model(agent, None, 30)
    manager = await _manager(agent, store)
    await _register(manager)
    await manager.start()
    run_id = await _begins(manager, "t", sent)
    await manager.task_store.request_cancel(run_id)  # from another process, just before
    await manager.shutdown()
    again = await _manager(agent, store)
    try:
        assert (await again.get_run(run_id)).status == RunStatus.CANCELLED
        assert (await agent.get_run(run_id))["status"] == "cancelled"
    finally:
        await again.shutdown()


@pytest.mark.asyncio
async def test_one_that_its_caller_gave_up_on_does_not_hold_the_task(store):
    """``run_now(wait=True)`` in a script without a worker: nobody would come to go
    on with it, and every later run would be skipped for it."""
    sent = []
    agent = await _agent(
        [call("c1", tool="send", to="ada")], [call("c2", tool="send", to="bo")], "sent", tools=_sends(sent)
    )
    _model(agent, None, 30)
    manager = await _manager(agent, store)
    await _register(manager)
    try:
        with pytest.raises(asyncio.TimeoutError):
            await asyncio.wait_for(manager.run_now("t", wait=True), 1)
        (left,) = await manager.list_runs()
        assert left.status == RunStatus.FAILED and "worker shutdown" in left.error
        run = await manager.run_now("t", wait=True, timeout_seconds=10)
        assert run.status == RunStatus.COMPLETED and sent == ["ada", "bo"]
    finally:
        await manager.shutdown()


@pytest.mark.asyncio
async def test_an_agent_that_keeps_no_records_ends_as_before(store):
    class Plain:
        name = "steward"

        def __init__(self):
            self.calls = []

        async def run(self, query, session_id=None, run_id=None):
            self.calls.append(run_id)
            await asyncio.sleep(30 if len(self.calls) == 1 else 0)
            return {"response": "done"}

    agent = Plain()
    manager = await _manager(agent, store)
    await _register(manager)
    await manager.start()
    run_id = (await manager.run_now("t")).run_id

    async def begun():
        return agent.calls

    await _seen(begun)
    await manager.shutdown()
    again = await _manager(agent, store)
    try:
        run = await again.get_run(run_id)
        assert run.status == RunStatus.FAILED and "worker shutdown" in run.error
    finally:
        await again.shutdown()


@pytest.mark.asyncio
async def test_a_manager_that_starts_again_goes_on_itself():
    sent = []
    agent = await _agent([call("c1", tool="send", to="ada")], "all sent", tools=_sends(sent))
    _model(agent, None, 30)
    manager = await _manager(agent)
    await _register(manager)
    await manager.start()
    run_id = await _begins(manager, "t", sent)
    await manager.shutdown()
    assert (await manager.task_store.get_run(run_id)).status == RunStatus.QUEUED
    await manager.start()
    try:
        ended = await _over(manager, run_id)
        assert ended.status == RunStatus.COMPLETED and sent == ["ada"], ended.error
    finally:
        await manager.shutdown()


@pytest.mark.asyncio
async def test_a_question_asked_before_the_shutdown_still_waits(store, looks_soon):  # noqa: F811
    sent = []
    agent = await _agent([call("c1", tool="send", to="ada")], "all sent", tools=_sends(sent), **_asks_before_sending())
    first = await _manager(agent, store)
    await _register(first)
    await first.start()
    run_id = (await first.run_now("t")).run_id

    async def waits():
        return (await first.get_run(run_id)).status == RunStatus.AWAITING_APPROVAL

    await _seen(waits)
    await first.shutdown()
    second = await _manager(agent, store)
    await second.start()
    try:
        (approval,) = (await agent.get_run(run_id))["approvals"]
        await agent.resolve_approval(run_id, approval["approval_id"], decision="approve", approver="boss")

        async def done():
            return (await second.get_run(run_id)).status == RunStatus.COMPLETED

        await _seen(done)
        assert sent == ["ada"]
    finally:
        await second.shutdown()


# --- what the ninth review found ------------------------------------------------------


@pytest.mark.asyncio
@pytest.mark.parametrize("options", [{}, {"remember_between_runs": True}, {"retry_policy": {"max_retries": 1, "initial_delay_seconds": 0}}])
async def test_a_script_without_a_worker_is_not_blocked_by_its_last_run(options, store):
    """``run_now(wait=True, timeout_seconds=)`` and ``shutdown()``, as a cron job does.
    Queued again, the run waited for a worker that never comes, and every later one
    was skipped for it."""
    sent = []
    agent = await _agent([call("c1", tool="send", to="ada")], [call("c2", tool="send", to="bo")], "sent", tools=_sends(sent))
    _model(agent, None, 30)
    ends = []
    for _ in range(3):
        manager = await _manager(agent, store)
        await _register(manager, replace=True, **options)
        run = await manager.run_now("t", wait=True, timeout_seconds=1)
        await manager.shutdown()
        ends.append(run.status)
        agent.llm_connection.turns = agent.llm_connection.turns or ["nothing to do"]
    assert ends[1:] == [RunStatus.COMPLETED, RunStatus.COMPLETED], ends


@pytest.mark.asyncio
@pytest.mark.parametrize("waits", ["wait_for_run", "run_until_terminal", "run_now"])
async def test_whoever_waits_for_the_run_is_answered(waits, store):
    """They waited for good, or ran it again here after ``shutdown()`` had returned."""
    sent = []
    agent = await _agent([call("c1", tool="send", to="ada")], [call("c2", tool="send", to="bo")], "x", tools=_sends(sent))
    _model(agent, None, 30)
    manager = await _manager(agent, store)
    await _register(manager)
    await manager.start()
    if waits == "run_now":
        waiter = asyncio.create_task(manager.run_now("t", wait=True))
    else:
        run_id = (await manager.run_now("t")).run_id
        waiter = asyncio.create_task(getattr(manager, waits)(run_id))

    async def has_sent():
        return sent

    await _seen(has_sent)
    await asyncio.sleep(0.2)
    await manager.shutdown()
    left = await asyncio.wait_for(waiter, 3)
    assert left.status == RunStatus.QUEUED
    await asyncio.sleep(0.5)
    assert sent == ["ada"], "it went on in a process that had shut down"


@pytest.mark.asyncio
@pytest.mark.parametrize("retries", [0, 1])
async def test_an_apps_own_run_is_not_begun_again(retries, store):
    """Its ``run`` charges a customer and then has ours do the rest. The record says
    nothing of the charge, so the next worker would make it again."""
    from omnicoreagent import OmniCoreAgent

    charged = []

    class Billing(OmniCoreAgent):
        async def run(self, query, **kwargs):
            charged.append(kwargs["run_id"])
            return await super().run(query, **kwargs)

    sent = []
    agent = await _agent([call("c1", tool="send", to="ada")], "x", "y", tools=_sends(sent))
    agent.__class__ = Billing
    _model(agent, None, 30)
    first = await _manager(agent, store)
    await _register(first, retry_policy={"max_retries": retries, "initial_delay_seconds": 0})
    await first.start()
    run_id = (await first.run_now("t")).run_id

    async def has_sent():
        calls = (await agent.get_run(run_id) or {}).get("tool_calls") or [{}]
        return calls[0].get("outcome") == "success"

    await _seen(has_sent)
    await first.shutdown()
    second = await _manager(agent, store)
    await second.start()
    try:
        ended = await _over(second, run_id)
        assert ended.status == RunStatus.FAILED and "worker shutdown" in ended.error
        assert (charged, sent) == ([run_id], ["ada"])
    finally:
        await second.shutdown()


@pytest.mark.asyncio
@pytest.mark.parametrize("how", ["fails", "never answers"])
async def test_a_memory_that_is_away_at_the_shutdown_costs_no_run(how, store, monkeypatch):
    from omnicoreagent.background import supervisor as supervisor_module

    monkeypatch.setattr(supervisor_module, "READ_AT_A_SHUTDOWN", 0.3)
    sent, away = [], []
    agent = await _agent([call("c1", tool="send", to="ada")], "all sent", tools=_sends(sent))
    _model(agent, None, 30)
    memory = agent.memory_router.memory_store
    read = memory.get_run_state

    async def get_run_state(run_id):
        if away and how == "fails":
            raise ConnectionError("the memory is away")
        if away:
            await asyncio.sleep(3600)
        return await read(run_id)

    memory.get_run_state = get_run_state
    first = await _manager(agent, store)
    await _register(first)
    await first.start()
    run_id = await _begins(first, "t", sent)
    away.append(1)
    await asyncio.wait_for(first.shutdown(), 8)
    away.clear()
    second = await _manager(agent, store)
    await second.start()
    try:
        ended = await _over(second, run_id)
        assert (ended.status, ended.result_preview) == (RunStatus.COMPLETED, "all sent"), ended.error
        assert sent == ["ada"]
    finally:
        await second.shutdown()


@pytest.mark.asyncio
@pytest.mark.parametrize("when", ["during it", "after it"])
@pytest.mark.parametrize("waits", ["wait_for_run", "run_until_terminal"])
async def test_whoever_begins_to_wait_too_late_is_answered(waits, when, store):
    """Nobody here goes on with the run. The wait never ended (a review, 2026-12-30)."""
    sent = []
    agent = await _agent([call("c1", tool="send", to="ada")], "done", tools=_sends(sent))
    _model(agent, None, 30)
    manager = await _manager(agent, store)
    await _register(manager)
    await manager.start()
    run_id = await _begins(manager, "t", sent)
    if when == "during it":
        ends = asyncio.create_task(manager.shutdown())
        await asyncio.sleep(0)
        left = await asyncio.wait_for(getattr(manager, waits)(run_id), 5)
        await ends
    elif waits == "wait_for_run":
        await manager.shutdown()
        left = await asyncio.wait_for(manager.wait_for_run(run_id), 5)
    else:  # Asked for after the shutdown, it runs the run here, as documented.
        await manager.shutdown()
        _model(agent, None)
        left = await asyncio.wait_for(manager.run_until_terminal(run_id), 5)
        assert left.status == RunStatus.COMPLETED and sent == ["ada"]
        return
    assert left.status == RunStatus.QUEUED


@pytest.mark.asyncio
@pytest.mark.parametrize("before", ["a caller gave up", "a start and a shutdown"])
async def test_a_run_that_was_given_back_later_is_not_waited_for_either(before, store):
    """After the shutdown, whoever runs the run here can give up too, and a worker can
    come and go without taking it. A wait then never ended (a review, 2026-12-30)."""
    sent = []
    agent = await _agent([call("c1", tool="send", to="ada")], "done", tools=_sends(sent))
    _model(agent, None, 30)
    manager = await _manager(agent, store)
    await _register(manager, remember_between_runs=True)
    await manager.start()
    if before == "a caller gave up":
        await manager.shutdown()
        run_id = (await manager.run_now("t")).run_id
        caller = asyncio.create_task(manager.run_until_terminal(run_id))

        async def has_sent():
            return sent

        await _seen(has_sent)
        caller.cancel()
        await asyncio.gather(caller, return_exceptions=True)
    else:
        run_id = await _begins(manager, "t", sent)
        await manager.shutdown()

        async def nothing():
            return None

        manager._supervisor.claim_one = nothing
        await manager.start()
        await manager.shutdown()
    left = await asyncio.wait_for(manager.wait_for_run(run_id), 5)
    assert left.status == RunStatus.QUEUED and sent == ["ada"]


@pytest.mark.asyncio
@pytest.mark.parametrize("timeout", [None, 20])
async def test_a_caller_that_runs_it_itself_gets_the_run_and_no_cancelled_error(timeout, store):
    sent = []
    agent = await _agent([call("c1", tool="send", to="ada")], "done", tools=_sends(sent))
    _model(agent, None, 30)
    manager = await _manager(agent, store)
    await _register(manager)
    caller = asyncio.create_task(manager.run_now("t", wait=True, timeout_seconds=timeout))

    async def has_sent():
        return sent

    await _seen(has_sent)
    await manager.shutdown()
    left = await asyncio.wait_for(caller, 5)
    assert left.status == RunStatus.FAILED and "worker shutdown" in left.error


@pytest.mark.asyncio
async def test_a_caller_that_is_cancelled_itself_still_is(store):
    agent = await _agent("done")
    _model(agent, 30)
    manager = await _manager(agent, store)
    await _register(manager)
    caller = asyncio.create_task(manager.run_now("t", wait=True))
    await asyncio.sleep(0.3)
    caller.cancel()
    with pytest.raises(asyncio.CancelledError):
        await caller
    await manager.shutdown()


@pytest.mark.asyncio
async def test_a_first_save_that_lands_after_the_shutdown_cut_it(store):
    """The database had the write already when the run was cancelled. The run's own
    next save met it, took it for another process's, and left "running" there."""
    agent = await _agent("done")
    memory = agent.memory_router.memory_store
    save, saving = memory.save_run_state, asyncio.Event()

    async def save_run_state(record, expected_version):
        version = await save(record, expected_version)
        if not saving.is_set():
            saving.set()
            await asyncio.sleep(30)  # the answer is on its way
        return version

    memory.save_run_state = save_run_state
    first = await _manager(agent, store)
    await _register(first)
    await first.start()
    run_id = (await first.run_now("t")).run_id
    await asyncio.wait_for(saving.wait(), 5)
    await first.shutdown()
    assert (await agent.get_run(run_id))["status"] == "interrupted"
    second = await _manager(agent, store)
    await second.start()
    try:
        ended = await _over(second, run_id)
        assert (ended.status, ended.result_preview) == (RunStatus.COMPLETED, "done"), ended.error
    finally:
        await second.shutdown()


@pytest.mark.asyncio
async def test_a_claim_that_lands_after_the_worker_was_stopped_is_given_back(store):
    """A cancellation doesn't reach the database. The run waited for the lease of
    a worker that was gone."""
    agent = await _agent("done")
    manager = await _manager(agent, store)
    await _register(manager)
    claim, claiming = manager.task_store._claim_next_run, asyncio.Event()
    loop = asyncio.get_running_loop()

    def slowly(*args):
        loop.call_soon_threadsafe(claiming.set)
        time.sleep(0.1)
        return claim(*args)

    close = manager.task_store.close

    async def close_later():  # other runs take a while to stop
        await asyncio.sleep(0.3)
        await close()

    manager.task_store._claim_next_run, manager.task_store.close = slowly, close_later
    run_id = (await manager.run_now("t")).run_id
    await manager.start()
    await asyncio.wait_for(claiming.wait(), 5)
    await manager.shutdown()
    left = await manager.get_run(run_id)
    assert (left.status, left.lease_owner) == (RunStatus.QUEUED, None)


@pytest.mark.asyncio
async def test_run_until_terminal_waits_for_a_worker_that_was_quicker(store):
    agent = await _agent("done")
    _model(agent, 0.5)
    manager = await _manager(agent, store)
    await _register(manager)
    claim, taken = manager.task_store.claim_run, []

    async def claim_run(run_id, worker_id, lease_seconds):
        if not taken:
            taken.append(1)
            await manager.start()
            while (await manager.get_run(run_id)).status == RunStatus.QUEUED:
                await asyncio.sleep(0.01)
        return await claim(run_id, worker_id, lease_seconds)

    manager.task_store.claim_run = claim_run
    try:
        ended = await asyncio.wait_for(manager.run_now("t", wait=True), 10)
        assert taken and ended.status == RunStatus.COMPLETED
    finally:
        await manager.shutdown()


@pytest.mark.asyncio
@pytest.mark.parametrize("how", ["raises", "is given up on"])
async def test_nobody_waits_for_a_shutdown_that_went_wrong(how, store):
    """The store's ``close`` failed, or the app stopped waiting for it. Every wait
    in that process then went on for good, past its own timeout."""
    agent = await _agent("done")
    manager = await _manager(agent, store)
    await _register(manager)
    close = manager.task_store.close

    async def goes_wrong():
        await close()
        if how == "raises":
            raise ConnectionError("the store is away")
        await asyncio.sleep(30)

    await manager.start()
    manager.task_store.close = goes_wrong
    with pytest.raises((ConnectionError, TimeoutError)):
        await asyncio.wait_for(manager.shutdown(), 0.5)
    manager.task_store.close = close
    await manager.start()
    try:
        ended = await asyncio.wait_for(manager.run_now("t", wait=True, timeout_seconds=3), 6)
        assert ended.status == RunStatus.COMPLETED
    finally:
        await manager.shutdown()


@pytest.mark.asyncio
@pytest.mark.parametrize("waits", ["wait_for_run", "run_until_terminal"])
async def test_a_slow_shutdown_takes_nobody_past_their_timeout(waits, store):
    agent = await _agent("done")
    _model(agent, 30)
    manager = await _manager(agent, store)
    await _register(manager)
    await manager.start()
    run_id = (await manager.run_now("t")).run_id
    close = manager.task_store.close

    async def slowly():
        await asyncio.sleep(2.5)
        await close()

    manager.task_store.close = slowly
    ends = asyncio.create_task(manager.shutdown())
    await asyncio.sleep(0.05)
    began = time.monotonic()
    await getattr(manager, waits)(run_id, timeout_seconds=0.5)
    assert time.monotonic() - began < 1.5
    await ends


@pytest.mark.asyncio
async def test_a_manager_that_shut_down_can_still_wait_for_another_ones_run(store):
    agent = await _agent("done")
    client = await _manager(agent, store)
    await _register(client)
    await client.start()
    await client.shutdown()
    _model(agent, 0.5)
    other = await _manager(agent, store)
    await other.start()
    try:
        run_id = (await client.run_now("t")).run_id
        ended = await asyncio.wait_for(client.wait_for_run(run_id), 10)
        assert ended.status == RunStatus.COMPLETED
    finally:
        await other.shutdown()
        await client.shutdown()


@pytest.mark.asyncio
async def test_a_run_that_a_worker_here_goes_on_with_is_waited_for(store):
    """It was put back in the queue, by a caller that gave up on it or by an earlier
    shutdown. The wait ended at once, "queued", with the work still to come."""
    agent = await _agent("done", "done")
    _model(agent, 0.6)
    manager = await _manager(agent, store)
    await _register(manager, remember_between_runs=True)
    claim_one = manager._supervisor.claim_one

    async def nothing():
        return None

    manager._supervisor.claim_one = nothing  # the caller is quicker
    await manager.start()
    run_id = (await manager.run_now("t")).run_id
    caller = asyncio.create_task(manager.run_until_terminal(run_id))
    await asyncio.sleep(0.4)
    caller.cancel()
    await asyncio.gather(caller, return_exceptions=True)
    waits = asyncio.create_task(manager.wait_for_run(run_id, timeout_seconds=10))
    await asyncio.sleep(0.2)
    assert not waits.done()
    manager._supervisor.claim_one = claim_one
    try:
        assert (await waits).status == RunStatus.COMPLETED
    finally:
        await manager.shutdown()
