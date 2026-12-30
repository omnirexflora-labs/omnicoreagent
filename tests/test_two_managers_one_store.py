"""Scale plan S4: two worker processes, one SQL store, no work lost or doubled.

S2 made a task store several processes can share; this is what sharing it has
to mean. Two managers with their own worker identities run against one
database:

- queued runs are divided between them, and each run runs exactly once;
- both managers really do take work — the agent here will not finish until two
  runs are in flight at once, so a test where only one manager ever claims
  cannot pass by being fast;
- a manager that stops holding a claim does not strand it: its lease expires
  and the other manager takes the run over and finishes it.

On SQLite, which every checkout has, on PostgreSQL when
``OMNICOREAGENT_TEST_POSTGRES_URL`` is set (CI sets it), where claims take real
row locks, on Redis, whose claims are optimistic transactions on the run's own
key, and on MongoDB, whose claims are one atomic update of the run's own
document (scale plan S2b).
"""

from __future__ import annotations

import asyncio
from datetime import datetime, timedelta, timezone
import os
import time
from uuid import uuid4

import pytest

from omnicoreagent.background import BackgroundAgentManager, RunStatus
from omnicoreagent.background.models import BackgroundRun, OverlapPolicy, TriggerType
from omnicoreagent.background.store.mongodb import MongoDbTaskStore
from omnicoreagent.background.store.redis import RedisTaskStore
from omnicoreagent.background.store.sql import SqlTaskStore
from omnicoreagent.core.workspace.manager import Workspace

POSTGRES_URL_ENV = "OMNICOREAGENT_TEST_POSTGRES_URL"
REDIS_URL_ENV = "OMNICOREAGENT_TEST_REDIS_URL"
DEFAULT_REDIS_URL = "redis://localhost:6379/0"
MONGODB_URI_ENV = "OMNICOREAGENT_TEST_MONGODB_URI"
MONGODB_DATABASE_ENV = "OMNICOREAGENT_TEST_MONGODB_DATABASE"
DEFAULT_MONGODB_URI = "mongodb://localhost:27017"
DEFAULT_MONGODB_DATABASE = "omnicoreagent_test"


@pytest.fixture(params=["sqlite", "postgres", "redis", "mongodb"])
def store_config(request, tmp_path):
    """One database, described the way a deployment describes it."""
    if request.param == "sqlite":
        yield {"backend": "sql", "url": f"sqlite:///{tmp_path / 'background.db'}"}
        return
    if request.param == "mongodb":
        uri = os.getenv(MONGODB_URI_ENV, DEFAULT_MONGODB_URI)
        prefix = f"test_two_managers_{uuid4().hex}"
        config = {
            "backend": "mongodb",
            "uri": uri,
            "database": os.getenv(MONGODB_DATABASE_ENV, DEFAULT_MONGODB_DATABASE),
            "collection_prefix": prefix,
            "connect_timeout": 5,
        }
        try:
            asyncio.run(_mongo_reachable(config))
        except Exception as exc:
            pytest.skip(f"MongoDB task store unavailable: {exc}")
        yield config
        asyncio.run(_clear_mongo(config))
        return
    if request.param == "redis":
        redis_url = os.getenv(REDIS_URL_ENV, DEFAULT_REDIS_URL)
        prefix = f"test:two-managers:{uuid4().hex}"
        config = {
            "backend": "redis",
            "url": redis_url,
            "prefix": prefix,
            "connect_timeout": 2.0,
        }
        try:
            asyncio.run(_reachable(config))
        except Exception as exc:
            pytest.skip(f"Redis task store unavailable: {exc}")
        yield config
        asyncio.run(_clear_redis(redis_url, prefix))
        return
    url = os.getenv(POSTGRES_URL_ENV)
    if not url:
        pytest.skip(f"PostgreSQL two-manager tests need {POSTGRES_URL_ENV}")
    prefix = f"t{uuid4().hex[:12]}_"
    yield {"backend": "sql", "url": url, "prefix": prefix}
    cleaner = SqlTaskStore(url, table_prefix=prefix)
    asyncio.run(_drop(cleaner))


async def _mongo_reachable(config: dict) -> None:
    store = MongoDbTaskStore(
        uri=config["uri"],
        database=config["database"],
        collection_prefix=config["collection_prefix"],
        connect_timeout=5,
    )
    try:
        await store.initialize()
    finally:
        await store.close()


async def _clear_mongo(config: dict) -> None:
    """The test's collections go with it, so a shared server stays clean."""
    store = MongoDbTaskStore(
        uri=config["uri"],
        database=config["database"],
        collection_prefix=config["collection_prefix"],
        connect_timeout=5,
    )
    try:
        await store.initialize()
        for name in ("agents", "tasks", "schedules", "runs", "attempts"):
            await store._collection(name).drop()
    except Exception:
        pass
    finally:
        await store.close()


async def _reachable(config: dict) -> None:
    store = RedisTaskStore(
        url=config["url"], prefix=config["prefix"], connect_timeout=2.0
    )
    try:
        await store.initialize()
    finally:
        await store.close()


async def _clear_redis(url: str, prefix: str) -> None:
    """The test's keys go with it, so a shared server stays clean."""
    store = RedisTaskStore(url=url, prefix=prefix, connect_timeout=2.0)
    try:
        await store.initialize()
        client = store._require_client()
        keys = [key async for key in client.scan_iter(match=f"{prefix}:*", count=500)]
        if keys:
            await client.delete(*keys)
    except Exception:
        pass
    finally:
        await store.close()


async def _drop(store: SqlTaskStore) -> None:
    await store.initialize()
    try:
        await asyncio.to_thread(store._tables.metadata.drop_all, store._engine)
    finally:
        await store.close()


class TogetherAgent:
    """Records which worker ran what, and holds until two runs are in flight.

    A manager cannot satisfy this alone: the first run waits for a second to
    start beside it, so the test only passes when both managers claim.
    """

    def __init__(self, ran: dict[str, list[str]], together: asyncio.Event, wanted: int):
        self.ran = ran
        self.together = together
        self.wanted = wanted
        self.in_flight = 0

    async def run(self, query: str, session_id: str | None = None):
        self.in_flight += 1
        if self.in_flight >= self.wanted:
            self.together.set()
        try:
            await asyncio.wait_for(self.together.wait(), timeout=30)
        finally:
            self.in_flight -= 1
        self.ran.setdefault(query, []).append("ran")
        return {"response": f"done: {query}"}


async def _manager(store_config: dict, workspace, worker_id: str, agent, **kwargs):
    manager = BackgroundAgentManager(
        task_store=store_config,
        workspace=workspace,
        worker_id=worker_id,
        **kwargs,
    )
    await manager.initialize()
    await manager.register_agent("agent", agent, replace=True)
    return manager


@pytest.mark.asyncio
async def test_two_managers_divide_the_runs_and_run_each_once(store_config, tmp_path):
    workspace = Workspace.from_config(workspace_dir=tmp_path / "workspace").ensure()
    ran: dict[str, list[str]] = {}
    together = asyncio.Event()
    first = await _manager(
        store_config, workspace, "worker-a", TogetherAgent(ran, together, 2), lease_seconds=120
    )
    second = await _manager(
        store_config, workspace, "worker-b", TogetherAgent(ran, together, 2), lease_seconds=120
    )
    try:
        await first.register_task(
            task_id="task",
            agent_id="agent",
            query="shared work",
            schedule={"type": "manual"},
            overlap_policy="allow_parallel",
        )
        queued = [(await first.run_now("task")).run_id for _ in range(4)]

        await first.start()
        await second.start()
        finished = await asyncio.gather(
            *(first.run_until_terminal(run_id, timeout_seconds=60) for run_id in queued)
        )

        assert [run.status for run in finished] == [RunStatus.COMPLETED] * 4
        # Each run ran once: the agent recorded one entry per run's query, and
        # a run claimed twice would have recorded two.
        attempts = [len(await first.list_attempts(run_id)) for run_id in queued]
        assert attempts == [1, 1, 1, 1], attempts
        assert len({run.run_id for run in finished}) == 4
        # Both workers did work: the agent only finishes when two runs overlap.
        assert together.is_set()
        # One execution per run, and four distinct runs executed: a run
        # claimed twice would show two executions under its own prompt.
        assert len(ran) == 4, list(ran)
        assert all(len(times) == 1 for times in ran.values()), ran
    finally:
        await first.shutdown()
        await second.shutdown()


@pytest.mark.asyncio
async def test_a_stranded_claim_is_taken_over_by_the_other_manager(store_config, tmp_path):
    """A manager that stops mid-claim does not keep the run to itself."""
    workspace = Workspace.from_config(workspace_dir=tmp_path / "workspace").ensure()
    ran: dict[str, list[str]] = {}
    done = asyncio.Event()
    done.set()  # this agent does not need company
    first = await _manager(
        store_config, workspace, "worker-a", TogetherAgent(ran, done, 1), lease_seconds=1
    )
    second = await _manager(
        store_config, workspace, "worker-b", TogetherAgent(ran, done, 1), lease_seconds=60
    )
    try:
        await first.register_task(
            task_id="task",
            agent_id="agent",
            query="stranded work",
            schedule={"type": "manual"},
            retry_policy={"max_retries": 2, "initial_delay_seconds": 0},
        )
        run = await first.run_now("task")

        # The first manager claims it and then stops without finishing: the
        # claim is left behind with a lease of one second.
        claimed = await first.task_store.claim_run(run.run_id, "worker-a", lease_seconds=1)
        assert claimed.lease_owner == "worker-a"
        await first.shutdown()

        # Wait for the lease to lapse, not for a length of time: a loaded
        # machine makes a fixed sleep a coin toss.
        deadline = time.monotonic() + 30
        while time.monotonic() < deadline:
            if await second.task_store.list_expired_leases(datetime.now(timezone.utc)):
                break
            await asyncio.sleep(0.1)
        else:  # pragma: no cover - only on a machine that has stopped
            raise AssertionError("the claim's lease never expired")
        await second.start()
        recovered = await second.run_until_terminal(run.run_id, timeout_seconds=60)

        assert recovered.status == RunStatus.COMPLETED
        assert recovered.lease_owner is None
        assert ran, "the run never executed after being taken over"
    finally:
        await second.shutdown()


@pytest.mark.asyncio
async def test_servers_that_start_in_the_same_moment_all_start(store_config, tmp_path):
    """Each saves the same agent and task for the first time. On PostgreSQL the
    one whose insert came second died with an IntegrityError (2026-12-30)."""
    workspace = Workspace.from_config(workspace_dir=tmp_path / "workspace").ensure()
    agent = TogetherAgent({}, asyncio.Event(), 1)
    managers = [BackgroundAgentManager(task_store=store_config, workspace=workspace) for _ in range(6)]
    try:
        await asyncio.gather(*(manager.initialize() for manager in managers))
        for round_ in range(5):
            agent_id = f"steward{round_}"

            async def begin(manager):
                await manager.register_agent(agent_id, agent, replace=True)
                await manager.register_task(
                    task_id=f"t{round_}", agent_id=agent_id, query="q",
                    schedule={"type": "interval", "seconds": 3600}, replace=True,
                )
                await manager.stop_agent(agent_id, reason="all at once")

            await asyncio.gather(*(begin(manager) for manager in managers))
            assert (await managers[0].task_store.get_schedule_state(f"t{round_}")).next_due_at is not None
    finally:
        for manager in managers:
            await manager.shutdown()


@pytest.mark.asyncio
@pytest.mark.parametrize("policy", ["skip_if_running", "cancel_previous"])
async def test_of_runs_queued_in_the_same_moment_one_works(store_config, tmp_path, policy):
    """A schedule and a message queued a goal's run within 5 ms. On PostgreSQL
    neither saw the other's, and two workers did the same work side by side."""
    workspace = Workspace.from_config(workspace_dir=tmp_path / "workspace").ensure()
    agent = TogetherAgent({}, asyncio.Event(), 1)
    managers = [BackgroundAgentManager(task_store=store_config, workspace=workspace) for _ in range(6)]
    try:
        for manager in managers:
            await manager.initialize()
            await manager.register_agent("steward", agent, replace=True)
        for round_ in range(8):
            task_id = f"t{round_}"
            await managers[0].register_task(
                task_id=task_id, agent_id="steward", query="q", schedule={"type": "manual"}, overlap_policy=policy
            )
            await asyncio.gather(*(manager.run_now(task_id) for manager in managers))
            runs = await managers[0].list_runs(task_id=task_id)
            assert len(runs) == 6
            goes_on = [run for run in runs if run.status == RunStatus.QUEUED and run.cancel_requested_at is None]
            assert len(goes_on) == 1, [(run.status.value, run.cancel_requested_at) for run in runs]
    finally:
        for manager in managers:
            await manager.shutdown()


def _a_run(task_id, **known):
    return BackgroundRun(
        task_id=task_id, agent_id="steward", session_id="s", query_snapshot="q", workspace_path="w", **known
    )


async def _stores_with_a_task(config, tmp_path, count, **task):
    managers = [
        BackgroundAgentManager(
            task_store=config, workspace=Workspace.from_config(workspace_dir=tmp_path / "workspace").ensure()
        )
        for _ in range(count)
    ]
    for manager in managers:
        await manager.initialize()
        await manager.register_agent("steward", TogetherAgent({}, asyncio.Event(), 1), replace=True)
    await managers[0].register_task(task_id="t", agent_id="steward", query="q", **task)
    return managers, [manager.task_store for manager in managers]


@pytest.mark.asyncio
async def test_an_event_that_reaches_every_server_at_once_makes_one_run(store_config, tmp_path):
    """Each server looked, found no run of it yet, and queued its own."""
    managers, stores = await _stores_with_a_task(
        store_config, tmp_path, 6, schedule={"type": "manual"}, overlap_policy="queue_next"
    )
    try:
        for number in range(8):
            seen = [_a_run("t", trigger_type=TriggerType.EVENT, occurrence_id=f"event-{number}") for _ in stores]
            made = await asyncio.gather(
                *(store.create_event_run_idempotent(run, OverlapPolicy.QUEUE_NEXT) for store, run in zip(stores, seen))
            )
            assert [new for _, new in made].count(True) == 1
            assert len({run.run_id for run, _ in made}) == 1
        assert len(await managers[0].list_runs(task_id="t")) == 8
    finally:
        for manager in managers:
            await manager.shutdown()


@pytest.mark.asyncio
async def test_a_schedule_goes_on_after_a_write_that_failed(store_config, tmp_path):
    """MongoDB has no transaction here: the run was saved, the write that moves
    the schedule on wasn't, and every later look found the run and left it so."""
    if store_config["backend"] != "mongodb":
        pytest.skip("the other stores write both at once")
    managers, (store,) = await _stores_with_a_task(
        store_config, tmp_path, 1, schedule={"type": "interval", "seconds": 60}
    )
    try:
        state = await store.get_schedule_state("t")
        later = state.next_due_at + timedelta(seconds=60)
        due = {"trigger_type": TriggerType.INTERVAL, "occurrence_id": "o1", "due_at": state.next_due_at}
        run, again = _a_run("t", **due), _a_run("t", **due)
        await store.create_run_with_overlap_guard(run, OverlapPolicy.SKIP_IF_RUNNING)
        for _ in range(2):
            made = await store.dispatch_scheduled_run(
                again, OverlapPolicy.SKIP_IF_RUNNING, state.schedule_revision, later
            )
            assert made.run_id == run.run_id
            moved = (await store.get_schedule_state("t")).next_due_at
            assert abs((moved - later).total_seconds()) < 0.01
    finally:
        await managers[0].shutdown()


@pytest.mark.asyncio
async def test_a_task_registered_again_keeps_its_new_time(store_config, tmp_path):
    """Between the due run and the write that moves the schedule on, on MongoDB:
    the old time was written over the new one."""
    if store_config["backend"] != "mongodb":
        pytest.skip("the other stores write both at once")
    managers, (store,) = await _stores_with_a_task(
        store_config, tmp_path, 1, schedule={"type": "interval", "seconds": 60}
    )
    try:
        state, create = await store.get_schedule_state("t"), store.create_run_with_overlap_guard

        async def and_registered_again(run, policy):
            made = await create(run, policy)
            await managers[0].register_task(
                task_id="t", agent_id="steward", query="q", replace=True, schedule={"type": "interval", "seconds": 86400}
            )
            return made

        store.create_run_with_overlap_guard = and_registered_again
        due = _a_run("t", trigger_type=TriggerType.INTERVAL, occurrence_id="o1", due_at=state.next_due_at)
        await store.dispatch_scheduled_run(
            due, OverlapPolicy.SKIP_IF_RUNNING, state.schedule_revision, state.next_due_at + timedelta(seconds=60)
        )
        left = (await store.get_schedule_state("t")).next_due_at - state.next_due_at
        assert left > timedelta(hours=20)
    finally:
        await managers[0].shutdown()


@pytest.mark.asyncio
@pytest.mark.parametrize("holds", ["a task", "a run that lost its worker", "a late schedule"])
async def test_a_server_that_froze_with_a_row_in_its_hands_holds_up_nobody_else(store_config, tmp_path, holds):
    if not str(store_config.get("url")).startswith("postgres"):
        pytest.skip("PostgreSQL's row locks have no end of their own")
    from sqlalchemy import text

    managers, (store,) = await _stores_with_a_task(
        store_config, tmp_path, 1, schedule={"type": "interval", "seconds": 1}
    )
    (manager,) = managers
    await manager.register_task(
        task_id="other", agent_id="steward", query="q", schedule={"type": "interval", "seconds": 1}
    )
    if holds == "a late schedule":
        # It is moved on without a run, which waited without an end.
        await manager.register_task(
            task_id="t", agent_id="steward", query="q", replace=True,
            schedule={"type": "interval", "seconds": 3, "misfire_policy": "skip_missed"},
        )
        state = await store.get_schedule_state("t")
        late = state.next_due_at - timedelta(minutes=5)
        await store.save_schedule_state(state.model_copy(update={"next_due_at": late}))
    if holds == "a run that lost its worker":
        await store.create_run_with_overlap_guard(
            _a_run("t", trigger_type=TriggerType.MANUAL), OverlapPolicy.SKIP_IF_RUNNING
        )
        await store.claim_next_run("dead", 0)
    with store._engine.connect() as frozen:
        tables = store._tables
        table = {"a task": tables.tasks, "a late schedule": tables.schedules}.get(holds, tables.runs).name
        frozen.execute(text(f"select * from {table} where task_id = 't' for update"))
        await manager.start()
        try:
            async def goes_on():
                while len(await manager.list_runs(task_id="other")) < 3:
                    await asyncio.sleep(0.1)

            await asyncio.wait_for(goes_on(), 15)
            assert not any(run.finished_at for run in await manager.list_runs(task_id="t") if run.status != RunStatus.SKIPPED)
            frozen.rollback()

            async def is_back():
                while not any(run.status == RunStatus.COMPLETED for run in await manager.list_runs(task_id="t")):
                    await asyncio.sleep(0.1)

            await asyncio.wait_for(is_back(), 10)
        finally:
            frozen.rollback()
            await manager.shutdown()
