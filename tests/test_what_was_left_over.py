"""What several reviews had found and nobody had fixed yet (2026-12-30).

A client's try that failed used up a run's other tries. A worker that died just
after its agent finished, or asked, failed the run. A tool that failed politely
never paused anything. A no held for a goal's whole life with no way back. And
a goal that somebody stopped and then deleted was set again by the agent.
"""

from __future__ import annotations

import asyncio
import os

import pytest

from omnicoreagent.background import (
    BackgroundAgentManager,
    GoalNotFoundError,
    GoalStatus,
    NotYourGoalError,
    OverlapPolicy,
    RunStatus,
)
from omnicoreagent.core.tools.local_tools_registry import ToolRegistry
from test_a_client_and_a_worker import _emails_then_ships, _soon, _waits_for_its_retry  # noqa: F401
from test_agent_wakeups import _creator, sets
from test_goals import _agent, _client, _look_often, _setup, _shown, note  # noqa: F401
from test_goals_never_stick import _seen
from test_the_same_call_in_other_words import ADA, AGAIN, BEN, CY, _talk
from test_uncertain_repeat_asks import call

RETRY = {"max_retries": 2, "retry_on": ["timeout", "exception"], "initial_delay_seconds": 0, "max_delay_seconds": 0}


async def _over(manager, run_id):
    async def over():
        run = await manager.get_run(run_id)
        return run.status in {RunStatus.COMPLETED, RunStatus.FAILED, RunStatus.TIMEOUT} and run

    return await _seen(over)


def _fails(agent, *how):
    """The next model calls fail (an error) or hang (seconds)."""
    real, how = agent.llm_connection.llm_call, list(how)

    async def llm_call(*args, **kwargs):
        if how:
            next_one = how.pop(0)
            if isinstance(next_one, Exception):
                raise next_one
            await asyncio.sleep(next_one)
        return await real(*args, **kwargs)

    agent.llm_connection.llm_call = llm_call


# --- a client's try that fails ----------------------------------------------


@pytest.mark.asyncio
@pytest.mark.parametrize("knows_the_manager", [True, False])
async def test_a_clients_model_error_leaves_the_runs_retry(knows_the_manager):
    """0.8.2 made the retry and finished; the run ended there instead."""
    agent = await _agent("all done", "again")
    manager = BackgroundAgentManager(task_store="in_memory")
    await manager.register_agent("steward", agent)
    if not knows_the_manager:
        agent._resume_in_background = None
    await manager.register_task(
        task_id="t", agent_id="steward", query="q", schedule={"type": "manual"}, timeout_seconds=1,
        retry_policy={**RETRY, "initial_delay_seconds": 2, "max_delay_seconds": 2},
    )
    _fails(agent, 5, RuntimeError("503 from the model"))
    await manager.start()
    try:
        run = await manager.run_now("t")

        async def waits():
            now = await manager.get_run(run.run_id)
            return now.status == RunStatus.QUEUED and now.attempt == 1

        await _seen(waits)
        assert (await agent.resume(run.run_id))["status"] == "error"
        assert (await agent.get_run(run.run_id))["status"] == "failed"
        ended = await _over(manager, run.run_id)
        assert (ended.status, ended.result_preview) == (RunStatus.COMPLETED, "all done"), ended.error
    finally:
        await manager.shutdown()


@pytest.mark.asyncio
@pytest.mark.parametrize("tries", [2, 0])
async def test_a_clients_own_deadline_after_a_yes_leaves_the_tries_there_are(tries):
    agent, manager, run_id, did = await _emails_then_ships(
        timeout_seconds=1, start=False, retry_policy={**RETRY, "max_retries": tries}
    )
    _fails(agent, 5)
    try:
        with pytest.raises(TimeoutError):
            await agent.resume(run_id)
        assert (await manager.get_run(run_id)).status == (RunStatus.QUEUED if tries else RunStatus.TIMEOUT)
        await manager.start()
        ended = await _over(manager, run_id)
        assert ended.status == (RunStatus.COMPLETED if tries else RunStatus.TIMEOUT)
        assert did == ["email", "ship 1"], "it goes on, and repeats nothing"
    finally:
        await manager.shutdown()


@pytest.mark.asyncio
async def test_a_client_that_keeps_failing_uses_up_the_tries():
    agent, manager, run_id, did = await _emails_then_ships(
        timeout_seconds=1, start=False, retry_policy={**RETRY, "max_retries": 1}
    )
    _fails(agent, 5, 5, 5)
    try:
        # The policy allows one more try, whoever makes it.
        for expected in (RunStatus.QUEUED, RunStatus.TIMEOUT):
            with pytest.raises(TimeoutError):
                await agent.resume(run_id)
            assert (await manager.get_run(run_id)).status == expected
        await manager.start()
        assert (await _over(manager, run_id)).status == RunStatus.TIMEOUT
        assert did == ["email", "ship 1"]
    finally:
        await manager.shutdown()


@pytest.mark.asyncio
async def test_a_client_that_fails_after_an_effect_is_not_started_over():
    """Its email went out, so a try from the first step would send it again."""
    agent, manager, run_id, did = await _emails_then_ships(start=False, retry_policy=RETRY)
    _fails(agent, RuntimeError("503 from the model"))
    try:
        assert (await agent.resume(run_id))["status"] == "error"
        ended = await manager.get_run(run_id)
        assert ended.status == RunStatus.FAILED and "Not retried" in ended.error, ended.error
        assert {item["tool_name"] for item in ended.metadata["side_effects"]} == {"email", "ship"}
        await manager.start()
        await asyncio.sleep(0.4)
        assert did == ["email", "ship 1"]
    finally:
        await manager.shutdown()


# --- a worker that dies just after its agent is done, or asked ---------------


async def _dies_after_its_agent(manager, run_id):
    """The run as a worker leaves it that dies before it can say how it went."""
    store = manager.task_store
    claimed = await store.claim_run(run_id, "dead", 1)
    running = await store.transition_run(
        run_id, {RunStatus.CLAIMED}, RunStatus.RUNNING, {"attempt": claimed.attempt + 1}, "dead", claimed.lease_token
    )
    return running


@pytest.mark.asyncio
@pytest.mark.parametrize("tries", [0, 2])
async def test_what_the_agent_finished_is_finished(tries):
    agent = await _agent([call("p1", tool="note_it", text="x")], "the answer", "from the start", tools=_notes(noted := []))
    manager = BackgroundAgentManager(task_store="in_memory")
    await manager.register_agent("steward", agent)
    await manager.register_task(
        task_id="t", agent_id="steward", query="q", schedule={"type": "manual"},
        retry_policy={**RETRY, "max_retries": tries},
    )
    run = await manager.run_now("t")
    await _dies_after_its_agent(manager, run.run_id)
    await agent.run("q", session_id=run.session_id, run_id=run.run_id)
    await asyncio.sleep(1)
    await manager.start()
    try:
        ended = await _over(manager, run.run_id)
        assert (ended.status, ended.result_preview, ended.error) == (RunStatus.COMPLETED, "the answer", None)
        assert noted == ["x"]
    finally:
        await manager.shutdown()


def _notes(noted, fails=False):
    tools = ToolRegistry()

    @tools.register_tool("note_it")
    def note_it(text: str, to: str = "") -> dict:
        """Notes."""
        noted.append(text)
        return {"status": "error", "message": "the CRM is down"} if fails else {}

    return tools


@pytest.mark.asyncio
async def test_what_the_agent_asked_is_asked():
    told = []
    agent, before, run_id, did = await _emails_then_ships(start=False, answered=False)
    asking = await before.get_run(run_id)
    # The same run in a store where it was never parked.
    manager = BackgroundAgentManager(task_store="in_memory", on_attention=told.append)
    await manager.register_agent("steward", agent, replace=True)
    await manager.register_task(await before.get_task("t"))
    await manager.task_store.create_run_with_overlap_guard(
        asking.model_copy(update={"status": RunStatus.QUEUED, "attempt": 0}), OverlapPolicy.SKIP_IF_RUNNING
    )
    await _dies_after_its_agent(manager, run_id)
    await asyncio.sleep(1)
    await manager.start()
    try:
        async def asked():
            return (await manager.get_run(run_id)).status == RunStatus.AWAITING_APPROVAL and told

        await _seen(asked)
        assert "ship" in told[-1].question
        (approval,) = [a for a in (await agent.get_run(run_id))["approvals"] if a["status"] == "pending"]
        await agent.resolve_approval(run_id, approval["approval_id"], decision="approve", approver="ada")
        await agent.resume(run_id)
        assert (await _over(manager, run_id)).status == RunStatus.COMPLETED
        assert did == ["email", "ship 1"]
    finally:
        await manager.shutdown()


# --- a tool that fails politely ----------------------------------------------


@pytest.mark.asyncio
@pytest.mark.parametrize("kind", ["goal", "task"])
async def test_three_runs_in_which_nothing_worked_pause_it(kind):
    told, turns = [], []
    for n in range(5):
        turns += [[call(f"c{n}", tool="note_it", text=str(n))], "the CRM is down, I'll try later"]
    agent = await _agent(*turns, tools=_notes(noted := [], fails=True))
    manager = BackgroundAgentManager(task_store="in_memory", on_attention=told.append)
    await manager.register_agent("steward", agent)
    if kind == "goal":
        await manager.goals.create("g", outcome="It is noted")
    else:
        await manager.register_task(
            task_id="t", agent_id="steward", query="q", schedule={"type": "manual"}, pause_after_failures=3
        )
    task_id = "goal.g" if kind == "goal" else "t"
    try:
        for _ in range(3):
            run = await manager.run_now(task_id, wait=True, timeout_seconds=10)
            assert run.status == RunStatus.COMPLETED
        state = await manager.task_store.get_schedule_state(task_id)
        assert state.paused and len(noted) == 3
        await manager._attendant.deliver()
        assert "every call ended in an error (note_it)" in told[-1].question
        if kind == "goal":
            assert (await manager.goals.get("g")).status == GoalStatus.STOPPED
            assert (await manager.goals.resume("g")).is_open
    finally:
        await manager.shutdown()


@pytest.mark.asyncio
@pytest.mark.parametrize("worked", ["another call", "no call at all"])
async def test_a_run_in_which_something_worked_or_nothing_was_tried_counts_as_good(worked):
    tools = _notes([], fails=True)

    @tools.register_tool("look")
    def look(where: str) -> dict:
        """Looks."""
        return {"found": 0}

    turn = {
        "another call": [call("a", tool="note_it", text="x"), call("b", tool="look", where="CRM")],
        "no call at all": "nothing to do yet",
    }[worked]
    agent = await _agent(*([turn, "later"] * 8), tools=tools)
    manager = BackgroundAgentManager(task_store="in_memory")
    await manager.register_agent("steward", agent)
    await manager.goals.create("g", outcome="It is noted")
    try:
        for _ in range(4):
            await manager.run_now("goal.g", wait=True, timeout_seconds=10)
        assert (await manager.goals.get("g")).is_open
    finally:
        await manager.shutdown()


# --- a no that can be taken back ----------------------------------------------


async def _invite_was_lost(*turns, answer="deny", on_goal=None):
    """A goal whose invitation to Ada was cut off, and a person who said no to
    making it again."""
    tools, sent = ToolRegistry(), []

    @tools.register_tool("invite")
    async def invite(email: str) -> dict:
        """Invites."""
        sent.append(email)
        if len(sent) == 1:
            await asyncio.sleep(5)
        return {}

    ask = [call("c1", tool="invite", email="ada@example.com")]
    agent, manager = await _setup(
        ask, "sent?", *([ask, "left it"] if answer else []), *turns, tools=tools, start=False,
        governance_config={"enabled": True},
    )
    agent.agent.tool_call_timeout = 0.2
    await manager.goals.create("g", outcome="Ada reviews", created_by="ada")
    await manager.run_now("goal.g", wait=True, timeout_seconds=10)
    if answer:
        run = await manager.run_now("goal.g", wait=True, timeout_seconds=10)
        (approval,) = (await agent.get_run(run.run_id))["approvals"]
        await agent.resolve_approval(run.run_id, approval["approval_id"], decision=answer, approver="ada")
        await manager.resume_run(run.run_id)
        await manager.run_until_terminal(run.run_id, 10)
    (lost,) = (await manager.goals.get("g")).lost
    return agent, manager, sent, lost, ask


@pytest.mark.asyncio
async def test_a_no_is_taken_back_once_somebody_knows_it_never_happened():
    ask = [call("c1", tool="invite", email="ada@example.com")]
    agent, manager, sent, lost, _ = await _invite_was_lost(ask, "refused", ask, "invited")
    try:
        await manager.run_now("goal.g", wait=True, timeout_seconds=10)
        assert sent == ["ada@example.com"], "a no holds"
        with pytest.raises(NotYourGoalError):
            await manager.goals.settle_call("g", lost["tool_call_id"], happened=False, by="ben")
        with pytest.raises(LookupError, match="no lost call"):
            await manager.goals.settle_call("g", "other", happened=False)

        goal = await manager.goals.settle_call("g", lost["tool_call_id"], happened=False, by="ada")
        assert goal.lost == []
        run = await manager.run_now("goal.g", wait=True, timeout_seconds=10)
        assert run.status == RunStatus.COMPLETED, "nobody is asked"
        assert "it did not happen" in _shown(agent)
        assert sent == ["ada@example.com"] * 2
        assert (await manager.goals.get("g")).lost == []
    finally:
        await manager.shutdown()


@pytest.mark.asyncio
@pytest.mark.parametrize("answer", ["deny", None])
async def test_what_somebody_knows_to_have_happened_is_never_asked_about(answer):
    ask = [call("c1", tool="invite", email="ada@example.com")]
    agent, manager, sent, lost, _ = await _invite_was_lost(ask, "ok", ask, "ok", answer=answer)
    try:
        goal = await manager.goals.settle_call("g", lost["tool_call_id"], happened=True)
        assert goal.lost[0]["happened"] is True
        for _ in range(2):
            run = await manager.run_now("goal.g", wait=True, timeout_seconds=10)
            assert run.status == RunStatus.COMPLETED
            assert "already done" in _shown(agent)
        assert sent == ["ada@example.com"]
        assert (await manager.goals.get("g")).lost[0]["happened"] is True
        # The last word counts.
        assert (await manager.goals.settle_call("g", lost["tool_call_id"], happened=False)).lost == []
    finally:
        await manager.shutdown()


@pytest.mark.asyncio
async def test_a_run_at_work_does_not_bring_a_settled_call_back(monkeypatch):
    """It was handed the call before somebody settled it, and says so at its end."""
    agent, manager, sent, lost, _ = await _invite_was_lost("thinking", "fine")
    real = agent.llm_connection.llm_call

    async def meanwhile(*args, **kwargs):
        await manager.goals.settle_call("g", lost["tool_call_id"], happened=False)
        return await real(*args, **kwargs)

    agent.llm_connection.llm_call = meanwhile
    try:
        await manager.run_now("goal.g", wait=True, timeout_seconds=10)
        assert (await manager.goals.get("g")).lost == []
    finally:
        await manager.shutdown()


def test_a_no_is_taken_back_over_http(monkeypatch):
    for key in ("OMNICOREAGENT_SERVE_AUTH_TOKEN", "OMNICOREAGENT_BACKGROUND_TASK_STORE"):
        monkeypatch.delenv(key, raising=False)
    with _client(asyncio.run(_agent("ok"))) as client:
        client.post("/goals", json={"goal_id": "trip", "created_by": "ada", "outcome": "o", "check_every": "1d"})
        body = {"call_id": "run_1/c1", "happened": False, "by": "ada"}
        assert client.post("/goals/trip/lost", json={**body, "by": "ben"}).status_code == 403
        said = client.post("/goals/trip/lost", json=body)
        assert said.status_code == 404 and "no lost call" in said.json()["detail"]
        assert client.post("/goals/none/lost", json=body).status_code == 404
        assert client.post("/goals/trip/lost", json={"call_id": "x"}).status_code == 422


# --- a stop that outlives its goal's record ------------------------------------


@pytest.mark.asyncio
async def test_a_goal_that_was_stopped_and_deleted_is_not_set_again():
    agent, manager = await _creator(
        sets("Email the whole list"), "set", sets("email the whole list ", "g2"), "ok",
        sets("Email one person", "g3"), sets("Email one person", "g4"), "ok", start=False,
    )
    try:
        await manager.register_task(task_id="t", agent_id="steward", query="q", schedule={"type": "manual"})
        await manager.run_now("t", wait=True)
        (goal,) = await manager.goals.list()
        await manager.goals.stop(goal.goal_id, reason="No mass mail")
        await manager.goals.delete(goal.goal_id)
        assert await manager.goals.list() == []
        kept = await manager.task_store.list_goals()
        assert len(kept) == 1 and "list" not in kept[0].model_dump_json(), "a fingerprint, no text"
        with pytest.raises(GoalNotFoundError):
            await manager.goals.get(kept[0].goal_id)

        await manager.run_now("t", wait=True)
        assert await manager.goals.list() == []
        assert "it was stopped" in _shown(agent)

        await manager.run_now("t", wait=True)
        assert [g.outcome for g in await manager.goals.list()] == ["Email one person"], "other work is told, then set"
    finally:
        await manager.shutdown()


@pytest.mark.asyncio
@pytest.mark.parametrize("why", ["it was met", "the agent stopped it", "somebody asked to be forgotten", "in a conversation"])
async def test_no_mark_is_left_where_none_is_needed(why):
    agent, manager = await _creator(sets("Email the whole list"), "set", start=False)
    try:
        if why == "in a conversation":
            await agent.run("q", session_id="s", user_id="ada")
        elif why == "somebody asked to be forgotten":
            await manager.goals.create("top", outcome="Ada's trip", created_by="ada")
            await manager.run_now("goal.top", wait=True)
        else:
            await manager.register_task(task_id="t", agent_id="steward", query="q", schedule={"type": "manual"})
            await manager.run_now("t", wait=True)
        (goal,) = [goal for goal in await manager.goals.list() if goal.goal_id != "top"]
        if why == "it was met":
            await manager.goals.accept(goal.goal_id, "r1")
        elif why == "the agent stopped it":
            await manager.goals._stop_by_agent(goal.goal_id, "steward", "not needed")
        if why == "somebody asked to be forgotten":
            await manager.goals.stop(goal.goal_id)
            await manager.goals.delete_all("ada")
        else:
            await manager.goals.delete(goal.goal_id)
        assert await manager.task_store.list_goals() == []
    finally:
        await manager.shutdown()


# --- no guess at all -----------------------------------------------------------


@pytest.mark.asyncio
async def test_ask_always_asks_about_every_other_call_until_the_lost_one_is_settled():
    other = {"to": "the plumber", "body": "Something quite different"}
    sent, questions = await _talk(
        [ADA], [BEN, CY, other, ADA, AGAIN], ["yes", "yes", "no", "yes"], uncertain_repeat="ask_always"
    )
    assert sent == [BEN, CY, ADA, AGAIN] and len(questions) == 4


# --- queue_next, beside a client ------------------------------------------------


@pytest.mark.asyncio
async def test_the_next_run_waits_for_the_one_a_client_goes_on_with(monkeypatch):
    """That one waits in the queue for its next try, and the store let the next
    one pass: two runs of a task that has one at a time."""
    from omnicoreagent.background import supervisor as supervisor_module

    monkeypatch.setattr(supervisor_module, "CLIENT_AT_WORK_SECONDS", 0.3)
    agent, manager, run_id, did = await _waits_for_its_retry("shipped", "the second", seconds=1)
    task = await manager.get_task("t")
    await manager.task_store.save_task(task.model_copy(update={"overlap_policy": "queue_next"}))
    agent._resume_in_background = None  # a client in a process without a manager
    _fails(agent, 0.9)  # its call takes a while
    try:
        going_on = asyncio.create_task(agent.resume(run_id))
        await asyncio.sleep(0.2)
        second = await manager.run_now("t")
        await asyncio.sleep(0.5)
        assert (await manager.get_run(second.run_id)).attempt == 0, "it started beside the client's"
        assert (await going_on)["status"] == "success"

        async def its_turn():
            return (await manager.get_run(second.run_id)).attempt == 1

        await _seen(its_turn)
        assert (await _over(manager, run_id)).status == RunStatus.COMPLETED
    finally:
        await manager.shutdown()


# --- what a run did before it failed ----------------------------------------------


@pytest.mark.asyncio
@pytest.mark.parametrize("kind", ["goal", "task"])
async def test_a_later_run_is_told_what_a_failed_one_had_done(kind):
    """The runs in between push it out of the messages that a goal's run is shown."""
    done = [call("a1", tool="note_it", text="paid ada")]
    agent = await _agent(
        done, "never said", "never said", "all right", "nothing new", tools=_notes(noted := [])
    )
    real, asked = agent.llm_connection.llm_call, []

    async def llm_call(*args, **kwargs):
        asked.append(1)
        if len(asked) in {2, 3}:
            raise RuntimeError("503 from the model")
        return await real(*args, **kwargs)

    agent.llm_connection.llm_call = llm_call
    manager = BackgroundAgentManager(task_store="in_memory")
    await manager.register_agent("steward", agent)
    if kind == "goal":
        await manager.goals.create("g", outcome="Ada is paid")
    else:
        await manager.register_task(
            task_id="t", agent_id="steward", query="q", schedule={"type": "manual"}, remember_between_runs=True
        )
    task_id = "goal.g" if kind == "goal" else "t"
    try:
        for expected in ("failed", "failed", "completed"):
            assert (await manager.run_now(task_id, wait=True, timeout_seconds=10)).status.value == expected
        assert f'{WORKED}\n  - note_it {{"text": "paid ada"}}, at 20' in _last_request(agent)
        # A task's next run is new work. A goal's is told until it is recorded.
        await manager.run_now(task_id, wait=True, timeout_seconds=10)
        assert (WORKED in _last_request(agent)) == (kind == "goal")
        assert noted == ["paid ada"]
    finally:
        await manager.shutdown()


WORKED = (
    "- These calls of earlier runs worked, whatever you recorded. Make one again only if it has to happen again:"
)


@pytest.mark.asyncio
async def test_what_the_agent_could_not_record_is_told_and_what_it_recorded_is_not():
    """A dropped connection kept its note from being saved. The run completed,
    and two wake-ups later it paid again."""
    agent = await _agent(
        [call("a1", tool="note_it", text="paid ada")], note("paid ada"), "ok",
        [call("b1", tool="note_it", text="paid ben")], note("paid ben"), "ok", "ok",
        tools=_notes([]),
    )
    manager = BackgroundAgentManager(task_store="in_memory")
    await manager.register_agent("steward", agent)
    await manager.goals.create("g", outcome="Both are paid")
    save, down = manager.goals.note_progress, [True]

    async def note_progress(*args, **kwargs):
        if down:
            down.pop()
            raise ConnectionError("the store is gone")
        return await save(*args, **kwargs)

    manager.goals.note_progress = note_progress
    try:
        await manager.run_now("goal.g", wait=True, timeout_seconds=10)
        await manager.run_now("goal.g", wait=True, timeout_seconds=10)
        first = _last_request(agent, 3)
        assert WORKED in first and '"paid ada"' in first
        await manager.run_now("goal.g", wait=True, timeout_seconds=10)
        shown = _last_request(agent)
        # A later note about something else doesn't take it off the list.
        assert '"paid ada"}, at' in shown and '"paid ben"}, at' not in shown
    finally:
        await manager.shutdown()


@pytest.mark.asyncio
async def test_the_list_says_who_got_a_long_mail_and_how_many_it_leaves_out():
    many = [call(f"c{n}", tool="note_it", text=f"p{n}") for n in range(60)]
    long = [call("m", tool="note_it", text="Dear Ada. " * 80, to="ada@example.com")]
    agent = await _agent(many, long, "ok", tools=_notes([]))
    _fails_at(agent, 3)
    manager = BackgroundAgentManager(task_store="in_memory")
    await manager.register_agent("steward", agent)
    await manager.goals.create("g", outcome="o")
    try:
        assert (await manager.run_now("goal.g", wait=True, timeout_seconds=20)).status == RunStatus.FAILED
        await manager.run_now("goal.g", wait=True, timeout_seconds=20)
        shown = _last_request(agent)
        assert '"to": "ada@example.com"' in shown and "Dear Ada. " * 20 not in shown
        assert "and 11 before these: note_it (11). Look them up" in shown
    finally:
        await manager.shutdown()


def _fails_at(agent, which):
    real, asked = agent.llm_connection.llm_call, []

    async def llm_call(*args, **kwargs):
        asked.append(1)
        if len(asked) == which:
            raise RuntimeError("503 from the model")
        return await real(*args, **kwargs)

    agent.llm_connection.llm_call = llm_call


def _last_request(agent, which=-1):
    found = [m for m in agent.llm_connection.calls[which] if getattr(m, "role", None) == "user"]
    return found[-1].content


# --- two event loops in one program -------------------------------------------------


def test_a_program_that_starts_a_loop_twice_can_use_redis():
    url = os.environ.get("OMNICOREAGENT_TEST_REDIS_URL")
    if not url:
        pytest.skip("requires OMNICOREAGENT_TEST_REDIS_URL")
    from omnicoreagent.core.memory_store.redis_memory import RedisMemoryStore

    store, session = RedisMemoryStore(redis_url=url), f"loops_{os.urandom(4).hex()}"

    async def say(text):
        await store.store_message("user", text, {"agent_name": "a"}, session)
        return [message["content"] for message in await store.get_messages(session, "a")]

    try:
        assert asyncio.run(say("one")) == ["one"]
        assert asyncio.run(say("two")) == ["one", "two"]
    finally:
        asyncio.run(store.clear_memory(session_id=session))
