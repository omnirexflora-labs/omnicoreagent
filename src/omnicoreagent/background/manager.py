"""Durable background execution manager."""

from __future__ import annotations

import asyncio
import time
import warnings
from collections.abc import Callable
from datetime import timedelta
from functools import partial
from typing import Any
from uuid import uuid4

from omnicoreagent.core.learning import Learning
from omnicoreagent.core.logging import logger
from omnicoreagent.core.memory_store.in_memory import InMemoryStore

from omnicoreagent.background.agent_goals import AgentGoals
from omnicoreagent.background.attention import Attendant, Attention
from omnicoreagent.background.agent_specs import resolve_agent, spec_from_agent
from omnicoreagent.background.errors import (
    AgentAlreadyRegisteredError,
    AgentNotFoundError,
    AgentStoppedError,
    RunNotFoundError,
    TaskAlreadyRegisteredError,
    TaskNotFoundError,
)
from omnicoreagent.background.messages import WOKEN_KEY, Messages, SentMessage
from omnicoreagent.background.models import (
    AgentStop,
    SETTLED_RUN_STATUSES,
    TERMINAL_RUN_STATUSES,
    BackgroundAgentSpec,
    BackgroundAttempt,
    BackgroundRun,
    BackgroundTaskSpec,
    Message,
    OverlapPolicy,
    RunStatus,
    WAITING_RUN_STATUSES,
    ScheduleSpec,
    ScheduleType,
    TriggerType,
    coerce_model,
    utc_now,
)
from omnicoreagent.background.between_runs import REMEMBER_KEY, check_can_remember, remembers
from omnicoreagent.background.event_log import BackgroundEventLog
from omnicoreagent.background.failures import PAUSE_KEY, SINCE_KEY, check_pause_after
from omnicoreagent.background.goals import Goals
from omnicoreagent.background.lessons import Lessons
from omnicoreagent.background.run_helpers import (
    build_run,
)
from omnicoreagent.background.scheduler import BackgroundScheduleDispatcher
from omnicoreagent.background.stops import stopped, was_stopped
from omnicoreagent.background.store.base import AbstractTaskStore
from omnicoreagent.background.store.in_memory import InMemoryTaskStore
from omnicoreagent.background.store.router import TaskStoreRouter
from omnicoreagent.background.supervisor import BackgroundSupervisor
from omnicoreagent.background.waiting import (
    RESUMED_AFTER_KEY,
    WAITED_KEY,
    WaitingRuns,
    went_on_without_the_client,
)
from omnicoreagent.background.workspace_io import BackgroundWorkspaceIO
from omnicoreagent.core.runtime import construction
from omnicoreagent.core.telemetry import TelemetryStream
from omnicoreagent.governance.capabilities import (
    background_run_authority_request,
    background_task_authority_request,
)
from omnicoreagent.governance.snapshots import (
    POLICY_SNAPSHOT_METADATA_KEY,
    attach_policy_snapshot,
    require_current_policy_snapshot,
)


_EVENT_REPLAY_TIMEOUT_SECONDS = 2.0
_EVENT_APPEND_TIMEOUT_SECONDS = 2.0
_CLEAN_UP_EVERY_SECONDS = 24 * 60 * 60.0


class BackgroundAgentManager:
    """Facade for durable background execution around OmniCoreAgent."""

    def __init__(
        self,
        task_store: str | dict[str, Any] | AbstractTaskStore | None = None,
        memory_router: Any = None,
        workspace: Any = None,
        telemetry_store: Any = None,
        telemetry_stream: Any = None,
        governance_engine: Any = None,
        worker_id: str | None = None,
        lease_seconds: int = 30,
        run_history_days: int | None = None,
        on_attention: Callable[[Attention], Any] | None = None,
        workers: int = 1,
    ) -> None:
        if isinstance(workers, bool) or not isinstance(workers, int) or workers < 1:
            raise ValueError("workers must be a whole number (1 or more)")
        # How many runs this manager executes at a time. With one, a message to
        # a sleeping agent waits for the run in progress to end.
        self.workers = workers
        self._execute_tasks: list[asyncio.Task] = []
        if run_history_days is not None and (
            isinstance(run_history_days, bool)
            or not isinstance(run_history_days, int)
            or run_history_days < 1
        ):
            raise ValueError("run_history_days must be a whole number of days (1 or more), or None")
        # How long the runs that ended are kept. None, the default, keeps them
        # all: until this existed, nothing removed them.
        self.run_history_days = run_history_days
        self._next_clean_up = 0.0
        self.task_store = TaskStoreRouter.create(task_store)
        self.memory_router = memory_router
        # With no store supplied the manager uses the same durable default as
        # agents, so default agents and their manager share one store.
        self.telemetry_store = telemetry_store or (
            telemetry_stream.store
            if telemetry_stream is not None
            else construction.default_telemetry_store()
        )
        self.telemetry_stream = telemetry_stream or TelemetryStream(
            self.telemetry_store
        )
        if self.telemetry_stream.store is not self.telemetry_store:
            raise ValueError(
                "telemetry_stream.store must be the same object as telemetry_store"
            )
        self.worker_id = worker_id or f"worker_{uuid4().hex}"
        self.lease_seconds = lease_seconds
        self.governance_engine = governance_engine

        self._agents: dict[str, Any] = {}
        self._warned_of: set[str] = set()
        self._running = False
        self._worker_task: asyncio.Task | None = None
        self._stop_event = asyncio.Event()
        self._event_replay_timeout_seconds = _EVENT_REPLAY_TIMEOUT_SECONDS
        self._event_append_timeout_seconds = _EVENT_APPEND_TIMEOUT_SECONDS
        self._workspace_io = BackgroundWorkspaceIO(workspace)
        self._event_log = BackgroundEventLog(
            task_store=self.task_store,
            workspace_io=self._workspace_io,
            telemetry_store=self.telemetry_store,
            replay_timeout_seconds=self._event_replay_timeout_seconds,
            append_timeout_seconds=self._event_append_timeout_seconds,
        )
        self._scheduler = BackgroundScheduleDispatcher(
            task_store=self.task_store,
            event_log=self._event_log,
            governance_engine=self.governance_engine,
            emit_run=self._emit_run,
        )
        self._supervisor = BackgroundSupervisor(
            task_store=self.task_store,
            agents=self._agents,
            worker_id=self.worker_id,
            lease_seconds=self.lease_seconds,
            memory_router=self.memory_router,
            telemetry_store=self.telemetry_store,
            governance_engine=self.governance_engine,
            event_log=self._event_log,
            emit_run=self._emit_run,
        )
        # A started manager ends the waits that are over: a run whose approval or
        # budget is decided, or whose approval expired, is queued again. Set to
        # False, every waiting run is left to ``resume_run``.
        self.resume_decided_runs = True
        self._waiting = WaitingRuns(self)
        # Work that lasts longer than one run: set, read and settle goals here.
        self.goals = Goals(self)
        self._supervisor.goals = self.goals
        # What agents learned: see it, say yes or no, and take it back.
        self.lessons = Lessons(self)
        # Tells the app when a person is needed. Give the function to every
        # process that runs the manager: each saves the news it makes itself.
        self._attendant = Attendant(self, on_attention)
        self._messages = Messages(self)
        self._supervisor.messages = self._messages
        self._supervisor.attendant = self._scheduler.attendant = self._attendant
        self._inline_execution_tasks = self._supervisor.inline_execution_tasks
        self._active_agent_tasks = self._supervisor.active_agent_tasks
        self._events = self._event_log.local_events
        self._event_sequences = self._event_log.event_sequences
        self._event_tasks = self._event_log.event_tasks
        self._initialized = False

    async def register_agent(
        self,
        agent_id: str,
        agent: Any,
        replace: bool = False,
        *,
        creates_goals: bool | AgentGoals | None = None,
        learns: Learning | None = None,
    ) -> BackgroundAgentSpec:
        """Register an agent under ``agent_id`` so tasks can run it; ``replace``
        swaps an existing one. ``creates_goals`` lets it set goals of its own,
        with ``AgentGoals`` for other limits than the usual; None changes
        nothing. ``learns`` has it learn from its own runs (``Learning``). Give it
        each time your program starts: functions are not saved."""
        existing = await self.task_store.get_agent(agent_id)
        if existing and not replace:
            raise AgentAlreadyRegisteredError(f"Agent already registered: {agent_id}")

        adopt_telemetry_store = getattr(agent, "_adopt_telemetry_store", None)
        if callable(adopt_telemetry_store):
            # Lifecycle, attempt, and agent traces must share one store so a
            # background run's family can be reconstructed.
            adopt_telemetry_store(self.telemetry_store)
        spec = spec_from_agent(agent_id, agent)
        if creates_goals is not None:
            self.goals._let_create(agent_id, agent, creates_goals)
        await self.lessons._teach(agent_id, agent, learns)
        if hasattr(agent, "_resume_in_background"):
            agent._resume_in_background = self._supervisor.resume_for_a_client
        if hasattr(agent, "_goals_over_before"):
            agent._goals_over_before = partial(self.goals.sessions_over_before, agent_id)
        self._agents[agent_id] = agent
        await self.task_store.save_agent(spec)
        if any(remembers(task) for task in await self.task_store.list_tasks(agent_id=agent_id)):
            self._warn_if_it_forgets(agent_id)
        await self._maybe_register_reflection(agent_id, agent, replace=replace)
        return spec

    async def _maybe_register_reflection(
        self, agent_id: str, agent: Any, *, replace: bool = False
    ) -> None:
        """Auto-register a nightly ReflectionWorker when workspace_memory is enabled."""
        if getattr(agent, "_is_reflection_worker", False):
            return
        agent_cfg = getattr(agent, "agent_config", None)
        if not isinstance(agent_cfg, dict):
            return
        raw_wm = agent_cfg.get("workspace_memory")
        if not raw_wm:
            return
        from omnicoreagent.core.workspace.memory import WorkspaceMemoryConfig

        wm = WorkspaceMemoryConfig.from_value(raw_wm)
        if not wm.enabled or not wm.reflection_enabled:
            return

        if not (wm.reflection_model_config or getattr(agent, "model_config", None)):
            return
        await self.configure_reflection(agent_id, replace=replace)

    async def configure_reflection(
        self,
        agent_id: str,
        *,
        model_config: dict[str, Any] | None = None,
        config: Any = None,
        schedule: ScheduleSpec | dict[str, Any] | str | None = None,
        query: str | None = None,
        enabled: bool = True,
        replace: bool = True,
    ) -> BackgroundTaskSpec:
        """Create or update the scheduled ``ReflectionWorker`` for ``agent_id``.

        Replaces the auto-registered nightly reflection worker in place when one
        already exists (for example, to swap to a different model, adjust
        ``ReflectionConfig``, or change the cron schedule).
        """
        source_agent = self._agents.get(agent_id)
        if source_agent is None:
            raise AgentNotFoundError(
                f"Source agent must be registered in memory before configuring reflection: {agent_id}"
            )
        if getattr(source_agent, "_is_reflection_worker", False):
            raise ValueError("Cannot configure reflection for a reflection worker")

        from omnicoreagent.core.workspace.memory import WorkspaceMemoryConfig
        from omnicoreagent.reflection import (
            DEFAULT_REFLECTION_QUERY,
            ReflectionConfig,
            build_reflection_agent,
        )

        agent_cfg = getattr(source_agent, "agent_config", None) or {}
        wm = WorkspaceMemoryConfig.from_value(
            agent_cfg.get("workspace_memory") if isinstance(agent_cfg, dict) else None
        )
        refl_model = (
            model_config
            or wm.reflection_model_config
            or getattr(source_agent, "model_config", None)
        )
        if not refl_model:
            raise ValueError(
                f"Cannot configure reflection for {agent_id}: no model_config supplied or found on source agent"
            )
        refl_cfg = (
            config
            if config is not None
            else ReflectionConfig(
                index_file=wm.index_file,
                topics_dir=wm.topics_dir,
                max_runs_per_cycle=wm.reflection_max_runs_per_cycle,
                require_approval=wm.reflection_require_approval,
                max_cost_usd=wm.reflection_max_cost_usd,
                max_memory_lines=wm.max_lines,
                max_memory_bytes=wm.max_bytes,
            )
        )
        if isinstance(schedule, str):
            sched_spec = ScheduleSpec(type=ScheduleType.CRON, expression=schedule)
        elif schedule is not None:
            sched_spec = coerce_model(ScheduleSpec, schedule)
        else:
            sched_spec = ScheduleSpec(
                type=ScheduleType.CRON, expression=wm.reflection_schedule
            )

        refl_id = f"{agent_id}__reflection"
        refl_agent = build_reflection_agent(
            source_agent=source_agent,
            model_config=refl_model,
            config=refl_cfg,
            name=refl_id,
        )
        await self.register_agent(refl_id, refl_agent, replace=replace)
        return await self.register_task(
            task_id=refl_id,
            agent_id=refl_id,
            query=query or DEFAULT_REFLECTION_QUERY,
            schedule=sched_spec,
            enabled=enabled,
            overlap_policy=OverlapPolicy.SKIP_IF_RUNNING,
            metadata={"reflection_for": agent_id},
            replace=replace,
        )

    async def run_reflection(
        self,
        agent_id: str,
        *,
        query: str | None = None,
        model_config: dict[str, Any] | None = None,
        config: Any = None,
        schedule: ScheduleSpec | dict[str, Any] | str | None = None,
        update_scheduled: bool = False,
        wait: bool = False,
        timeout_seconds: float | None = None,
    ) -> BackgroundRun:
        """Fire a reflection cycle immediately for ``agent_id``.

        - With no overrides, queues the existing scheduled ``<agent_id>__reflection``
          task immediately via ``run_now``.
        - With ``update_scheduled=True``, updates the scheduled reflection worker
          in place with the supplied ``model_config`` / ``config`` / ``schedule``
          first, then queues it immediately.
        - With ``model_config`` or ``config`` overrides and
          ``update_scheduled=False`` (default), launches a durable **one-off**
          manual reflection run using those overrides without modifying the
          already-scheduled nightly reflection worker.
        """
        source_agent = self._agents.get(agent_id)
        if source_agent is None:
            raise AgentNotFoundError(
                f"Source agent must be registered in memory before running reflection: {agent_id}"
            )

        has_overrides = any(
            v is not None for v in (model_config, config, schedule)
        )
        refl_id = f"{agent_id}__reflection"

        if update_scheduled:
            await self.configure_reflection(
                agent_id,
                model_config=model_config,
                config=config,
                schedule=schedule,
                query=query,
                replace=True,
            )
            return await self.run_now(
                refl_id, query=query, wait=wait, timeout_seconds=timeout_seconds
            )

        if not has_overrides:
            if await self.task_store.get_task(refl_id) is None:
                await self.configure_reflection(agent_id, replace=True)
            return await self.run_now(
                refl_id, query=query, wait=wait, timeout_seconds=timeout_seconds
            )

        # Launch a durable one-off manual reflection run without touching the
        # already-scheduled nightly reflection worker.
        from omnicoreagent.core.workspace.memory import WorkspaceMemoryConfig
        from omnicoreagent.reflection import (
            DEFAULT_REFLECTION_QUERY,
            ReflectionConfig,
            build_reflection_agent,
        )

        agent_cfg = getattr(source_agent, "agent_config", None) or {}
        wm = WorkspaceMemoryConfig.from_value(
            agent_cfg.get("workspace_memory") if isinstance(agent_cfg, dict) else None
        )
        refl_model = (
            model_config
            or wm.reflection_model_config
            or getattr(source_agent, "model_config", None)
        )
        if not refl_model:
            raise ValueError(
                f"Cannot run reflection for {agent_id}: no model_config supplied or found on source agent"
            )
        refl_cfg = (
            config
            if config is not None
            else ReflectionConfig(
                index_file=wm.index_file,
                topics_dir=wm.topics_dir,
                max_runs_per_cycle=wm.reflection_max_runs_per_cycle,
                require_approval=wm.reflection_require_approval,
                max_cost_usd=wm.reflection_max_cost_usd,
                max_memory_lines=wm.max_lines,
                max_memory_bytes=wm.max_bytes,
            )
        )
        oneshot_id = f"{agent_id}__reflection_manual_{uuid4().hex[:8]}"
        oneshot_agent = build_reflection_agent(
            source_agent=source_agent,
            model_config=refl_model,
            config=refl_cfg,
            name=oneshot_id,
        )
        await self.register_agent(oneshot_id, oneshot_agent, replace=True)
        await self.register_task(
            task_id=oneshot_id,
            agent_id=oneshot_id,
            query=query or DEFAULT_REFLECTION_QUERY,
            schedule=ScheduleSpec(type=ScheduleType.MANUAL),
            overlap_policy=OverlapPolicy.SKIP_IF_RUNNING,
            metadata={"reflection_for": agent_id, "oneshot": True},
            replace=True,
        )
        return await self.run_now(
            oneshot_id, query=query, wait=wait, timeout_seconds=timeout_seconds
        )

    async def register_agent_spec(
        self, spec: BackgroundAgentSpec | dict[str, Any], replace: bool = False
    ) -> BackgroundAgentSpec:
        """Register an agent from a spec (its model, tools and settings) that the
        store keeps, so a new process can rebuild it."""
        agent_spec = coerce_model(BackgroundAgentSpec, spec)
        existing = await self.task_store.get_agent(agent_spec.agent_id)
        if existing and not replace:
            raise AgentAlreadyRegisteredError(
                f"Agent already registered: {agent_spec.agent_id}"
            )
        self._agents.pop(agent_spec.agent_id, None)
        await self.task_store.save_agent(agent_spec)
        return agent_spec

    async def unregister_agent(self, agent_id: str, force: bool = False) -> None:
        """Remove an agent. Refused while it has active runs, unless ``force``."""
        active = await self.task_store.list_active_runs()
        if not force and any(run.agent_id == agent_id for run in active):
            raise AgentAlreadyRegisteredError(f"Agent has active runs: {agent_id}")
        self.lessons._stop_teaching(agent_id, self._agents.pop(agent_id, None))
        await self.task_store.delete_agent(agent_id)

    async def get_agent(self, agent_id: str) -> BackgroundAgentSpec | None:
        """The registered agent's spec, or None."""
        return await self.task_store.get_agent(agent_id)

    async def list_agents(self) -> list[BackgroundAgentSpec]:
        """Every registered agent's spec."""
        return await self.task_store.list_agents()

    async def register_task(
        self,
        spec: BackgroundTaskSpec | dict[str, Any] | None = None,
        *,
        task_id: str | None = None,
        agent_id: str | None = None,
        query: str | None = None,
        schedule: ScheduleSpec | dict[str, Any] | None = None,
        enabled: bool = True,
        timeout_seconds: int | None = None,
        retry_policy: dict[str, Any] | None = None,
        overlap_policy: OverlapPolicy | str | None = None,
        session_policy: dict[str, Any] | None = None,
        workspace_policy: dict[str, Any] | None = None,
        metadata: dict[str, Any] | None = None,
        remember_between_runs: bool | None = None,
        pause_after_failures: int | None = None,
        replace: bool = False,
    ) -> BackgroundTaskSpec:
        """Create a task: which agent runs which query, on what schedule (manual,
        once, interval or cron), with its timeout, retries, overlap, session and
        workspace policies. ``replace`` overwrites an existing one.

        ``remember_between_runs=True`` joins one run to the next. Each run is
        told why it woke, how late it is and how the last run ended; and a tool
        call that an earlier run lost (it was cut off, so nobody knows whether
        it happened) is not repeated blindly. Off by default: a task without it
        runs as it always has.

        ``pause_after_failures=3`` pauses the schedule once 3 runs in a row have
        failed, retries included, and says why in its ``paused_reason``. Off by
        default. ``resume_task`` starts it again, and the count with it."""
        if spec is not None and any([task_id, agent_id, query, schedule]):
            raise ValueError("Pass either spec or task keyword fields, not both")

        task = (
            coerce_model(BackgroundTaskSpec, spec)
            if spec is not None
            else BackgroundTaskSpec(
                task_id=task_id,
                agent_id=agent_id,
                query=query,
                schedule=schedule,
                enabled=enabled,
                timeout_seconds=timeout_seconds,
                retry_policy=retry_policy or {},
                overlap_policy=overlap_policy or OverlapPolicy.SKIP_IF_RUNNING,
                session_policy=session_policy or {},
                workspace_policy=workspace_policy or {},
                metadata=metadata or {},
            )
        )
        if remember_between_runs is not None:
            task = task.model_copy(
                update={"metadata": {**task.metadata, REMEMBER_KEY: remember_between_runs}}
            )
        if pause_after_failures is not None:
            task = task.model_copy(
                update={"metadata": {**task.metadata, PAUSE_KEY: pause_after_failures}}
            )
        check_pause_after(task.metadata.get(PAUSE_KEY))
        check_can_remember(task)
        if not await self.task_store.get_agent(task.agent_id):
            raise AgentNotFoundError(f"Agent not found: {task.agent_id}")
        existing = await self.task_store.get_task(task.task_id)
        if existing and not replace:
            raise TaskAlreadyRegisteredError(f"Task already registered: {task.task_id}")
        if existing and SINCE_KEY in existing.metadata:
            # Programs register their tasks again at each start.
            since = existing.metadata[SINCE_KEY]
            task = task.model_copy(update={"metadata": {SINCE_KEY: since, **task.metadata}})
        if self.governance_engine is not None:
            action = "update" if existing is not None else "create"
            # Replacing a task authorizes the new one under the current policy
            # and binds it to that policy: the old one's snapshot does not
            # matter. Requiring it refused the documented way to re-bind a
            # task a policy change had paused (the 0.5.0rc5 gate).
            await self.governance_engine.authorize(
                background_task_authority_request(task=task, action=action)
            )
            task = task.model_copy(
                update={
                    "metadata": attach_policy_snapshot(
                        task.metadata,
                        self.governance_engine,
                    ),
                    "updated_at": utc_now(),
                }
            )
        await self.task_store.save_task(task)
        if remembers(task):
            self._warn_if_it_forgets(task.agent_id)
        if existing is not None:
            state = await self.task_store.get_schedule_state(task.task_id)
            if state is not None and state.paused and "policy snapshot" in (state.paused_reason or ""):
                # Bound to the current policy now, so the pause the old one
                # caused ends; one a person made stays (the 0.5.0rc6 gate:
                # the re-bound schedule stayed paused for good).
                await self.task_store.set_schedule_paused(task.task_id, False)
        return task

    def _warn_if_it_forgets(self, agent_id: str) -> None:
        """Say so when an agent's work is saved and its memory is not.

        The calls a run lost, what its goal has spent and what it waits for are
        in the agent's memory store, which is in memory unless it is given
        another. The first example of the goals page was set up like that: after
        a crash an email was sent again, and nobody was asked (2026-12-29)."""
        # An agent has no router until it first runs, unless it was given one.
        router = getattr(self._agents.get(agent_id), "memory_router", False)
        forgets = router is None or isinstance(getattr(router, "memory_store", None), InMemoryStore)
        saved = type(self.task_store) is not InMemoryTaskStore
        if saved and forgets and agent_id not in self._warned_of:
            self._warned_of.add(agent_id)
            # Not the log, which is silent until the program sets logging up.
            warnings.warn(
                f"Agent {agent_id!r} keeps its memory in this process, and its tasks in a saved "
                "store. After a restart it won't know which tool calls were cut off, so it can "
                "repeat them, and its goals' budgets start again. Give the agent a saved memory "
                "store too: OmniCoreAgent(memory_router=MemoryRouter('sql'))",
                RuntimeWarning,
                stacklevel=3,
            )

    async def update_task(
        self, task_id: str, patch: dict[str, Any]
    ) -> BackgroundTaskSpec:
        """Change a task: ``patch`` holds the fields to change (query, schedule,
        enabled, timeout_seconds, retry_policy, overlap_policy, ...)."""
        existing = await self.task_store.get_task(task_id)
        if not existing:
            raise TaskNotFoundError(f"Task not found: {task_id}")
        if self.governance_engine is not None:
            require_current_policy_snapshot(
                existing.metadata,
                self.governance_engine,
                surface=f"background task {existing.task_id}",
                required=True,
                capability="background.task.update",
            )
        data = existing.model_dump(mode="python")
        data.update(patch)
        data["updated_at"] = utc_now()
        updated = BackgroundTaskSpec(**data)
        check_can_remember(updated)
        if self.governance_engine is not None:
            await self.governance_engine.authorize(
                background_task_authority_request(task=updated, action="update")
            )
            updated = updated.model_copy(
                update={
                    "metadata": attach_policy_snapshot(
                        updated.metadata,
                        self.governance_engine,
                    ),
                    "updated_at": utc_now(),
                }
            )
        await self.task_store.save_task(updated)
        return updated

    async def delete_task(self, task_id: str, delete_runs: bool = False) -> None:
        """Delete a task; ``delete_runs`` deletes its runs too."""
        await self._may_delete_task(task_id)
        await self.task_store.delete_task(task_id)
        if delete_runs:
            await self.task_store.delete_runs_for_task(task_id)

    async def _may_delete_task(self, task_id: str) -> None:
        existing = await self.task_store.get_task(task_id)
        if self.governance_engine is not None and existing is not None:
            # Removing a task is authorized by the policy in force now, and
            # does not require the task's own policy snapshot to match: a task
            # from an old policy must be removable, or a policy change would
            # orphan it with no way out. Running it is another matter.
            await self.governance_engine.authorize(
                background_task_authority_request(task=existing, action="delete")
            )

    async def get_task(self, task_id: str) -> BackgroundTaskSpec | None:
        """The task, or None."""
        return await self.task_store.get_task(task_id)

    async def list_tasks(self, agent_id: str | None = None) -> list[BackgroundTaskSpec]:
        """Every task, or one agent's."""
        return await self.task_store.list_tasks(agent_id=agent_id)

    async def start(self) -> None:
        """Start the worker loop: it runs due schedules and queued runs until
        ``shutdown``."""
        if self._running:
            return
        await self.initialize()
        # Background runs pay the provider client's import too; the worker
        # loads it once as it starts rather than inside its first task's
        # lease. Not through an agent's connection: that is None until the
        # agent's first run (the 0.5.0rc2 gate).
        from omnicoreagent.core.llm import load_model_client

        await load_model_client()
        self._stop_event.clear()
        self._running = self._supervisor.has_worker = True
        self._worker_task = asyncio.create_task(self._worker_loop())
        if self.workers > 1:
            self._execute_tasks = [
                asyncio.create_task(self._execute_loop()) for _ in range(self.workers)
            ]
        self._attendant.start()
        self.lessons._start()

    async def initialize(self) -> None:
        """Prepare the task store. ``start`` and the first use call it for you."""
        if self._initialized:
            return
        await self.task_store.initialize()
        self._initialized = True

    async def shutdown(self) -> None:
        """Stop the worker loop and the runs it is executing. The next worker goes
        on with them from their last step, as after a crash."""
        self._supervisor.begin_shutdown()
        try:
            await self._shut_down()
        finally:
            # Also where the store's close failed, or the app gave up on us: who
            # waits for a run here would wait for good (a review, 2026-12-30).
            self._supervisor.shutting_down = False  # it can start again
            self._initialized = False

    async def _shut_down(self) -> None:
        if self._running:
            self._running = False
            self._stop_event.set()
        if self._worker_task is not None:
            self._worker_task.cancel()
            try:
                await self._worker_task
            except asyncio.CancelledError:
                pass
            self._worker_task = None
        for task in self._execute_tasks:
            task.cancel()
        await asyncio.gather(*self._execute_tasks, return_exceptions=True)
        self._execute_tasks = []
        await self.lessons._close()
        await self._attendant.close()
        await self._cancel_active_agent_tasks()
        await self._cancel_inline_execution_tasks()
        await self._event_log.cancel_event_tasks()
        await self.task_store.close()

    async def pause_task(self, task_id: str) -> None:
        """Stop scheduling a task; runs already queued or running continue."""
        task = await self.task_store.get_task(task_id)
        if self.governance_engine is not None and task is not None:
            # Pausing, like deleting, is the safe direction under a newer
            # policy and needs no snapshot match; see delete_task.
            await self.governance_engine.authorize(
                background_task_authority_request(task=task, action="pause")
            )
        await self.task_store.set_schedule_paused(task_id, True)

    async def resume_task(self, task_id: str) -> None:
        """Schedule a paused task again."""
        task = await self.task_store.get_task(task_id)
        if self.governance_engine is not None and task is not None:
            require_current_policy_snapshot(
                task.metadata,
                self.governance_engine,
                surface=f"background task {task.task_id}",
                required=True,
                capability="background.task.resume",
            )
            await self.governance_engine.authorize(
                background_task_authority_request(task=task, action="resume")
            )
        await self._count_failures_from_now(task_id)
        await self.task_store.set_schedule_paused(task_id, False)

    async def _count_failures_from_now(self, task_id: str) -> None:
        """Somebody had the task go on: the runs that failed before don't count
        against it any more."""
        task = await self.task_store.get_task(task_id)
        if task is None or not task.metadata.get(PAUSE_KEY):
            return
        since = {SINCE_KEY: utc_now().isoformat()}
        await self.task_store.save_task(
            task.model_copy(update={"metadata": {**task.metadata, **since}})
        )

    async def stop_agent(
        self, agent_id: str, *, reason: str | None = None, wait_seconds: float = 10.0
    ) -> list[dict[str, Any]]:
        """Stop all of an agent's background work: its goals, its schedules and
        the runs in progress. The stop is saved first, so nothing of it starts
        again after a restart, until ``resume_agent``. The agent has no tool to
        undo it.

        Returns the tool calls that the stop cut off, or that were already
        lost: they may have taken effect, and a stop can't call them back. It
        waits up to ``wait_seconds`` for the runs to end. Call it where the
        agent is registered, or the calls can't be read. Runs you start yourself
        with ``agent.run`` are yours to stop."""
        self._sync_services_config()
        if not await self.task_store.get_agent(agent_id):
            raise AgentNotFoundError(f"Agent not found: {agent_id}")
        # Never asked of the policy: a rule that asks about background work
        # would leave a stop waiting for an answer.
        stop = AgentStop(agent_id=agent_id, reason=reason)
        await self.task_store.save_agent_stop(stop)
        tasks = await self.task_store.list_tasks(agent_id=agent_id)
        for task in tasks:
            state = await self.task_store.get_schedule_state(task.task_id)
            if state is not None and not state.paused:
                await self.task_store.set_schedule_paused(
                    task.task_id, True, reason=stopped(stop)
                )
        runs = [
            run for run in await self.task_store.list_active_runs() if run.agent_id == agent_id
        ]
        await self._supervisor.cancel_all(runs, wait_seconds)
        return [
            call for run in runs for call in await self._supervisor.lost_calls_of(run) or []
        ]

    async def resume_agent(self, agent_id: str) -> None:
        """Let a stopped agent's background work go on. A schedule or goal that
        was paused or stopped on its own stays so."""
        await self.task_store.delete_agent_stop(agent_id)
        for task in await self.task_store.list_tasks(agent_id=agent_id):
            state = await self.task_store.get_schedule_state(task.task_id)
            if state is not None and state.paused and was_stopped(state.paused_reason):
                await self.task_store.set_schedule_paused(task.task_id, False)

    async def _refuse_if_stopped(self, agent_id: str) -> None:
        stop = await self.task_store.get_agent_stop(agent_id)
        if stop is not None:
            raise AgentStoppedError(
                f"{stopped(stop)}. Call resume_agent({agent_id!r}) to let it go on"
            )

    async def run_now(
        self,
        task_id: str,
        query: str | None = None,
        wait: bool = False,
        timeout_seconds: float | None = None,
    ) -> BackgroundRun:
        """Queue one run of a task now, optionally with another ``query``. With
        ``wait``, return when it ends or at ``timeout_seconds``. On a manager
        that is not started, and with no ``timeout_seconds``, it also returns
        when an attempt failed and its retry is scheduled for later: the run
        comes back ``queued`` with its ``queued_at``, for a started manager to
        run when it is due. A started manager waits through the backoff. Under the task's overlap policy, a run can come back
        ``skipped`` (another run holds the task) instead of ``queued``."""
        task = await self.task_store.get_task(task_id)
        if not task or not task.enabled:
            raise TaskNotFoundError(f"Task not found: {task_id}")
        created = await self._start_run(task, query or task.query, {})
        if wait and created.status == RunStatus.QUEUED:
            if self._running:
                return await self.wait_for_run(
                    created.run_id,
                    timeout_seconds=timeout_seconds,
                )
            return await self.run_until_terminal(
                created.run_id,
                timeout_seconds=timeout_seconds,
            )
        return created

    async def _start_run(
        self, task: BackgroundTaskSpec, query: str, noted: dict[str, Any]
    ) -> BackgroundRun:
        """Queue a run now, if the policy and the task's overlap policy let it.
        ``noted`` goes on the run's metadata."""
        await self._refuse_if_stopped(task.agent_id)
        if self.governance_engine is not None:
            require_current_policy_snapshot(
                task.metadata,
                self.governance_engine,
                surface=f"background task {task.task_id}",
                required=True,
                capability="background.run.start",
            )
        run = build_run(task, TriggerType.MANUAL, query)
        run = run.model_copy(update={"metadata": {**run.metadata, **noted}})
        if self.governance_engine is not None:
            await self.governance_engine.authorize(
                background_run_authority_request(action="start", run=run, task=task)
            )
            task = task.model_copy(
                update={
                    "metadata": attach_policy_snapshot(
                        task.metadata,
                        self.governance_engine,
                    ),
                    "updated_at": utc_now(),
                }
            )
            await self.task_store.save_task(task)
            run = run.model_copy(
                update={
                    "metadata": {
                        **attach_policy_snapshot(run.metadata, self.governance_engine),
                        "governance_run_start_authorized": True,
                    }
                }
            )
        created = await self.task_store.create_run_with_overlap_guard(
            run, task.overlap_policy
        )
        await self._emit_run(
            "background_run_skipped"
            if created.status == RunStatus.SKIPPED
            else "background_run_queued",
            created,
        )
        return created

    async def send_message(
        self,
        text: str,
        *,
        goal_id: str | None = None,
        task_id: str | None = None,
        sender: str | None = None,
        message_id: str | None = None,
    ) -> SentMessage:
        """Send a message to whoever works on a goal or a task. It is saved
        first, then it finds its way: a run that is under way reads it before its
        next step, one that waits for a person reads it when it goes on, and an
        agent that is asleep is woken. The answer's ``state`` says which.

        ``sender`` is shown to the agent. With a ``message_id`` of your own, the
        same message sent twice arrives once. A message never counts as an
        approval, a budget or an accepted result."""
        if (goal_id is None) == (task_id is None):
            raise ValueError("Say who the message is for: goal_id or task_id")
        given = {"message_id": message_id} if message_id else {}
        if goal_id is not None:
            task_id = (await self.goals.get(goal_id)).task_id
        return await self._messages.send(Message(task_id=task_id, text=text, sender=sender, **given))

    async def _start_for_message(self, task: BackgroundTaskSpec, query: str) -> BackgroundRun:
        return await self._start_run(task, query, {WOKEN_KEY: True})

    async def enqueue_event_run(
        self,
        task_id: str,
        event: Any,
        *,
        query: str | None = None,
        wait: bool = False,
        timeout_seconds: float | None = None,
        stream_entry_id: str | None = None,
    ) -> BackgroundRun:
        """Queue one background run for an external event, once per event id.
        The run, and the memory of which events were seen, survive a restart
        only with a durable ``task_store``.

        Works with any event source (Redis Streams, Kafka, SQS, Temporal, HTTP
        webhooks). Repeated deliveries of the same ``(task_id, event.id)``
        return the existing run rather than spawning a duplicate. Event tracing
        fields (``event_id``, ``topic``, ``correlation_id``, ``causation_id``,
        ``tenant_id``, ``source``) are stored on ``run.metadata['event']`` and
        forwarded into the agent run's telemetry provenance and tags.
        """
        from omnicoreagent.events.models import EventEnvelope

        envelope = (
            event
            if isinstance(event, EventEnvelope)
            else EventEnvelope.model_validate(event)
        )
        task = await self.task_store.get_task(task_id)
        if not task or not task.enabled:
            raise TaskNotFoundError(f"Task not found: {task_id}")
        await self._refuse_if_stopped(task.agent_id)
        if self.governance_engine is not None:
            require_current_policy_snapshot(
                task.metadata,
                self.governance_engine,
                surface=f"background task {task.task_id}",
                required=True,
                capability="background.run.start",
            )
        run_query = query if query is not None else envelope.default_query()
        occurrence_id = f"event:{envelope.id}"
        run = build_run(
            task,
            TriggerType.EVENT,
            run_query,
            occurrence_id=occurrence_id,
        )
        event_meta = envelope.metadata_dict(stream_entry_id=stream_entry_id)
        run = run.model_copy(
            update={"metadata": {**run.metadata, "event": event_meta}}
        )
        if self.governance_engine is not None:
            await self.governance_engine.authorize(
                background_run_authority_request(action="start", run=run, task=task)
            )
            task = task.model_copy(
                update={
                    "metadata": attach_policy_snapshot(
                        task.metadata,
                        self.governance_engine,
                    ),
                    "updated_at": utc_now(),
                }
            )
            await self.task_store.save_task(task)
            run = run.model_copy(
                update={
                    "metadata": {
                        **attach_policy_snapshot(run.metadata, self.governance_engine),
                        "governance_run_start_authorized": True,
                    }
                }
            )
        stored, created = await self.task_store.create_event_run_idempotent(
            run, task.overlap_policy
        )
        if created:
            await self._emit_run(
                "background_run_skipped"
                if stored.status == RunStatus.SKIPPED
                else "background_run_queued",
                stored,
            )
        if wait and stored.status == RunStatus.QUEUED:
            if self._running:
                return await self.wait_for_run(
                    stored.run_id,
                    timeout_seconds=timeout_seconds,
                )
            return await self.run_until_terminal(
                stored.run_id,
                timeout_seconds=timeout_seconds,
            )
        return stored

    async def run_until_terminal(
        self,
        run_id: str,
        timeout_seconds: float | None = None,
        poll_interval_seconds: float = 0.05,
    ) -> BackgroundRun:
        """Execute a queued run in this process and return it when it ends, or at
        ``timeout_seconds``."""
        self._sync_services_config()
        return await self._supervisor.run_until_terminal(
            run_id,
            timeout_seconds=timeout_seconds,
            poll_interval_seconds=poll_interval_seconds,
        )

    def _get_or_start_inline_execution_task(self, run_id: str) -> asyncio.Task:
        self._sync_services_config()
        return self._supervisor.get_or_start_inline_execution_task(run_id)

    async def _cancel_inline_execution_tasks(self) -> None:
        await self._supervisor.cancel_inline_execution_tasks()

    async def _cancel_active_agent_tasks(self) -> None:
        await self._supervisor.cancel_active_agent_tasks()

    async def wait_for_run(
        self,
        run_id: str,
        timeout_seconds: float | None = None,
        poll_interval_seconds: float = 0.05,
    ) -> BackgroundRun:
        """Wait for one specific run to become terminal without executing work.
        When this manager shuts down meanwhile it returns the run as it is, and so
        it does for a run that its shutdown had put back: one that is ``queued``
        goes on with the next worker."""
        deadline = (
            asyncio.get_running_loop().time() + timeout_seconds
            if timeout_seconds and timeout_seconds > 0
            else None
        )
        shutdowns = self._supervisor.shutdowns - self._supervisor.shutting_down
        while True:
            latest = await self._supervisor.read_run_around_a_shutdown(run_id, deadline)
            if not latest:
                raise RunNotFoundError(f"Run not found: {run_id}")
            if latest.status in SETTLED_RUN_STATUSES:
                return latest
            put_back = (
                not self._running and latest.status == RunStatus.QUEUED
                and self._supervisor.put_back.get(run_id) == latest.attempt
            )
            if (self._supervisor.shutdowns != shutdowns or put_back) and not self._supervisor.shutting_down:
                return latest  # nobody here goes on with it
            if deadline is not None and asyncio.get_running_loop().time() >= deadline:
                return latest
            sleep_seconds = poll_interval_seconds
            if deadline is not None:
                remaining = deadline - asyncio.get_running_loop().time()
                if remaining <= 0:
                    return latest
                sleep_seconds = min(sleep_seconds, remaining)
            await asyncio.sleep(max(sleep_seconds, 0.001))

    async def cancel_run(self, run_id: str) -> None:
        """Cancel a queued, running or waiting run."""
        self._sync_services_config()
        run = await self.task_store.get_run(run_id)
        if run is not None:
            if self.governance_engine is None:
                if POLICY_SNAPSHOT_METADATA_KEY in run.metadata:
                    require_current_policy_snapshot(
                        run.metadata,
                        None,
                        surface=f"background run {run.run_id}",
                    )
            else:
                require_current_policy_snapshot(
                    run.metadata,
                    self.governance_engine,
                    surface=f"background run {run.run_id}",
                    required=True,
                )
                await self.governance_engine.authorize(
                    background_run_authority_request(action="cancel", run=run)
                )
        await self._supervisor.cancel_run(run_id)

    async def resume_run(self, run_id: str) -> BackgroundRun:
        """Queue a run that was waiting for an approval or a budget, once that is
        decided (``agent.resolve_approval``, ``agent.grant_budget`` or
        ``agent.deny_budget``). Its next attempt continues the
        same durable run instead of starting over. A started manager does this by
        itself a few seconds after the decision, and when an approval expires;
        a run that went on that way is returned as it is."""
        self._sync_services_config()
        run = await self.task_store.get_run(run_id)
        if run is None:
            raise RunNotFoundError(f"Run not found: {run_id}")
        if went_on_without_the_client(run):
            return run
        if run.status not in WAITING_RUN_STATUSES:
            raise ValueError(
                f"Run {run_id} is {run.status.value}; only a run in awaiting_approval "
                "or awaiting_budget can be resumed"
            )
        # A client may have gone on with it, and its process died.
        record = await self._supervisor.checkpoint_of(run)
        if record is not None and await self._supervisor.as_its_record_says(run, record):
            return await self.task_store.get_run(run_id) or run
        return await self._requeue_waiting(run)

    async def _requeue_waiting(
        self, run: BackgroundRun, *, resumed_after: str | None = None
    ) -> BackgroundRun:
        """Queue a waiting run. ``resumed_after`` is the decision a worker found
        (approved, denied, granted, expired or mixed); None is a client's call."""
        if self.governance_engine is not None:
            require_current_policy_snapshot(
                run.metadata,
                self.governance_engine,
                surface=f"background run {run.run_id}",
                required=True,
            )
            await self.governance_engine.authorize(
                background_run_authority_request(action="start", run=run)
            )
        noted = {} if resumed_after is None else {RESUMED_AFTER_KEY: resumed_after}
        patch = {"metadata": {**run.metadata, **noted, WAITED_KEY: run.status.value}}
        queued = await self.task_store.transition_run(
            run.run_id, set(WAITING_RUN_STATUSES), RunStatus.QUEUED, patch, None, None
        )
        await self._emit_run("background_run_queued", queued, **noted)
        return queued

    async def recover_expired_runs(self) -> None:
        """Take back runs whose worker stopped renewing its lease (a process that
        died), so they retry or fail."""
        self._sync_services_config()
        await self._supervisor.recover_expired_runs()

    async def _recover_expired_run(self, run: BackgroundRun) -> None:
        self._sync_services_config()
        await self._supervisor.recover_expired_run(run)

    async def prune_runs(self, days: int | None = None) -> int:
        """Remove the runs that ended more than ``days`` days ago
        (``run_history_days`` when not given), with their attempts, and return
        how many. A run that is queued, running or waiting is never removed,
        and nor are the files a run wrote. A started manager does this once a
        day when ``run_history_days`` is set."""
        days = self.run_history_days if days is None else days
        if days is None:
            return 0
        return await self.task_store.delete_finished_runs(utc_now() - timedelta(days=days))

    async def _clean_up_when_due(self) -> None:
        """``prune_runs``, from the worker loop, once a day. It never stops the
        loop: a clean-up that fails is said, and tried again the next day."""
        now = time.monotonic()
        if self.run_history_days is None or now < self._next_clean_up:
            return
        self._next_clean_up = now + _CLEAN_UP_EVERY_SECONDS
        try:
            removed = await self.prune_runs()
        except Exception as exc:
            logger.warning(f"Could not remove old background runs: {type(exc).__name__}: {exc}")
            return
        if removed:
            logger.info(f"Removed {removed} background run(s) older than {self.run_history_days} days")

    async def get_run(self, run_id: str) -> BackgroundRun | None:
        """The run: its status, attempts count, timings, result preview and error."""
        return await self.task_store.get_run(run_id)

    async def list_runs(
        self, task_id: str | None = None, status: str | RunStatus | None = None
    ) -> list[BackgroundRun]:
        """Runs, optionally one task's, optionally in one status."""
        run_status = RunStatus(status) if isinstance(status, str) else status
        return await self.task_store.list_runs(task_id=task_id, status=run_status)

    async def list_attempts(self, run_id: str) -> list[BackgroundAttempt]:
        """Every attempt of a run, with how each ended."""
        return await self.task_store.list_attempts(run_id)

    async def get_task_status(self, task_id: str) -> dict[str, Any]:
        """A task with its schedule state, active runs and a count of its runs by
        status."""
        task = await self.task_store.get_task(task_id)
        if not task:
            raise TaskNotFoundError(f"Task not found: {task_id}")
        schedule_state = await self.task_store.get_schedule_state(task_id)
        runs = await self.task_store.list_runs(task_id=task_id)
        active = [run for run in runs if run.status not in TERMINAL_RUN_STATUSES]
        status_counts = {status.value: 0 for status in RunStatus}
        for run in runs:
            status_counts[run.status.value] += 1
        latest_run = runs[-1] if runs else None
        return {
            "task_id": task_id,
            "agent_id": task.agent_id,
            "enabled": task.enabled,
            "schedule": task.schedule.model_dump(mode="json"),
            "schedule_state": (
                schedule_state.model_dump(mode="json") if schedule_state else None
            ),
            "runs": len(runs),
            "active_runs": len(active),
            "status_counts": status_counts,
            "latest_run": latest_run.model_dump(mode="json") if latest_run else None,
        }

    async def get_manager_status(self) -> dict[str, Any]:
        """Agents, tasks, active runs and run counts by status, for this manager's
        store."""
        agents = await self.task_store.list_agents()
        tasks = await self.task_store.list_tasks()
        runs = await self.task_store.list_runs()
        active = [run for run in runs if run.status not in TERMINAL_RUN_STATUSES]
        status_counts = {status.value: 0 for status in RunStatus}
        for run in runs:
            status_counts[run.status.value] += 1
        return {
            "running": self._running,
            "initialized": self._initialized,
            "worker_id": self.worker_id,
            "lease_seconds": self.lease_seconds,
            "agents": len(agents),
            "tasks": len(tasks),
            "runs": len(runs),
            "active_runs": len(active),
            "status_counts": status_counts,
        }

    async def get_run_events(self, run_id: str) -> list[dict[str, Any]]:
        """The run's lifecycle events (queued, claimed, started, completed, ...),
        in order."""
        run = await self.task_store.get_run(run_id)
        if not run:
            return []
        self._sync_event_log_config()
        return await self._event_log.get_run_events(run)

    async def get_run_workspace(self, run_id: str) -> dict[str, Any]:
        """Return the durable workspace location and visible files for a run."""
        run = await self.task_store.get_run(run_id)
        if not run:
            raise RunNotFoundError(f"Run not found: {run_id}")

        return self._workspace_io.run_files(run)

    def _end_if_shutting_down(self) -> None:
        """In a loop, for a cancellation. One that nobody asked of the loop came
        out of a run: a stop whose bookkeeping met an error of the store, or an
        agent's own code. It ended the worker for good, and nothing ran in that
        process again (a review, 2026-12-30)."""
        if self._stop_event.is_set() or asyncio.current_task().cancelling():
            raise asyncio.CancelledError
        logger.warning("A run was cancelled from inside; the background worker goes on")

    async def _worker_loop(self) -> None:
        while not self._stop_event.is_set():
            try:
                await self.recover_expired_runs()
                await self._waiting.look()
                await self.goals.look()
                await self._messages.look()
                dispatched = await self._dispatch_due_schedules()
                did_work = self.workers == 1 and await self._execute_one()
                await self._clean_up_when_due()
            except asyncio.CancelledError:
                self._end_if_shutting_down()
                dispatched = did_work = False
            except Exception as exc:
                # The loop goes on; what stopped this turn is said, not lost.
                logger.warning(f"Background worker loop: {type(exc).__name__}: {exc}")
                dispatched = False
                did_work = False
            if not dispatched and not did_work:
                await asyncio.sleep(0.05)

    async def _execute_loop(self) -> None:
        """One of several workers: it only executes runs, and the worker loop
        goes on looking after schedules, goals and messages meanwhile."""
        while not self._stop_event.is_set():
            try:
                did_work = await self._execute_one()
            except asyncio.CancelledError:
                self._end_if_shutting_down()
                did_work = False
            except Exception as exc:
                logger.warning(f"Background worker: {type(exc).__name__}: {exc}")
                did_work = False
            if not did_work:
                await asyncio.sleep(0.05)

    async def _dispatch_due_schedules(self, limit: int = 25) -> bool:
        self._sync_services_config()
        return await self._scheduler.dispatch_due_schedules(limit=limit)

    async def _execute_one(self) -> bool:
        self._sync_services_config()
        return await self._supervisor.execute_one()

    async def _execute_run(self, run_id: str) -> bool:
        self._sync_services_config()
        return await self._supervisor.execute_run(run_id)

    async def _release_claimed_before_start(self, run_id: str) -> None:
        self._sync_services_config()
        await self._supervisor.release_claimed_before_start(run_id)

    async def _run_claimed(self, claimed: BackgroundRun) -> None:
        self._sync_services_config()
        await self._supervisor.run_claimed(claimed)

    async def _run_agent_with_run_context(
        self,
        *,
        agent: Any,
        query: str,
        run: BackgroundRun,
        timeout_seconds: int | None,
        attempt: BackgroundAttempt | None = None,
    ) -> Any:
        return await self._supervisor.run_agent_with_run_context(
            agent=agent,
            query=query,
            run=run,
            timeout_seconds=timeout_seconds,
            attempt=attempt,
        )

    async def _handle_attempt_failure(
        self,
        task: BackgroundTaskSpec,
        run: BackgroundRun,
        attempt: BackgroundAttempt,
        reason: str,
        exc: BaseException,
    ) -> None:
        self._sync_services_config()
        await self._supervisor.handle_attempt_failure(task, run, attempt, reason, exc)

    async def _mark_terminal(
        self, run: BackgroundRun, status: RunStatus, error: str | None
    ) -> None:
        self._sync_services_config()
        await self._supervisor.mark_terminal(run, status, error)

    async def _heartbeat_until_finished(
        self, run_id: str, lease_token: str | None
    ) -> None:
        self._sync_services_config()
        await self._supervisor.heartbeat_until_finished(run_id, lease_token)

    async def _refresh_run_lease(self, run_id: str, lease_token: str) -> bool:
        self._sync_services_config()
        return await self._supervisor.refresh_run_lease(run_id, lease_token)

    async def _drain_cancelled_task(self, task: asyncio.Task) -> None:
        await self._supervisor.drain_cancelled_task(task)

    async def _resolve_agent(self, agent_id: str) -> Any | None:
        return await resolve_agent(
            agent_id=agent_id,
            agents=self._agents,
            task_store=self.task_store,
            memory_router=self.memory_router,
            telemetry_store=self.telemetry_store,
        )

    async def _emit_run(
        self, event_name: str, run: BackgroundRun, **extra_payload: Any
    ) -> None:
        self._sync_event_log_config()
        await self._event_log.emit_run(event_name, run, **extra_payload)

    async def _emit(self, event_name: str, **payload: Any) -> None:
        self._sync_event_log_config()
        await self._event_log.emit(event_name, **payload)

    async def _drain_event_tasks(self, run_id: str) -> None:
        self._sync_event_log_config()
        await self._event_log.drain_event_tasks(run_id)

    async def _cancel_event_tasks(self) -> None:
        self._sync_event_log_config()
        await self._event_log.cancel_event_tasks()

    async def _write_run_snapshot(self, run: BackgroundRun) -> None:
        await self._event_log.write_run_snapshot(run)

    async def _write_run_event(self, event: dict[str, Any]) -> None:
        await self._event_log.write_run_event(event)

    @staticmethod
    def _prepare_event_trace(events: list[dict[str, Any]]) -> list[dict[str, Any]]:
        return BackgroundEventLog.prepare_event_trace(events)

    def _resolve_workspace(self) -> Any | None:
        return self._workspace_io.resolve()

    def _read_workspace_events(self, workspace_path: str) -> list[dict[str, Any]]:
        return self._workspace_io.read_events(workspace_path)

    def _sync_services_config(self) -> None:
        self._sync_event_log_config()
        self._supervisor.worker_id = self.worker_id
        self._supervisor.memory_router = self.memory_router
        self._supervisor.lease_seconds = self.lease_seconds
        self._supervisor.governance_engine = self.governance_engine
        self._scheduler.governance_engine = self.governance_engine

    def _sync_event_log_config(self) -> None:
        self._event_log.replay_timeout_seconds = self._event_replay_timeout_seconds
        self._event_log.append_timeout_seconds = self._event_append_timeout_seconds
