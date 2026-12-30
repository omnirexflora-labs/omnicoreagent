"""Bridge Redis Streams triggers into OmniCoreAgent durable background runs."""

from __future__ import annotations

from collections.abc import Callable

from omnicoreagent.background.errors import AgentStoppedError, TaskNotFoundError
from omnicoreagent.background.manager import BackgroundAgentManager
from omnicoreagent.background.models import BackgroundRun
from omnicoreagent.events.models import (
    EventEnvelope,
    PermanentEventError,
    TriggerConfig,
)
from omnicoreagent.events.redis_trigger import RedisStreamTrigger, SubscriptionHandle
from omnicoreagent.governance.errors import GovernanceError

QueryBuilder = Callable[[EventEnvelope], str]


class EventRunBridge:
    """Connect ``RedisStreamTrigger`` subscriptions to ``BackgroundAgentManager``.

    Each incoming event is converted into an idempotent durable background run
    via ``manager.enqueue_event_run(...)``. Because Redis ``XACK`` runs as soon
    as the durable run is persisted in the task store, the agent can freely
    pause for human approval or budget top-ups without triggering Redis pending
    reclaims; ``BackgroundAgentManager`` owns execution, checkpoints, and
    recovery from that point onward.
    """

    def __init__(
        self,
        *,
        trigger: RedisStreamTrigger,
        manager: BackgroundAgentManager,
    ) -> None:
        self.trigger = trigger
        self.manager = manager

    async def bind(
        self,
        *,
        topic: str,
        task_id: str,
        group: str | None = None,
        consumer: str | None = None,
        config: TriggerConfig | None = None,
        query_builder: QueryBuilder | None = None,
    ) -> SubscriptionHandle:
        """Subscribe ``task_id`` to ``topic`` and dispatch each event as a durable run."""
        resolved_group = group or f"{self.trigger.group_prefix}:{topic}:{task_id}"

        async def _dispatch(event: EventEnvelope, entry_id: str) -> BackgroundRun:
            query: str | None = None
            if query_builder is not None:
                try:
                    query = query_builder(event)
                except (KeyError, TypeError, ValueError) as exc:
                    raise PermanentEventError(
                        f"query_builder rejected event {event.id}: {exc}"
                    ) from exc
            try:
                return await self.manager.enqueue_event_run(
                    task_id,
                    event,
                    query=query,
                    stream_entry_id=entry_id,
                )
            except (AgentStoppedError, TaskNotFoundError, GovernanceError) as exc:
                # Retrying a stopped agent, an unknown/disabled task or a policy denial cannot
                # succeed; route straight to the dead-letter stream.
                raise PermanentEventError(str(exc)) from exc

        return await self.trigger.subscribe(
            topic=topic,
            handler=_dispatch,
            group=resolved_group,
            consumer=consumer,
            config=config,
        )
