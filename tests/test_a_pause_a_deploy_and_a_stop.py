"""What a review on 2026-12-30 found at the edges: a worker that is frozen or shut
down in the middle of a run, a goal that is met by the run that fails, and what an
app can still do with a run that ran out of time after everything was stopped.
"""

from __future__ import annotations

import asyncio
import os
import time

from fastapi.testclient import TestClient
import pytest

from omnicoreagent import Identity
from omnicoreagent.background import BackgroundAgentManager, GoalStatus, RunStatus
from omnicoreagent.background.waiting import HAS_RECORD_KEY
from omnicoreagent.core.tools.local_tools_registry import ToolRegistry
from omnicoreagent.serve import OmniServe, OmniServeConfig
from test_a_client_and_a_worker import _soon  # noqa: F401
from test_goals import _agent, _look_often, note  # noqa: F401
from test_goals_never_stick import _seen
from test_the_same_call_in_other_words import ADA, _talk
from test_uncertain_repeat_asks import call


def _sends(sent, seconds=0.0):
    tools = ToolRegistry()

    @tools.register_tool("send")
    async def send(to: str) -> dict:
        """Sends."""
        sent.append(to)
        await asyncio.sleep(seconds)
        return {}

    return tools


def _model(agent, *how):
    """What each model call meets: an error, seconds of waiting, or nothing."""
    real, how = agent.llm_connection.llm_call, list(how)

    async def llm_call(*args, **kwargs):
        met = how.pop(0) if how else None
        if isinstance(met, Exception):
            raise met
        await asyncio.sleep(met or 0)
        return await real(*args, **kwargs)

    agent.llm_connection.llm_call = llm_call


async def _begins(manager, task_id, sent):
    await manager.run_now(task_id)  # a goal's first run may have begun by itself

    async def has_sent():
        return len(sent) == 1

    await _seen(has_sent)
    await asyncio.sleep(0.2)  # its result is saved, and the model thinks
    (run,) = await manager.list_runs(status=RunStatus.RUNNING)
    return run.run_id


async def _over(manager, run_id):
    async def over():
        run = await manager.get_run(run_id)
        return run.status not in {RunStatus.QUEUED, RunStatus.CLAIMED, RunStatus.RUNNING, RunStatus.RETRYING} and run

    return await _seen(over)


# --- the outcome comes before the failures ------------------------------------------


@pytest.mark.asyncio
@pytest.mark.parametrize("judged_by", ["a check", "a person"])
async def test_a_goal_met_by_the_run_that_fails_is_not_stopped(judged_by):
    up, told, tools = [], [], ToolRegistry()

    @tools.register_tool("publish")
    def publish(page: str) -> dict:
        """Publishes."""
        up.append(True)
        return {}

    claims = [call("c2", tool="note_progress", text="it is up", done=True)]
    agent = await _agent([call("c1", tool="publish", page="home")], claims, "never said", tools=tools)
    down = RuntimeError("503 from the model")
    _model(agent, down, down, None, None, down)
    manager = BackgroundAgentManager(task_store="in_memory", on_attention=told.append)
    await manager.register_agent("steward", agent)
    manager.goals.check(lambda: bool(up), name="is_up")
    result = {"text": "up", **({"check": "is_up"} if judged_by == "a check" else {})}
    await manager.goals.create("g", outcome="The page is up", results=[result], created_by="ada")
    try:
        for _ in range(3):
            run = await manager.run_now("goal.g", wait=True, timeout_seconds=10)
            assert run.status == RunStatus.FAILED
        goal = await manager.goals.get("g")
        assert goal.status == (GoalStatus.MET if judged_by == "a check" else GoalStatus.WAITING), goal.reason
        await manager._attendant.deliver()
        assert [item.kind.value for item in told] == ["goal_over" if judged_by == "a check" else "accept"]
    finally:
        await manager.shutdown()


@pytest.mark.asyncio
async def test_a_tool_that_only_reads_and_hangs_every_time_pauses_the_goal():
    tools = ToolRegistry()

    @tools.register_tool("fetch", idempotent=True)
    async def fetch(url: str) -> dict:
        """Reads."""
        await asyncio.sleep(5)
        return {}

    agent = await _agent(*[[call("c", tool="fetch", url="x")], "later"] * 3, tools=tools)
    agent.agent.tool_call_timeout = 0.05
    manager = BackgroundAgentManager(task_store="in_memory")
    await manager.register_agent("steward", agent)
    await manager.goals.create("g", outcome="o")
    try:
        for _ in range(3):
            await manager.run_now("goal.g", wait=True, timeout_seconds=10)
        goal = await manager.goals.get("g")
        assert goal.status == GoalStatus.STOPPED and "fetch" in goal.reason
    finally:
        await manager.shutdown()


# --- a worker that goes away without a crash ----------------------------------------


@pytest.mark.asyncio
@pytest.mark.parametrize("kind", ["goal", "task"])
async def test_a_worker_that_was_frozen_goes_on_with_its_own_run(kind):
    """A laptop slept longer than the lease. The one worker took its own run
    back, stopped its agent, read "cancelled" and failed the run for good."""
    sent = []
    agent = await _agent([call("c1", tool="send", to="ada")], "all sent", tools=_sends(sent))
    _model(agent, None, 30)
    manager = BackgroundAgentManager(task_store="in_memory", lease_seconds=1)
    await manager.register_agent("steward", agent)
    if kind == "goal":
        await manager.goals.create("g", outcome="o")
    else:
        await manager.register_task(task_id="t", agent_id="steward", query="q", schedule={"type": "manual"})
    await manager.start()
    try:
        run_id = await _begins(manager, "goal.g" if kind == "goal" else "t", sent)
        time.sleep(1.5)  # nothing in this process moves, as when the machine sleeps
        ended = await _over(manager, run_id)
        assert (ended.status, ended.result_preview) == (RunStatus.COMPLETED, "all sent"), ended.error
        assert sent == ["ada"]
    finally:
        await manager.shutdown()


@pytest.mark.asyncio
@pytest.mark.parametrize("kind", ["goal", "remembers", "plain"])
async def test_a_deploy_costs_a_goal_no_more_than_a_crash(kind, tmp_path):
    """``shutdown`` in the middle of a run failed it, where a kill did not."""
    sent, store = [], {"backend": "sql", "url": f"sqlite:///{tmp_path / 'tasks.db'}"}
    agent = await _agent([call("c1", tool="send", to="ada")], "all sent", tools=_sends(sent))
    _model(agent, None, 30)

    async def server():
        manager = BackgroundAgentManager(task_store=store)
        await manager.register_agent("steward", agent, replace=True)
        await manager.start()
        return manager

    first = await server()
    if kind == "goal":
        await first.goals.create("g", outcome="o", check_every="1d")
    else:
        await first.register_task(
            task_id="t", agent_id="steward", query="q", schedule={"type": "manual"},
            remember_between_runs=kind == "remembers",
        )
    run_id = await _begins(first, "goal.g" if kind == "goal" else "t", sent)
    await first.shutdown()
    second = await server()
    try:
        ended = await _over(second, run_id)
        if kind == "plain":
            assert ended.status == RunStatus.FAILED and "worker shutdown" in ended.error
        else:
            assert (ended.status, ended.result_preview) == (RunStatus.COMPLETED, "all sent"), ended.error
            attempts = await second.list_attempts(run_id)
            assert [item.status.value for item in attempts] == ["interrupted", "completed"]
        assert sent == ["ada"]
    finally:
        await second.shutdown()


@pytest.mark.asyncio
async def test_a_cancel_of_a_goals_run_still_cancels_it():
    sent = []
    agent = await _agent([call("c1", tool="send", to="ada")], "never", tools=_sends(sent))
    _model(agent, None, 30)
    manager = BackgroundAgentManager(task_store="in_memory")
    await manager.register_agent("steward", agent)
    await manager.goals.create("g", outcome="o")
    await manager.start()
    try:
        run_id = await _begins(manager, "goal.g", sent)
        await manager.cancel_run(run_id)
        assert (await _over(manager, run_id)).status == RunStatus.CANCELLED

        async def closed():
            return (await agent.get_run(run_id))["status"] == "cancelled"

        await _seen(closed)
        with pytest.raises(ValueError, match="cancelled"):
            await agent.resume(run_id)
    finally:
        await manager.shutdown()


# --- a client, after a stop or beside another run -----------------------------------


@pytest.mark.asyncio
@pytest.mark.parametrize("how", ["the goal", "the agent", "the run", None])
async def test_a_run_past_its_deadline_does_nothing_after_a_stop(how):
    sent = []
    agent = await _agent(
        [call("c1", tool="send", to="ada")], [call("c2", tool="send", to="ben")], "done", tools=_sends(sent)
    )
    _model(agent, None, 30)
    manager = BackgroundAgentManager(task_store="in_memory")
    await manager.register_agent("steward", agent)
    await manager.goals.create("g", outcome="o", timeout_seconds=1)
    try:
        run = await manager.run_now("goal.g", wait=True, timeout_seconds=10)
        assert run.status == RunStatus.TIMEOUT
        if how is None:
            assert (await agent.resume(run.run_id))["status"] == "success"
            assert sent == ["ada", "ben"]
            return
        await {
            "the goal": lambda: manager.goals.stop("g"),
            "the agent": lambda: manager.stop_agent("steward"),
            "the run": lambda: manager.cancel_run(run.run_id),
        }[how]()
        with pytest.raises(ValueError, match="stopped|cancelled"):
            await agent.resume(run.run_id)
        assert sent == ["ada"]
    finally:
        await manager.shutdown()


@pytest.mark.asyncio
async def test_a_client_does_not_start_beside_the_next_run():
    agent = await _agent("one", "two")
    _model(agent, 5, 1.5)
    manager = BackgroundAgentManager(task_store="in_memory")
    await manager.register_agent("steward", agent)
    await manager.register_task(
        task_id="t", agent_id="steward", query="q", schedule={"type": "manual"}, overlap_policy="queue_next",
        timeout_seconds=1,
        retry_policy={"max_retries": 3, "retry_on": ["timeout"], "initial_delay_seconds": 3, "max_delay_seconds": 3},
    )
    await manager.start()
    try:
        first = await manager.run_now("t")

        async def waits():
            run = await manager.get_run(first.run_id)
            return run.attempt == 1 and run.status == RunStatus.QUEUED

        await _seen(waits)
        second = await manager.run_now("t")

        async def at_work():
            return (await manager.get_run(second.run_id)).status == RunStatus.RUNNING

        await _seen(at_work)
        with pytest.raises(ValueError, match="waits for its turn"):
            await agent.resume(first.run_id)
    finally:
        await manager.shutdown()


# --- who may say what happened, and when the questions end --------------------------


def test_only_somebody_who_may_approve_says_what_came_of_a_lost_call():
    who = {
        "ada": Identity("ada", can_set_goals=True), "ben": Identity("ben", can_approve=True),
        "sue": Identity("sue", staff=True), "mia": Identity("mia", can_set_goals=True, can_approve=True),
        "boss": Identity("boss", staff=True, can_approve=True),
    }
    server = OmniServe(
        asyncio.run(_agent()), OmniServeConfig(background_agent_id="steward", background_task_store="in_memory"),
        identify=lambda request: who[request.headers["X"]],
    )
    with TestClient(server.app) as client:
        def post(path, body, name):
            return client.post(path, json=body, headers={"X": name}).status_code

        for name in ("ada", "mia"):
            assert post("/goals", {"goal_id": f"of-{name}", "outcome": "o"}, name) in {200, 201}
        answer = {"call_id": "none", "happened": False}
        unknown_call = post("/goals/of-ada/lost", answer, "boss")
        assert unknown_call == 404
        assert post("/goals/of-ada/lost", answer, "sue") == 403, "staff who may not approve"
        assert post("/goals/of-ada/lost", answer, "ada") == 403, "nor whoever set it, unless they may"
        assert post("/goals/of-mia/lost", answer, "mia") == unknown_call
        detail = client.post("/goals/of-ada/lost", json=answer, headers={"X": "ben"}).json()["detail"]
        assert "of-ada" in detail, "another person's goal reads as one that isn't there"


@pytest.mark.asyncio
@pytest.mark.parametrize("settled_by", ["a yes", "a no", "a check"])
async def test_ask_always_stops_once_somebody_has_answered_about_the_lost_call(settled_by):
    def check(to: str):
        return True if to == ADA["to"] else None

    others = [{"to": "plumber", "body": "The tap drips"}, {"to": "bank", "body": "New card, please"}]
    asked = others if settled_by == "a check" else [ADA, *others]
    answers = {"a yes": ["yes"], "a no": ["no"], "a check": []}[settled_by]
    sent, questions = await _talk(
        [ADA], asked, answers, uncertain_repeat="ask_always", **({"check": check} if settled_by == "a check" else {})
    )
    assert len(questions) == len(answers)
    assert [item["to"] for item in sent if item != ADA] == ["plumber", "bank"]


# --- one program, many event loops --------------------------------------------------


def test_each_loop_that_ended_leaves_no_connection():
    url = os.environ.get("OMNICOREAGENT_TEST_REDIS_URL")
    if not url:
        pytest.skip("requires OMNICOREAGENT_TEST_REDIS_URL")
    from omnicoreagent.core.memory_store.redis_memory import RedisMemoryStore

    store = RedisMemoryStore(redis_url=url)
    for _ in range(5):
        asyncio.run(store.get_messages("nobody", "a"))
    assert len(store._connection_manager._clients) == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("when", ["before its agent began", "between two calls"])
async def test_a_worker_that_lost_its_run_does_nothing_more(when, monkeypatch):
    """It stalled for longer than its lease, another worker ended the run, and
    it began its agent all the same: two paid for one goal, side by side."""
    sent = []
    agent = await _agent(
        [call("c1", tool="send", to="ada")], [call("c2", tool="send", to="ben")], "done", tools=_sends(sent)
    )
    manager = BackgroundAgentManager(task_store="in_memory", lease_seconds=60)
    await manager.register_agent("steward", agent)
    await manager.register_task(task_id="t", agent_id="steward", query="q", schedule={"type": "manual"})
    supervisor, store = manager._supervisor, manager.task_store

    async def somebody_took_it(run_id):
        store._runs[run_id] = store._runs[run_id].model_copy(update={"lease_token": "another"})

    if when == "before its agent began":
        work_for = supervisor.work_for

        async def slowly(run, *args):
            found = await work_for(run, *args)
            await somebody_took_it(run.run_id)
            return found

        monkeypatch.setattr(supervisor, "work_for", slowly)
    else:
        real, asked = agent.llm_connection.llm_call, []

        async def llm_call(*args, **kwargs):
            asked.append(True)
            if len(asked) == 2:
                (run,) = await manager.list_runs()
                await somebody_took_it(run.run_id)
            return await real(*args, **kwargs)

        agent.llm_connection.llm_call = llm_call
    await manager.start()
    try:
        await manager.run_now("t")
        await asyncio.sleep(1)
        assert sent == ([] if when == "before its agent began" else ["ada"])
    finally:
        await manager.shutdown()


@pytest.mark.asyncio
async def test_an_agent_that_runs_for_months_keeps_no_run_for_good(monkeypatch, tmp_path):
    from omnicoreagent.background import event_log
    from omnicoreagent.core.workspace.manager import Workspace

    monkeypatch.setattr(event_log, "ENDED_RUNS_KEPT", 3)
    agent = await _agent()

    async def llm_call(*args, **kwargs):
        return "done"

    agent.llm_connection.llm_call = llm_call
    manager = BackgroundAgentManager(
        task_store="in_memory", workspace=Workspace.from_config(workspace_dir=tmp_path).ensure()
    )
    await manager.register_agent("steward", agent)
    await manager.register_task(task_id="t", agent_id="steward", query="q", schedule={"type": "manual"})
    await manager.goals.create("g", outcome="o")
    try:
        runs = [await manager.run_now("t", wait=True, timeout_seconds=10) for _ in range(6)]
        log = manager._event_log
        assert set(log.local_events) == {run.run_id for run in runs[-3:]} == set(log.event_sequences)
        # An older one is read from its file, and reads the same.
        first, last = [
            [event["event"] for event in await manager.get_run_events(run.run_id)] for run in (runs[0], runs[-1])
        ]
        assert first == last and first[-1] == "background_run_completed"
        gone = await manager.run_now("goal.g", wait=True, timeout_seconds=10)
        await manager.goals.delete("g")
        assert gone.run_id not in log.local_events
    finally:
        await manager.shutdown()


# --- the second review, later the same day ------------------------------------------


@pytest.mark.asyncio
async def test_one_error_in_a_stops_bookkeeping_does_not_end_the_worker():
    """The cancellation came out of the run and ended the worker's loop: nothing
    ran in that process again."""
    sent = []
    agent = await _agent([call("c1", tool="send", to="ada")], "never", "two is done", tools=_sends(sent))
    _model(agent, None, 30)
    manager = BackgroundAgentManager(task_store="in_memory", lease_seconds=2)
    await manager.register_agent("steward", agent)
    await manager.goals.create("one", outcome="o")
    await manager.start()
    real, left = manager.task_store.update_attempt, [1]

    async def fails_once(*args, **kwargs):
        if left:
            left.pop()
            raise ConnectionError("server closed the connection")
        return await real(*args, **kwargs)

    try:
        await _begins(manager, "goal.one", sent)
        manager.task_store.update_attempt = fails_once
        await manager.goals.stop("one", wait_seconds=1)
        await manager.goals.create("two", outcome="p")

        async def ran():
            return any(item.status == RunStatus.COMPLETED for item in await manager.list_runs(task_id="goal.two"))

        await _seen(ran)
        assert not left
    finally:
        await manager.shutdown()


@pytest.mark.asyncio
@pytest.mark.parametrize("kind", ["goal", "remembers"])
async def test_a_deploy_before_the_first_step_leaves_the_run_in_the_queue(kind, tmp_path):
    """While its tool servers connect, say. Three such deploys paused the goal."""
    store = {"backend": "sql", "url": f"sqlite:///{tmp_path / 'tasks.db'}"}
    agent = await _agent("done")

    async def server(slow):
        manager = BackgroundAgentManager(task_store=store)
        await manager.register_agent("steward", agent, replace=True)
        real, reached = manager._supervisor.work_for, asyncio.Event()

        async def work_for(*args, **kwargs):
            reached.set()
            await asyncio.sleep(30 if slow else 0)
            return await real(*args, **kwargs)

        manager._supervisor.work_for = work_for
        await manager.start()
        return manager, reached

    task_id = "goal.g" if kind == "goal" else "t"
    for turn in range(3):
        manager, reached = await server(slow=True)
        if turn == 0 and kind == "goal":
            await manager.goals.create("g", outcome="o", check_every="1d")
        elif turn == 0:
            await manager.register_task(
                task_id="t", agent_id="steward", query="q", schedule={"type": "manual"}, remember_between_runs=True
            )
            await manager.run_now("t")
        await asyncio.wait_for(reached.wait(), 10)
        await manager.shutdown()
    last, _ = await server(slow=False)
    try:
        (run,) = await last.list_runs(task_id=task_id)
        assert (await _over(last, run.run_id)).status == RunStatus.COMPLETED
        assert len(await last.list_runs(task_id=task_id)) == 1
    finally:
        await last.shutdown()


@pytest.mark.asyncio
async def test_a_deploy_just_after_a_persons_yes_keeps_the_yes(tmp_path):
    from omnicoreagent.background import waiting
    from omnicoreagent.governance import PolicyEffect, PolicyRule, build_default_policy

    sent, store = [], {"backend": "sql", "url": f"sqlite:///{tmp_path / 'tasks.db'}"}
    policy = build_default_policy("permissive-dev")
    policy.rules.ask.insert(
        0, PolicyRule(rule_id="ask", effect=PolicyEffect.ASK, capability="tool.local.call", target={"tool_name": "send"})
    )
    agent = await _agent(
        [call("c1", tool="send", to="ada")], "all sent", tools=_sends(sent),
        governance_config={"enabled": True, "policy": policy},
    )
    first = BackgroundAgentManager(task_store=store)
    await first.register_agent("steward", agent)
    await first.goals.create("g", outcome="o", check_every="1d")
    run = await first.run_now("goal.g", wait=True, timeout_seconds=10)
    assert run.status == RunStatus.AWAITING_APPROVAL
    reached = asyncio.Event()

    async def connects(*args, **kwargs):
        reached.set()
        await asyncio.sleep(30)

    first._supervisor.work_for = connects
    was, waiting.CHECK_EVERY_SECONDS, grace, waiting.GRACE_SECONDS = (
        waiting.CHECK_EVERY_SECONDS, 0.05, waiting.GRACE_SECONDS, 0.05,
    )
    try:
        await first.start()
        (approval,) = (await agent.get_run(run.run_id))["approvals"]
        await agent.resolve_approval(run.run_id, approval["approval_id"], decision="approve", approver="boss")
        await asyncio.wait_for(reached.wait(), 10)
        await first.shutdown()
        second = BackgroundAgentManager(task_store=store)
        await second.register_agent("steward", agent, replace=True)
        await second.start()
        try:
            ended = await _over(second, run.run_id)
            assert (ended.status, ended.result_preview) == (RunStatus.COMPLETED, "all sent"), ended.error
            assert sent == ["ada"]
        finally:
            await second.shutdown()
    finally:
        waiting.CHECK_EVERY_SECONDS, waiting.GRACE_SECONDS = was, grace


@pytest.mark.asyncio
async def test_what_a_check_found_done_is_not_done_again_after_the_run_failed():
    did, tools = [], ToolRegistry()

    async def pay(to: str) -> dict:
        """Pays."""
        did.append(to)
        if len(did) == 1:
            await asyncio.sleep(30)
        return {}

    tools.register_tool("pay", check=lambda to: to in did)(pay)
    asks = [[call(f"c{n}", tool="pay", to="ada")] for n in range(3)]
    agent = await _agent(*asks[:2], asks[2], "done", tools=tools)
    agent.agent.tool_call_timeout = 0.2
    _model(agent, None, None, RuntimeError("503"))
    manager = BackgroundAgentManager(task_store="in_memory")
    await manager.register_agent("steward", agent)
    await manager.register_task(
        task_id="t", agent_id="steward", query="pay", schedule={"type": "manual"}, remember_between_runs=True
    )
    try:
        assert (await manager.run_now("t", wait=True, timeout_seconds=15)).status == RunStatus.FAILED
        assert (await manager.run_now("t", wait=True, timeout_seconds=15)).status == RunStatus.COMPLETED
        assert did == ["ada"]
        assert "it did happen. Do not do it again" in str(agent.llm_connection.calls)
    finally:
        await manager.shutdown()


@pytest.mark.asyncio
@pytest.mark.parametrize("how", ["stop", "cancel"])
async def test_a_stop_after_a_deploy_says_what_nobody_knows(how, tmp_path):
    sent, store = [], {"backend": "sql", "url": f"sqlite:///{tmp_path / 'tasks.db'}"}
    agent = await _agent([call("c1", tool="send", to="ben")], "done", tools=_sends(sent, seconds=30))
    first = BackgroundAgentManager(task_store=store)
    await first.register_agent("steward", agent)
    await first.goals.create("g", outcome="o", check_every="1d")
    await first.start()
    run_id = await _begins(first, "goal.g", sent)
    await first.shutdown()
    second = BackgroundAgentManager(task_store=store)
    await second.register_agent("steward", agent, replace=True)
    try:
        await (second.goals.stop("g") if how == "stop" else second.cancel_run(run_id))
        (lost,) = (await second.goals.get("g")).lost
        assert (lost["tool_name"], lost["arguments"]) == ("send", {"to": "ben"})
    finally:
        await second.shutdown()


@pytest.mark.asyncio
async def test_a_server_without_the_runs_record_does_not_start_it_over(tmp_path):
    """Its memory was a file in the old container: the email went out again."""
    sent, store = [], {"backend": "sql", "url": f"sqlite:///{tmp_path / 'tasks.db'}"}
    managers = []
    for _ in range(2):
        agent = await _agent([call("c1", tool="send", to="ada")], "all sent", tools=_sends(sent))
        _model(agent, None, 30)
        manager = BackgroundAgentManager(task_store=store)
        await manager.register_agent("steward", agent, replace=True)
        managers.append(manager)
    first, second = managers
    await first.goals.create("g", outcome="o", check_every="1d")
    await first.start()
    run_id = await _begins(first, "goal.g", sent)
    await first.shutdown()
    await second.start()
    try:
        ended = await _over(second, run_id)
        assert ended.status == RunStatus.FAILED and "the same one for every server" in ended.error
        assert sent == ["ada"]
    finally:
        await second.shutdown()


@pytest.mark.asyncio
@pytest.mark.parametrize("fails_for", ["a moment", "good"])
async def test_a_query_that_fails_once_does_not_end_a_run(fails_for, monkeypatch):
    from omnicoreagent.background import transitions

    monkeypatch.setattr(transitions, "REFRESH_TRIES_FOR", 0.5)
    sent = []
    agent = await _agent([call("c1", tool="send", to="ada")], "all sent", tools=_sends(sent))
    _model(agent, None, 2.5)
    manager = BackgroundAgentManager(task_store="in_memory", lease_seconds=3)
    await manager.register_agent("steward", agent)
    await manager.register_task(task_id="t", agent_id="steward", query="q", schedule={"type": "manual"})
    real, failed = manager.task_store.refresh_lease, []

    async def refresh_lease(*args, **kwargs):
        if sent and (not failed or fails_for == "good" and len(failed) < 9):
            failed.append(1)
            raise ConnectionError("server closed the connection unexpectedly")
        return await real(*args, **kwargs)

    manager.task_store.refresh_lease = refresh_lease
    await manager.start()
    try:
        run = await manager.run_now("t")
        ended = await _over(manager, run.run_id)
        assert ended.status == RunStatus.COMPLETED, ended.error
        assert failed and sent == ["ada"]
    finally:
        await manager.shutdown()


@pytest.mark.asyncio
@pytest.mark.parametrize("how", ["the goal", "the agent", "the run"])
async def test_a_stop_reaches_a_client_that_goes_on_after_the_deadline(how):
    sent = []
    agent = await _agent(
        [call("c1", tool="send", to="ada")], [call("c2", tool="send", to="ben")], [call("c3", tool="send", to="cy")],
        "done", tools=_sends(sent),
    )
    _model(agent, None, 30, None, 1)
    manager = BackgroundAgentManager(task_store="in_memory")
    await manager.register_agent("steward", agent)
    await manager.goals.create("g", outcome="o", timeout_seconds=1)
    try:
        run = await manager.run_now("goal.g", wait=True, timeout_seconds=10)
        assert run.status == RunStatus.TIMEOUT
        client = asyncio.create_task(agent.resume(run.run_id))

        async def goes_on():
            return sent == ["ada", "ben"]

        await _seen(goes_on)
        await {
            "the goal": lambda: manager.goals.stop("g"),
            "the agent": lambda: manager.stop_agent("steward"),
            "the run": lambda: manager.cancel_run(run.run_id),
        }[how]()
        with pytest.raises((ValueError, asyncio.CancelledError)):
            await asyncio.wait_for(client, 10)
        assert sent == ["ada", "ben"]
    finally:
        await manager.shutdown()


@pytest.mark.asyncio
async def test_a_check_that_never_comes_back_holds_one_thread(monkeypatch):
    """Two threads of Python's shared pool a run: after a few runs the SQL store
    and every plain tool in the process waited for good."""
    import threading

    from omnicoreagent.background import goals

    monkeypatch.setattr(goals, "CHECK_SECONDS", 0.1)
    comes_back, asked = threading.Event(), []

    def hangs():
        asked.append(1)
        comes_back.wait()
        return True

    agent = await _agent(*["later"] * 6)
    manager = BackgroundAgentManager(task_store="in_memory")
    await manager.register_agent("steward", agent)
    manager.goals.check(hangs, name="is_up")
    await manager.goals.create("g", outcome="o", results=[{"text": "up", "check": "is_up"}])
    try:
        for _ in range(4):
            await manager.run_now("goal.g", wait=True, timeout_seconds=10)
        assert len(asked) == 1
        assert [thread.name for thread in threading.enumerate()].count("hangs") == 1
        comes_back.set()
        await asyncio.sleep(0.05)
        assert (await manager.goals.check_now("g")).status == GoalStatus.MET, "it is asked again once it is back"
    finally:
        comes_back.set()
        await manager.shutdown()


@pytest.mark.asyncio
async def test_the_note_shows_names_as_they_are_written():
    sent = []
    agent = await _agent([call("c1", tool="send", to="Adébáyọ̀")], "one", "two", tools=_sends(sent))
    manager = BackgroundAgentManager(task_store="in_memory")
    await manager.register_agent("steward", agent)
    await manager.goals.create("g", outcome="o")
    try:
        for _ in range(2):
            await manager.run_now("goal.g", wait=True, timeout_seconds=10)
        note_ = str(agent.llm_connection.calls[-1])
        assert 'send {"to": "Adébáyọ̀"}' in note_
    finally:
        await manager.shutdown()


# --- the third review, later still --------------------------------------------------


def _asks_before_sending():
    from omnicoreagent.governance import PolicyEffect, PolicyRule, build_default_policy

    policy = build_default_policy("permissive-dev")
    policy.rules.ask.insert(
        0, PolicyRule(rule_id="ask", effect=PolicyEffect.ASK, capability="tool.local.call", target={"tool_name": "send"})
    )
    return {"governance_config": {"enabled": True, "policy": policy}}


def _pays_and_sends(did):
    tools = _sends(did)

    @tools.register_tool("pay")
    async def pay(to: str) -> dict:
        """Pays."""
        did.append(f"paid {to}")
        return {}

    return tools


@pytest.fixture
def looks_soon(monkeypatch):
    from omnicoreagent.background import waiting

    monkeypatch.setattr(waiting, "CHECK_EVERY_SECONDS", 0.05)
    monkeypatch.setattr(waiting, "GRACE_SECONDS", 0.05)


@pytest.mark.asyncio
@pytest.mark.parametrize("shut_down", ["before the agent", "while it connects"])
async def test_an_app_can_finish_a_run_that_a_deploy_put_back(shut_down, tmp_path, looks_soon):
    """The run had lost its mark, "it waited for a person", so no worker looked
    whether the app had finished it, and Ada was paid a second time."""
    did, store = [], {"backend": "sql", "url": f"sqlite:///{tmp_path / 'tasks.db'}"}
    agent = await _agent(
        [call("c1", tool="pay", to="ada")], [call("c2", tool="send", to="ada")], "done",
        [call("c3", tool="pay", to="ada")], "done", tools=_pays_and_sends(did), **_asks_before_sending(),
    )
    first = BackgroundAgentManager(task_store=store)
    await first.register_agent("steward", agent)
    await first.goals.create("g", outcome="o", check_every="1d")
    run = await first.run_now("goal.g", wait=True, timeout_seconds=10)
    (approval,) = (await agent.get_run(run.run_id))["approvals"]
    await agent.resolve_approval(run.run_id, approval["approval_id"], decision="approve", approver="boss")
    reached = asyncio.Event()

    async def takes_long(*args, **kwargs):
        reached.set()
        await asyncio.sleep(30)

    if shut_down == "before the agent":
        first._supervisor.work_for = takes_long
    else:
        connect, agent.connect_mcp_servers, agent.mcp_tools = agent.connect_mcp_servers, takes_long, [{"name": "slow"}]
    await first.start()
    await asyncio.wait_for(reached.wait(), 10)
    await first.shutdown()
    if shut_down != "before the agent":
        agent.connect_mcp_servers, agent.mcp_tools = connect, []
    second = BackgroundAgentManager(task_store=store)
    await second.register_agent("steward", agent, replace=True)
    try:
        assert (await second.get_run(run.run_id)).status == RunStatus.QUEUED
        assert (await agent.resume(run.run_id))["status"] == "success"
        await second.start()
        assert (await _over(second, run.run_id)).status == RunStatus.COMPLETED
        await asyncio.sleep(0.3)
        assert did == ["paid ada", "ada"]
    finally:
        await second.shutdown()


@pytest.mark.asyncio
async def test_a_deploy_while_the_tool_servers_start_costs_nothing(tmp_path):
    """Its agent had been called, and nothing of the run was saved yet. Three
    such deploys paused the goal."""
    store = {"backend": "sql", "url": f"sqlite:///{tmp_path / 'tasks.db'}"}
    agent = await _agent("done")
    connect, reached = agent.connect_mcp_servers, asyncio.Event()

    async def takes_long(*args, **kwargs):
        reached.set()
        await asyncio.sleep(30)

    agent.connect_mcp_servers, agent.mcp_tools = takes_long, [{"name": "slow"}]
    for turn in range(3):
        manager = BackgroundAgentManager(task_store=store)
        await manager.register_agent("steward", agent, replace=True)
        if turn == 0:
            await manager.goals.create("g", outcome="o", check_every="1d")
        reached.clear()
        await manager.start()
        await asyncio.wait_for(reached.wait(), 10)
        await manager.shutdown()
    agent.connect_mcp_servers, agent.mcp_tools = connect, []
    last = BackgroundAgentManager(task_store=store)
    await last.register_agent("steward", agent, replace=True)
    await last.start()
    try:
        (run,) = await last.list_runs(task_id="goal.g")
        assert (await _over(last, run.run_id)).status == RunStatus.COMPLETED
        assert (await last.goals.get("g")).status == GoalStatus.ACTIVE
    finally:
        await last.shutdown()


@pytest.mark.asyncio
@pytest.mark.parametrize("kind", ["goal", "plain"])
async def test_a_cancellation_from_inside_the_agent_is_a_failure(kind):
    """It was taken for a shutdown and queued again at once: 137 tries in nine
    seconds, and no other run got its turn."""
    agent, calls = await _agent("never"), []

    async def llm_call(*args, **kwargs):
        calls.append(1)
        raise asyncio.CancelledError

    agent.llm_connection.llm_call = llm_call
    manager = BackgroundAgentManager(task_store="in_memory")
    await manager.register_agent("steward", agent)
    await manager.register_agent("other", await _agent("fine", name="other"))
    if kind == "goal":
        await manager.goals.create("g", agent_id="steward", outcome="o", check_every="1d")
    else:
        await manager.register_task(task_id="goal.g", agent_id="steward", query="q", schedule={"type": "manual"})
    await manager.register_task(task_id="o", agent_id="other", query="q", schedule={"type": "manual"})
    await manager.start()
    try:
        await manager.run_now("goal.g")
        run = (await manager.list_runs(task_id="goal.g"))[0]
        ended = await _over(manager, run.run_id)
        assert ended.status == RunStatus.FAILED and "from inside" in ended.error
        other = await manager.run_now("o")
        assert (await _over(manager, other.run_id)).status == RunStatus.COMPLETED
        assert len(calls) == 1
    finally:
        await manager.shutdown()


@pytest.mark.asyncio
@pytest.mark.parametrize("after", ["a deploy, with retries", "an answer"])
async def test_another_memory_never_starts_a_run_over(after, tmp_path, looks_soon):
    did, store = [], {"backend": "sql", "url": f"sqlite:///{tmp_path / 'tasks.db'}"}
    managers, agents = [], []
    for _ in range(2):
        agent = await _agent(
            [call("c1", tool="pay", to="ada")], [call("c2", tool="send", to="ada")], "done",
            tools=_pays_and_sends(did), **(_asks_before_sending() if after == "an answer" else {}),
        )
        if after != "an answer":
            _model(agent, None, 30)
        manager = BackgroundAgentManager(task_store=store)
        await manager.register_agent("steward", agent, replace=True)
        managers.append(manager), agents.append(agent)
    first, second = managers
    await first.register_task(
        task_id="t", agent_id="steward", query="q", schedule={"type": "manual"}, remember_between_runs=True,
        retry_policy={"max_retries": 2, "retry_on": ["exception"], "initial_delay_seconds": 0},
    )
    if after == "an answer":
        run_id = (await first.run_now("t", wait=True, timeout_seconds=10)).run_id
        (approval,) = (await agents[0].get_run(run_id))["approvals"]
        await agents[0].resolve_approval(run_id, approval["approval_id"], decision="approve", approver="boss")
        await first.resume_run(run_id)
    else:
        await first.start()
        run_id = await _begins(first, "t", did)
    await first.shutdown()
    await second.start()
    try:
        ended = await _over(second, run_id)
        assert ended.status == RunStatus.FAILED and "the same one for every server" in ended.error
        assert did == ["paid ada"]
    finally:
        await second.shutdown()


@pytest.mark.asyncio
async def test_a_lost_call_is_shown_as_the_person_changed_it():
    sent = []
    agent = await _agent(
        [call("c1", tool="send", to="ben")], "done", "two", tools=_sends(sent, seconds=30), **_asks_before_sending()
    )
    agent.agent.tool_call_timeout = 0.2
    manager = BackgroundAgentManager(task_store="in_memory")
    await manager.register_agent("steward", agent)
    await manager.goals.create("g", outcome="o")
    try:
        run = await manager.run_now("goal.g", wait=True, timeout_seconds=10)
        (approval,) = (await agent.get_run(run.run_id))["approvals"]
        await agent.resolve_approval(
            run.run_id, approval["approval_id"], decision="approve", approver="boss", arguments={"to": "ada"}
        )
        await manager.resume_run(run.run_id)
        await manager.run_until_terminal(run.run_id, timeout_seconds=10)
        assert sent == ["ada"]
        (lost,) = (await manager.goals.get("g")).lost
        assert lost["arguments"] == {"to": "ada"}
        await manager.run_now("goal.g", wait=True, timeout_seconds=10)
        assert 'send {"to": "ada"}: nobody knows' in str(agent.llm_connection.calls[-1])
    finally:
        await manager.shutdown()


@pytest.mark.asyncio
@pytest.mark.parametrize("said_again", [False, True])
async def test_a_later_note_does_not_hide_one_that_was_not_saved(said_again):
    """An hour with faults: "did 1" was lost to a dropped connection, "did 2" was
    saved, and the next run was told of neither 1 nor that it had been done."""
    sent = []
    first = [call("n1", tool="note_progress", text="ada has it")]
    agent = await _agent(
        [call("c1", tool="send", to="ada")], first, *([first] if said_again else []),
        [call("c2", tool="send", to="ben")], [call("n2", tool="note_progress", text="ben has it")],
        "one", "two", tools=_sends(sent),
    )
    manager = BackgroundAgentManager(task_store="in_memory")
    await manager.register_agent("steward", agent)
    await manager.goals.create("g", outcome="o")
    save, down = manager.goals.note_progress, [1]

    async def note_progress(*args, **kwargs):
        if down:
            down.pop()
            raise ConnectionError("Connection closed by server.")
        return await save(*args, **kwargs)

    manager.goals.note_progress = note_progress
    try:
        for _ in range(2):
            await manager.run_now("goal.g", wait=True, timeout_seconds=10)
        assert sent == ["ada", "ben"] and not down
        told = [str(item) for item in agent.llm_connection.calls[-1] if "Wake-up note" in str(item)][-1]
        assert ('send {"to": "ada"}, at' in told) is not said_again
        assert 'send {"to": "ben"}, at' not in told
    finally:
        await manager.shutdown()


# --- the fourth review --------------------------------------------------------------


@pytest.mark.asyncio
@pytest.mark.parametrize("then", ["the app finishes it", "another memory takes it"])
async def test_a_deadline_before_the_first_step_keeps_what_the_run_waited_for(then, tmp_path, looks_soon):
    """Its tool servers took longer to start than the task's deadline. The run went
    back to the queue as if it had never paid, and it paid again."""
    did, store = [], {"backend": "sql", "url": f"sqlite:///{tmp_path / 'tasks.db'}"}

    async def server():
        agent = await _agent(
            [call("c1", tool="pay", to="ada")], [call("c2", tool="send", to="ada")], "done",
            tools=_pays_and_sends(did), **_asks_before_sending(),
        )
        # The shutdown below can come between "it retries" and "it is queued".
        manager = BackgroundAgentManager(task_store=store, lease_seconds=2)
        await manager.register_agent("steward", agent, replace=True)
        return agent, manager

    agent, first = await server()
    await first.register_task(
        task_id="t", agent_id="steward", query="q", schedule={"type": "manual"}, timeout_seconds=1,
        retry_policy={"max_retries": 2, "retry_on": ["timeout"], "initial_delay_seconds": 2, "max_delay_seconds": 2},
    )
    run_id = (await first.run_now("t", wait=True, timeout_seconds=10)).run_id
    (approval,) = (await agent.get_run(run_id))["approvals"]
    await agent.resolve_approval(run_id, approval["approval_id"], decision="approve", approver="boss")
    connect = agent.connect_mcp_servers

    async def takes_long(*args, **kwargs):
        await asyncio.sleep(30)

    agent.connect_mcp_servers, agent.mcp_tools = takes_long, [{"name": "slow"}]
    await first.start()

    async def timed_out():
        if then == "the app finishes it" and (await first.get_run(run_id)).status != RunStatus.QUEUED:
            return False
        return any(item.status.value == "timeout" for item in await first.list_attempts(run_id))

    await _seen(timed_out)
    await first.shutdown()
    agent.connect_mcp_servers, agent.mcp_tools = connect, []
    if then == "the app finishes it":
        assert (await agent.resume(run_id))["status"] == "success"
    _, second = await server()
    if then == "the app finishes it":
        await second.register_agent("steward", agent, replace=True)
    await second.start()
    try:
        ended = await _over(second, run_id)
        if then == "the app finishes it":
            assert ended.status == RunStatus.COMPLETED and did == ["paid ada", "ada"]
        else:
            assert "the same one for every server" in ended.error and did == ["paid ada"]
    finally:
        await second.shutdown()


@pytest.mark.asyncio
async def test_a_killed_run_that_acted_is_not_retried_with_another_memory(tmp_path):
    did, store = [], {"backend": "sql", "url": f"sqlite:///{tmp_path / 'tasks.db'}"}
    managers = []
    for _ in range(2):
        agent = await _agent([call("c1", tool="send", to="ada")], "done", tools=_sends(did))
        _model(agent, None, 30)
        manager = BackgroundAgentManager(task_store=store, lease_seconds=1)
        await manager.register_agent("steward", agent, replace=True)
        managers.append(manager)
    first, second = managers
    await first.register_task(
        task_id="t", agent_id="steward", query="q", schedule={"type": "manual"}, remember_between_runs=True,
        retry_policy={"max_retries": 2, "retry_on": ["exception"], "initial_delay_seconds": 0},
    )
    await first.start()
    run_id = await _begins(first, "t", did)
    marks = (await first.get_run(run_id)).metadata
    assert marks[HAS_RECORD_KEY]
    await first.shutdown()
    # As a kill leaves it, not a shutdown: running, under a lease that ran out.
    claimed = await second.task_store.claim_next_run("dead", 1)
    await second.task_store.transition_run(
        run_id, {RunStatus.CLAIMED}, RunStatus.RUNNING, {"metadata": marks}, "dead", claimed.lease_token
    )
    await asyncio.sleep(1.1)
    await second.start()
    try:
        ended = await _over(second, run_id)
        assert ended.status == RunStatus.FAILED and "the same one for every server" in ended.error
        assert did == ["ada"]
    finally:
        await second.shutdown()


@pytest.mark.asyncio
async def test_a_record_that_cannot_be_read_just_now_does_not_fail_the_run(tmp_path):
    sent = []
    agent = await _agent([call("c1", tool="send", to="ada")], "all sent", tools=_sends(sent))
    _model(agent, None, 30)
    store = {"backend": "sql", "url": f"sqlite:///{tmp_path / 'tasks.db'}"}
    first = BackgroundAgentManager(task_store=store, lease_seconds=1)
    await first.register_agent("steward", agent)
    await first.goals.create("g", outcome="o", check_every="1d")
    await first.start()
    run_id = await _begins(first, "goal.g", sent)
    await first.shutdown()
    second = BackgroundAgentManager(task_store=store, lease_seconds=1)
    await second.register_agent("steward", agent, replace=True)
    # As a killed worker leaves it: running, under a lease that ran out.
    claimed = await second.task_store.claim_next_run("dead", 1)
    await second.task_store.transition_run(
        run_id, {RunStatus.CLAIMED}, RunStatus.RUNNING, {}, "dead", claimed.lease_token
    )
    real, failed = agent.get_run, []

    async def get_run(run_id):
        if not failed:
            failed.append(1)
            raise ConnectionError("the memory store restarts")
        return await real(run_id)

    agent.get_run = get_run
    await asyncio.sleep(1.1)
    await second.start()
    try:
        ended = await _over(second, run_id)
        assert ended.status == RunStatus.COMPLETED, ended.error
        assert failed and sent == ["ada"]
    finally:
        await second.shutdown()


def test_two_saved_notes_in_a_row_hide_nothing():
    from omnicoreagent.background.between_runs import _not_noted

    def did(name):
        return {"provider": "local", "tool_name": name, "outcome": "success"}

    def noted(outcome):
        return {"provider": "goal", "tool_name": "note_progress", "outcome": outcome}

    saved, lost = noted("success"), noted("error")

    def left(*calls):
        return [item["tool_name"] for item in _not_noted(list(calls))]

    assert left(did("a"), lost, did("b"), saved, saved) == ["a"]
    assert left(did("a"), lost, lost, saved) == []
    assert left(did("a"), lost, saved, did("b"), saved) == []
    assert left(did("a"), lost, did("b"), lost, saved) == ["a"]
    assert left(did("a"), did("b"), lost) == ["a", "b"]
    assert left(did("a"), saved, did("b")) == ["b"]


# --- a goal that takes many wake-ups ------------------------------------------------


@pytest.mark.asyncio
async def test_an_agent_that_works_for_long_can_look_up_what_it_did_first():
    """One person a wake-up: after ten, the first ones were gone from its view with
    not a word about it, and it invited them again."""
    long = "wrote to {} about the docs, with the outline and the two open questions, and asked for an answer by Friday. " * 5
    agent = await _agent(
        *[[[call(f"n{n}", tool="note_progress", text=long.replace("{}", f"reader{n:02d}"))], "ok"][i] for n in range(12) for i in (0, 1)],
        [call("s1", tool="goal_status", notes="READER00 docs")], [call("s2", tool="goal_status", notes="nobody")],
        [call("s3", tool="goal_status", notes="reader1")], [call("s4", tool="goal_status")], "ok",
    )
    manager = BackgroundAgentManager(task_store="in_memory")
    await manager.register_agent("steward", agent)
    await manager.goals.create("g", outcome="all readers know")
    try:
        for _ in range(13):
            await manager.run_now("goal.g", wait=True, timeout_seconds=10)
        told = [str(item) for item in agent.llm_connection.calls[-1] if "Wake-up note" in str(item)][-1]
        assert "2 older notes not shown here" in told and "reader01" not in told and "reader02" in told
        (run, *_) = sorted(
            [run for run in await manager.list_runs(task_id="goal.g") if run.status == RunStatus.COMPLETED],
            key=lambda run: run.queued_at, reverse=True,
        )
        record = await agent.get_run(run.run_id)
        answers = [
            str(message.get("content")) for message in record["context"]["messages"] if message.get("role") == "tool"
        ][-4:]
        assert "reader00" in answers[0] and '"notes_found": 1' in answers[0]
        assert '"notes_found": 0' in answers[1]
        assert '"notes_found": 2' in answers[2] and "reader11" in answers[2]
        assert "notes_found" not in answers[3]
    finally:
        await manager.shutdown()


@pytest.mark.asyncio
async def test_short_notes_are_all_shown():
    agent = await _agent("ok")
    manager = BackgroundAgentManager(task_store="in_memory")
    await manager.register_agent("steward", agent)
    await manager.goals.create("g", outcome="all readers know")
    for n in range(40):
        await manager.goals.note_progress("g", f"invited reader{n:02d}@example.com")
    try:
        await manager.run_now("goal.g", wait=True, timeout_seconds=10)
        told = str(agent.llm_connection.calls[-1])
        assert "reader00@" in told and "reader39@" in told and "not shown" not in told
    finally:
        await manager.shutdown()
