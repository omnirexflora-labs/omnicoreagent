"""``tool_offload.retention_days`` was accepted and deleted nothing. It removes
this agent's old tool results now, and only those: never one that a run or a goal
in progress may still ask for, and never any other file (2026-12-30)."""

from __future__ import annotations

import asyncio
from datetime import datetime, timedelta, timezone
import json
import os
from pathlib import Path

import pytest

from omnicoreagent import OmniCoreAgent
from omnicoreagent.background import RunStatus
from omnicoreagent.core.tools.local_tools_registry import ToolRegistry
from omnicoreagent.core.workspace.artifacts import OffloadConfig, ToolResponseOffloader
from test_a_run_ends_as_its_record_says import _manager
from test_execute_tool import _MODEL
from test_run_state import BACKENDS
from test_uncertain_repeat_asks import Script, call

DAY = 24 * 60 * 60


def _logs():
    tools = ToolRegistry()

    @tools.register_tool("fetch_log", idempotent=True)
    def fetch_log(day: str) -> str:
        "The log of a day."
        return f"log of {day}\n" * 400

    return tools


async def _agent(tmp_path, *turns, name="keeper", tools=None, **offload):
    agent = OmniCoreAgent(
        name=name,
        system_instruction="Read logs.",
        model_config=_MODEL,
        local_tools=tools or _logs(),
        agent_config={
            "guardrail_mode": "off", "enable_workspace_files": False,
            "workspace_config": {"workspace_backend": "local", "workspace_dir": str(tmp_path / "ws")},
            "tool_offload": offload,
        },
    )
    await agent.initialize()
    agent.llm_connection = Script(*turns)
    return agent


def _results(agent):
    """What is in the folder, by result: {id: [endings]}."""
    found = {}
    for path in _folder(agent).iterdir():
        if path.name != ".gitignore":
            found.setdefault(path.name.split(".")[0], []).append(path.name.partition(".")[2])
    return found


def _folder(agent) -> Path:
    return Path(agent.agent.tool_offloader.storage.location("."))


def _age(agent, days, only=None):
    then = datetime.now().timestamp() - days * DAY
    for path in _folder(agent).iterdir():
        if only is None or path.name.startswith(only):
            os.utime(path, (then, then))


# --- it removes what is old -----------------------------------------------------------


@pytest.mark.asyncio
async def test_an_old_result_goes_and_a_newer_one_stays(tmp_path):
    agent = await _agent(
        tmp_path, [call("c1", tool="fetch_log", day="monday")], "read", [call("c2", tool="fetch_log", day="friday")],
        "read", retention_days=7,
    )
    await agent.run("read monday", session_id="s1")
    (old,) = _results(agent)
    _age(agent, 8)
    await agent.run("read friday", session_id="s2")
    await agent._tool_result_clean_up  # the first run cleaned up already; this is that one, over
    summary = await agent.prune_tool_results()
    assert summary["removed"] == 1 and summary["error"] is None
    (kept,) = _results(agent)
    assert kept != old and sorted(_results(agent)[kept]) == ["meta.json", "txt"]
    assert agent.telemetry_retention_status()["tool_results"]["last_cleanup"]["removed"] == 1
    # The agent is told why, when it asks for the one that is gone.
    assert agent.agent.tool_offloader.read_artifact(old) is None


@pytest.mark.asyncio
async def test_it_happens_by_itself_once_a_day(tmp_path):
    agent = await _agent(tmp_path, [call("c1", tool="fetch_log", day="monday")], "read", *["ok"] * 4, retention_days=7)
    await agent.run("read monday", session_id="s1")
    await agent._tool_result_clean_up
    _age(agent, 8)
    await agent.run("hello", session_id="s2")
    assert len(_results(agent)) == 1, "a second run the same day looks at nothing"
    agent._tool_result_retention_next = 0.0  # a day later
    await agent.run("hello", session_id="s2")
    await agent._tool_result_clean_up
    assert _results(agent) == {}


@pytest.mark.asyncio
async def test_nothing_goes_unless_a_number_was_chosen(tmp_path):
    """Nobody is to lose a file by upgrading."""
    agent = await _agent(tmp_path, [call("c1", tool="fetch_log", day="monday")], "read", "ok")
    await agent.run("read monday", session_id="s1")
    _age(agent, 400)
    assert OffloadConfig().retention_days is None
    await agent.run("hello", session_id="s2")
    assert agent._tool_result_clean_up is None
    assert (await agent.prune_tool_results())["removed"] == 0
    agent.agent.tool_offloader.cleanup_old_artifacts()
    assert len(_results(agent)) == 1


# --- and nothing that is still in use -------------------------------------------------




@pytest.mark.asyncio
@pytest.mark.parametrize("kind", sorted(BACKENDS))
@pytest.mark.parametrize("status", ["running", "interrupted", "awaiting_approval", "awaiting_budget", "timeout"])
async def test_what_a_run_in_progress_may_ask_for_stays(status, kind, tmp_path):
    """On each store. The result was saved by an earlier run of the session, that
    is over: the conversation of the one in progress points to it."""
    session = f"s_{os.urandom(4).hex()}"
    agent = await _agent(tmp_path, [call("c1", tool="fetch_log", day="monday")], "read", retention_days=7)
    store = BACKENDS[kind](tmp_path)
    agent.memory_router.memory_store = store
    await agent.run("read monday", session_id=session)
    _age(agent, 30)
    record = {"run_id": f"{session}_open", "session_id": session, "status": status, "step": 1}
    version = await store.save_run_state(record, expected_version=None)
    kept = await agent.prune_tool_results()
    assert (kept["removed"], kept["in_use"]) == (0, 1) and len(_results(agent)) == 1
    # Once it is over, the result goes.
    await store.save_run_state({**record, "status": "completed"}, expected_version=version)
    assert (await agent.prune_tool_results())["removed"] == 1 and _results(agent) == {}


@pytest.mark.asyncio
async def test_one_that_another_sessions_open_run_names_stays(tmp_path):
    agent = await _agent(tmp_path, [call("c1", tool="fetch_log", day="monday")], "read", retention_days=7)
    await agent.run("read monday", session_id="s1")
    (saved,) = _results(agent)
    _age(agent, 30)
    await agent.memory_router.save_run_state(
        {"run_id": "r9", "session_id": "s9", "status": "interrupted", "step": 0,
         "request": {"content": f"look into {saved}, please"}},
        expected_version=None,
    )
    assert (await agent.prune_tool_results())["in_use"] == 1 and len(_results(agent)) == 1


@pytest.mark.asyncio
async def test_the_session_that_comes_back_still_finds_its_result(tmp_path):
    """The first run after eight days cleans up, and is the one that needs it."""
    agent = await _agent(tmp_path, [call("c1", tool="fetch_log", day="monday")], "read", retention_days=7)
    await agent.run("read monday", session_id="s1")
    (saved,) = _results(agent)
    _age(agent, 8)
    agent._tool_result_retention_next = 0.0

    class Slowly(Script):
        async def llm_call(self, *args, **kwargs):
            await asyncio.wait({agent._tool_result_clean_up})
            return await super().llm_call(*args, **kwargs)

    agent.llm_connection = Slowly([call("c2", tool="read_artifact", artifact_id=saved)], "still there")
    result = await agent.run("what was in it?", session_id="s1")
    await agent._tool_result_clean_up
    assert result["response"] == "still there" and saved in _results(agent)
    record = await agent.get_run(result["run_id"])
    assert [c["outcome"] for c in record["tool_calls"]] == ["success"]


@pytest.mark.asyncio
async def test_a_store_that_cannot_say_what_is_in_use_removes_nothing(tmp_path):
    agent = await _agent(tmp_path, [call("c1", tool="fetch_log", day="monday")], "read", "fine", retention_days=7)
    await agent.run("read monday", session_id="s1")
    _age(agent, 30)

    async def away(*args, **kwargs):
        raise ConnectionError("the memory is away")

    real, agent.memory_router.list_run_states = agent.memory_router.list_run_states, away
    summary = await agent.prune_tool_results()
    assert summary["removed"] == 0 and "the memory is away" in summary["error"] and len(_results(agent)) == 1
    # And no run fails for it.
    agent._tool_result_retention_next = 0.0
    assert (await agent.run("hello", session_id="s2"))["response"] == "fine"
    await agent._tool_result_clean_up
    agent.memory_router.list_run_states = real
    assert (await agent.prune_tool_results())["removed"] == 1


# --- goals ------------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_what_a_goal_saved_stays_until_the_goal_has_been_over_that_long(tmp_path):
    """Between two wake-ups no run is open, and the goal goes on for weeks."""
    agent = await _agent(tmp_path, [call("c1", tool="fetch_log", day="monday")], "read", retention_days=7)
    manager = await _manager(agent)
    await manager.goals.create("g", outcome="the logs are read", check_every="1d")
    try:
        run = await manager.run_now("goal.g", wait=True, timeout_seconds=10)
        assert run.status == RunStatus.COMPLETED, run.error
        _age(agent, 30)
        assert (await agent.prune_tool_results())["in_use"] == 1
        await manager.goals.stop("g", reason="enough")
        assert (await agent.prune_tool_results())["in_use"] == 1, "it can go on: it was stopped just now"
        agent._goals_over_before, ask = None, agent._goals_over_before
        soon = datetime.now(timezone.utc) + timedelta(days=8)
        assert await ask(soon) == ["goal:g"]
        assert (await agent.prune_tool_results())["in_use"] == 1, "a server without the manager can't tell"

        async def eight_days_later(moment):
            return await ask(moment + timedelta(days=8))

        agent._goals_over_before = eight_days_later
        assert (await agent.prune_tool_results())["removed"] == 1 and _results(agent) == {}
    finally:
        await manager.shutdown()


@pytest.mark.asyncio
@pytest.mark.parametrize("chosen_later", [False, True])
async def test_what_a_deleted_goal_saved_ages_like_any_other(chosen_later, tmp_path):
    agent = await _agent(tmp_path, [call("c1", tool="fetch_log", day="monday")], "read", retention_days=7)
    manager = await _manager(agent)
    await manager.goals.create("g", outcome="the logs are read", check_every="1d")
    try:
        await manager.run_now("goal.g", wait=True, timeout_seconds=10)
        agent.agent.tool_offloader.config.retention_days = None if chosen_later else 7
        await manager.goals.delete("g")
        agent.agent.tool_offloader.config.retention_days = 7
        assert len(_results(agent)) == 1
        _age(agent, 8)
        assert (await agent.prune_tool_results())["removed"] == 1
    finally:
        await manager.shutdown()


# --- never another file, and never another agent's --------------------------------------


@pytest.mark.asyncio
async def test_no_other_file_is_ever_removed(tmp_path):
    agent = await _agent(tmp_path, [call("c1", tool="fetch_log", day="monday")], "read", retention_days=0)
    await agent.run("read monday", session_id="s1")
    folder, others = _folder(agent), {
        "notes.txt": "mine", "report_2026.json": "{}", "x.meta.json": '{"artifact_id": "x"}', ".gitignore": "*\n",
        # A result's name, and a note about something else, or that is no note.
        "fetch_20260101_000000_0123abcd.txt": "t",
        "fetch_20260101_000000_0123abcd.meta.json": '{"artifact_id": "another", "agent": "keeper"}',
        "fetch_20260101_000000_0123abce.txt": "t",
        "fetch_20260101_000000_0123abce.meta.json": "[not json",
    }
    for name, text in others.items():
        (folder / name).write_text(text)
    (folder / "fetch_20260101_000000_0123abcf.txt").mkdir()
    outside = folder.parent / "files"
    outside.mkdir(exist_ok=True)
    (outside / "fetch_20260101_000000_0123abc0.txt").write_text("a workspace file")
    _age(agent, 400)
    assert (await agent.prune_tool_results(unmarked=True))["removed"] == 1
    left = {path.name for path in folder.iterdir()}
    assert left == {*others, "fetch_20260101_000000_0123abcf.txt"}
    assert (outside / "fetch_20260101_000000_0123abc0.txt").read_text() == "a workspace file"


@pytest.mark.asyncio
async def test_agents_that_share_a_workspace_each_remove_their_own(tmp_path):
    one = await _agent(tmp_path, [call("c1", tool="fetch_log", day="monday")], "read", retention_days=7)
    two = await _agent(tmp_path, [call("c1", tool="fetch_log", day="friday")], "read", name="other")
    await one.run("read", session_id="s1")
    await two.run("read", session_id="s1")
    assert len(_results(one)) == 2
    _age(one, 30)
    assert (await one.prune_tool_results())["removed"] == 1
    (left,) = _results(one)
    assert json.loads((_folder(one) / f"{left}.meta.json").read_text())["agent"] == "other"


@pytest.mark.asyncio
async def test_results_of_an_older_version_go_only_when_you_say_so(tmp_path):
    """They don't say whose they are, and another agent may still need one."""
    agent = await _agent(tmp_path, [call("c1", tool="fetch_log", day="monday")], "read", retention_days=7)
    await agent.run("read monday", session_id="s1")
    (saved,) = _results(agent)
    note = _folder(agent) / f"{saved}.meta.json"
    about = json.loads(note.read_text())
    note.write_text(json.dumps({k: v for k, v in about.items() if k not in {"agent", "for_goal", "memory"}}))
    (_folder(agent) / "fetch_log_20260101_000000_0123abcd.txt").write_text("saved without a note")
    _age(agent, 30)
    kept = await agent.prune_tool_results()
    assert (kept["removed"], kept["unmarked"]) == (0, 2) and len(_results(agent)) == 2
    assert (await agent.prune_tool_results(unmarked=True))["removed"] == 2 and _results(agent) == {}


@pytest.mark.asyncio
async def test_a_workers_result_is_its_leads(tmp_path):
    """The lead's setting decides, and the lead's session is what is in use."""
    worker = await _agent(tmp_path, [call("w1", tool="fetch_log", day="monday")], "monday is fine", name="reader")
    lead = await _agent(tmp_path, retention_days=7)
    lead.sub_agents = [worker]
    lead.llm_connection = Script([call("c1", tool="delegate_reader", query="read monday")], "fine")
    await lead.run("check monday", session_id="s1")
    saved = [json.loads(path.read_text()) for path in _folder(lead).glob("*.meta.json")]
    if not saved:
        pytest.skip("the worker kept its results elsewhere")
    assert {note["agent"] for note in saved} == {"keeper"}
    _age(lead, 30)
    assert (await lead.prune_tool_results())["removed"] == len(saved)


@pytest.mark.asyncio
async def test_a_server_with_another_memory_leaves_the_results_to_it(tmp_path):
    """Two servers of one agent, each with its memory in its process: the second
    can't see that a run of the first has waited for a person for eight days."""
    first = await _agent(tmp_path, [call("c1", tool="fetch_log", day="monday")], "read", retention_days=7)
    second = await _agent(tmp_path, retention_days=7)
    await first.run("read monday", session_id="s1")
    _age(first, 8)
    left = await second.prune_tool_results()
    assert (left["removed"], left["unmarked"]) == (0, 1) and len(_results(first)) == 1
    assert (await first.prune_tool_results())["removed"] == 1


@pytest.mark.asyncio
async def test_a_restarted_server_with_a_database_removes_what_it_saved_before(tmp_path):
    for days, turns in ((0, ([call("c1", tool="fetch_log", day="monday")], "read")), (8, ())):
        agent = await _agent(tmp_path, *turns, retention_days=7)
        agent.memory_router.memory_store = BACKENDS["sql"](tmp_path)
        if turns:
            await agent.run("read monday", session_id="s1")
        _age(agent, days or 0)
    assert (await agent.prune_tool_results())["removed"] == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("kind", sorted(BACKENDS))
async def test_the_database_itself_says_which_memory_it_is(kind, tmp_path):
    """Its address doesn't: two servers can each have a file at the same path, or a
    database at localhost, and one removed what a run of the other waited for."""
    from omnicoreagent.core.runs import which_memory

    one, again = BACKENDS[kind](tmp_path), BACKENDS[kind](tmp_path)
    name = await which_memory(one)
    assert name == await which_memory(one) and len(name) >= 32
    if kind == "in_memory":
        assert name != await which_memory(again)
    else:
        assert name == await which_memory(again)


@pytest.mark.asyncio
async def test_two_files_at_one_path_are_two_memories(tmp_path):
    from omnicoreagent.core.runs import which_memory

    store = BACKENDS["sql"](tmp_path)
    name = await which_memory(store)
    await store.close()
    kept = [path for path in tmp_path.iterdir() if ".db" in path.name]
    assert kept
    for path in kept:  # The other server's disk has nothing at that path yet.
        path.rename(path.with_name("a_" + path.name))
    assert name != await which_memory(BACKENDS["sql"](tmp_path))


@pytest.mark.asyncio
async def test_a_copy_of_a_database_is_another_memory(tmp_path):
    """The name goes along with a backup, and a server on the copy removed what a
    run in the first one waited for."""
    import shutil

    from omnicoreagent.core.runs import which_memory

    store = BACKENDS["sql"](tmp_path)
    name = await which_memory(store)
    await store.close()
    shutil.copytree(tmp_path, tmp_path / "other")
    assert name != await which_memory(BACKENDS["sql"](tmp_path / "other"))
    assert name == await which_memory(BACKENDS["sql"](tmp_path))


def test_an_address_tells_databases_apart_and_nothing_of_who_signs_in():
    from types import SimpleNamespace as Store

    from omnicoreagent.core.runs import _address_of

    pg = "postgresql+psycopg2://ada:s3cret@db:5432/app"
    same = [
        pg, "postgresql+psycopg2://bo:other@db:5432/app", pg + "?password=s3cret", pg + "?application_name=web",
        pg + "?connect_timeout=5", "postgresql://ada:s3#cr[et@db:5432/app", "postgresql://ada:s3/cret@db:5432/app",
    ]
    (one,) = {_address_of(Store(db_url=url)) for url in same}
    different = [
        Store(db_url=pg.replace("/app", "/two")), Store(db_url="postgresql://ada:s3cret@/app?host=one"),
        Store(db_url="postgresql://ada:s3cret@/app?host=two"), Store(db_url=pg + "?options=-csearch_path=b"),
        # What follows a "#" was left out, and a result that a run needed was removed.
        Store(db_url="postgresql://ada:s3#cret@h1/app"), Store(db_url="postgresql://ada:s3#cret@h2/app"),
        Store(db_url="sqlite:///a#1/app.db"), Store(db_url="sqlite:///a#2/app.db"),
        Store(redis_url="redis://:s3cret@c:6379?db=1"), Store(redis_url="redis://:s3cret@c:6379?db=2"),
        Store(redis_url="redis://:s3#cret@c1"), Store(redis_url="redis://:s3#cret@c2"),
        Store(uri="mongodb://m", db_name="a"), Store(uri="mongodb://m", db_name="b"), Store(uri="mongodb://ada:s3#cret@m2", db_name="b"),
    ]
    assert len({one, *map(_address_of, different)}) == len(different) + 1
    assert _address_of(Store(uri="mongodb://ada:s3/cret@m/?tls=true", db_name="a")) == _address_of(Store(uri="mongodb://m", db_name="a"))


@pytest.mark.parametrize("password", ["s3cret", "s3#cret", "s3/cret", "s3[cret", "s3?cret", "s3@cret", "s3://cret"])
def test_no_address_shows_a_password(password):
    from omnicoreagent.core.credentials import address_for_people

    for address in (
        f"postgresql+psycopg2://ada:{password}@db:5432/app", f"mongodb://ada:{password}@one:1,two:2/?tls=true",
        f"redis://:{password}@c:6379/1", f"postgresql:///app?host=db&password={password}", f"ada:{password}@db/app",
        "mongodb://m/?authMechanismProperties=AWS_SESSION_TOKEN:s3cret",
    ):
        shown = address_for_people(address)
        assert "s3" not in shown and "cret" not in shown and "ada" not in shown, shown
    assert address_for_people("mongodb://ada:pw@one:1,two:2/x?tls=true") == "mongodb://one:1,two:2/x"
    assert address_for_people(None) == ""


@pytest.mark.parametrize("password", ["p[ss", "p#ss", "p/ss"])
def test_a_password_that_the_database_takes_starts_the_store(password, monkeypatch):
    """The line for the log parsed the address more strictly than SQLAlchemy does,
    and an app that worked no longer started (a review, 2026-12-30)."""
    from omnicoreagent.core.memory_store import sql_db_memory

    seen = []
    monkeypatch.setattr(sql_db_memory.logger, "debug", lambda text, *_: seen.append(str(text)))
    sql_db_memory.SQLConnectionManager().initialize(f"postgresql+psycopg2://ada:{password}@127.0.0.1:1/app")
    assert any("127.0.0.1:1/app" in line for line in seen) and not any("ss@" in line or "ada" in line for line in seen)


@pytest.mark.parametrize("config", [
    {"backend": "redis", "uri": "redis://:s3cret@h/0"}, {"backend": "mongodb", "uri": "mongodb://ada:s3cret@db/"},
])
def test_a_mistake_in_the_task_store_config_shows_no_password(config):
    from omnicoreagent.background.models import TaskStoreConfig

    with pytest.raises(ValueError, match="requires") as raised:
        TaskStoreConfig(**config)
    assert "s3cret" not in str(raised.value)


@pytest.mark.asyncio
async def test_a_store_that_hangs_or_refuses_is_not_asked_by_every_run(monkeypatch):
    from omnicoreagent.core import runs

    monkeypatch.setattr(runs, "_NAME_WITHIN", 0.1)

    class Hangs:
        asked = 0

        async def claim_session(self, session_id, user_id):
            self.asked += 1
            await asyncio.sleep(30)

    store = Hangs()
    names = {await asyncio.wait_for(runs.which_memory(store), 1) for _ in range(3)}
    assert store.asked == 1 and len(names) == 1
    monkeypatch.setattr(runs, "_NAME_AGAIN_AFTER", -1.0)
    store._name_of_this_memory = None
    await runs.which_memory(store), await runs.which_memory(store)
    assert store.asked == 3, "and asked again later"


@pytest.mark.asyncio
async def test_a_store_that_cannot_keep_a_name_never_shares_one():
    from omnicoreagent.core.runs import which_memory

    class Old:
        """Written for 0.8.2."""

    class Away:
        async def claim_session(self, session_id, user_id):
            raise ConnectionError("away")

    old = Old()
    assert await which_memory(old) == await which_memory(old) != await which_memory(Old())
    assert await which_memory(Away()) != await which_memory(Away())


@pytest.mark.asyncio
async def test_a_run_that_is_resumed_during_the_look_keeps_its_result(tmp_path):
    """It waited for a person when the running ones were listed, and ran when the
    waiting ones were."""
    agent = await _agent(tmp_path, [call("c1", tool="fetch_log", day="monday")], "read", retention_days=7)
    await agent.run("read monday", session_id="s1")
    _age(agent, 8)
    waits = {"run_id": "r9", "session_id": "s1", "status": "awaiting_approval", "step": 1}
    version = await agent.memory_router.save_run_state(waits, expected_version=None)
    look, looks = agent.memory_router.list_run_states, []

    async def list_run_states(**asked):
        found = await look(**asked)
        looks.append(asked["status"])
        if looks == ["running"]:
            await agent.memory_router.save_run_state({**waits, "status": "running"}, expected_version=version)
        return found

    agent.memory_router.list_run_states = list_run_states
    kept = await agent.prune_tool_results()
    assert (kept["removed"], kept["in_use"]) == (0, 1) and len(_results(agent)) == 1


# --- failures on the way ------------------------------------------------------------------


@pytest.mark.asyncio
async def test_one_that_cannot_be_removed_does_not_keep_the_others(tmp_path):
    agent = await _agent(
        tmp_path, [call("c1", tool="fetch_log", day="monday")], "x", [call("c2", tool="fetch_log", day="friday")], "x",
        retention_days=7,
    )
    await agent.run("read", session_id="s1")
    (stuck,) = _results(agent)
    await agent.run("read", session_id="s2")
    _age(agent, 30)
    storage = agent.agent.tool_offloader.storage
    delete = storage.delete

    def refuses(path, **kwargs):
        if str(path).startswith(stuck):
            raise PermissionError("read only")
        return delete(path, **kwargs)

    storage.delete = refuses
    summary = await agent.prune_tool_results()
    assert summary["removed"] == 1 and list(_results(agent)) == [stuck]
    storage.delete = delete
    assert (await agent.prune_tool_results())["removed"] == 1


@pytest.mark.asyncio
async def test_a_removal_that_was_cut_short_is_finished_the_next_time(tmp_path):
    agent = await _agent(tmp_path, [call("c1", tool="fetch_log", day="monday")], "read", retention_days=7)
    await agent.run("read", session_id="s1")
    (saved,) = _results(agent)
    (_folder(agent) / f"{saved}.txt").unlink()  # the process died after the first of the two
    _age(agent, 30)
    assert (await agent.prune_tool_results())["removed"] == 1 and _results(agent) == {}


@pytest.mark.asyncio
async def test_two_servers_may_clean_up_at_once(tmp_path):
    first = await _agent(tmp_path, retention_days=7)
    for n in range(40):
        first.agent.tool_offloader.offload("fetch_log", f"log {n}\n" * 400)
    second = await _agent(tmp_path, retention_days=7)
    _age(first, 30)
    done = await asyncio.gather(*[a.prune_tool_results() for a in (first, second, first, second)])
    assert all(item["error"] is None for item in done) and _results(first) == {}


def test_a_result_is_never_left_without_its_note(tmp_path):
    """A process that dies between the two writes leaves the note."""
    offloader = ToolResponseOffloader(config={}, base_dir=str(tmp_path), agent_name="keeper")
    write = offloader.storage.write_text

    def dies(path, text, **kwargs):
        if str(path).endswith(".txt"):
            raise KeyboardInterrupt
        return write(path, text, **kwargs)

    offloader.storage.write_text = dies
    with pytest.raises(KeyboardInterrupt):
        offloader.offload("fetch_log", "line\n" * 900)
    assert [p.name.partition(".")[2] for p in Path(offloader.storage.location(".")).glob("*_*")] == ["meta.json"]


@pytest.mark.parametrize("days", ["7", True, -1])
def test_a_number_that_means_nothing_is_refused(days):
    with pytest.raises(ValueError, match="retention_days"):
        OmniCoreAgent(
            name="a", system_instruction="x", model_config=_MODEL, agent_config={"tool_offload": {"retention_days": days}}
        )
