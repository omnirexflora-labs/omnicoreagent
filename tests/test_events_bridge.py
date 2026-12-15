"""End-to-end tests for Unit E4: EventRunBridge connecting RedisStreamTrigger to BackgroundAgentManager."""

from __future__ import annotations

import asyncio
import time
from typing import Any

import pytest

from omnicoreagent.background.manager import BackgroundAgentManager
from omnicoreagent.background.models import (
    BackgroundTaskSpec,
    OverlapPolicy,
    RunStatus,
    ScheduleSpec,
    ScheduleType,
    TriggerType,
)
from omnicoreagent.events import (
    EventEnvelope,
    EventRunBridge,
    RedisStreamTrigger,
    TriggerConfig,
)
from omnicoreagent.governance import GovernanceEngine, PolicyEnvelope
from test_events_redis_trigger import FakeAsyncRedisStreams


class _ApprovalPausingAgent:
    """Agent stub that pauses on awaiting_approval on first call and completes on resume."""

    def __init__(self) -> None:
        self.calls: list[dict[str, Any]] = []
        self._approved: set[str] = set()

    async def run(
        self,
        query: str,
        session_id: str | None = None,
        run_id: str | None = None,
        tags: list[str] | None = None,
        provenance: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        self.calls.append(
            {
                "query": query,
                "session_id": session_id,
                "run_id": run_id,
                "tags": tags,
                "provenance": provenance,
            }
        )
        if run_id in self._approved:
            return {
                "status": "success",
                "run_id": run_id,
                "response": f"restarted payments for {run_id}",
            }
        return {
            "status": "awaiting_approval",
            "run_id": run_id,
            "approvals": [
                {
                    "approval_id": f"appr_{run_id}",
                    "tool_name": "restart_service",
                    "arguments": {"service": "payments"},
                }
            ],
        }

    def approve(self, run_id: str) -> None:
        self._approved.add(run_id)


async def _wait_until(predicate, timeout: float = 3.0) -> None:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return
        await asyncio.sleep(0.01)
    raise AssertionError("Timed out waiting for condition")


def _task(task_id: str = "ops-incident") -> BackgroundTaskSpec:
    return BackgroundTaskSpec(
        task_id=task_id,
        agent_id="steward",
        query="fallback",
        schedule=ScheduleSpec(type=ScheduleType.MANUAL),
        overlap_policy=OverlapPolicy.ALLOW_PARALLEL,
    )


@pytest.mark.asyncio
async def test_event_run_bridge_acks_on_enqueue_pauses_for_approval_and_resumes():
    redis = FakeAsyncRedisStreams()
    agent = _ApprovalPausingAgent()
    manager = BackgroundAgentManager(task_store="in_memory")
    await manager.start()
    try:
        await manager.register_agent("steward", agent)
        await manager.register_task(_task())

        async with RedisStreamTrigger(client=redis) as trigger:
            bridge = EventRunBridge(trigger=trigger, manager=manager)
            sub = await bridge.bind(
                topic="incident.created",
                task_id="ops-incident",
                config=TriggerConfig(block_ms=20, reclaim_interval_seconds=0.05),
                query_builder=lambda ev: f"Investigate {ev.payload['service']} ({ev.payload['severity']})",
            )

            entry_id = await trigger.publish(
                EventEnvelope(
                    id="inc-900",
                    topic="incident.created",
                    payload={"service": "payments", "severity": "sev1"},
                    correlation_id="corr-900",
                    tenant_id="tenant-fin",
                    source="alertmanager",
                )
            )

            # Redis message is ACKed as soon as the durable run is enqueued,
            # even while the agent is parked in awaiting_approval.
            group_state = redis.groups[(sub.stream, sub.group)]
            await _wait_until(lambda: entry_id in group_state["acked"])

            runs: list[Any] = []
            async def _fetch():
                nonlocal runs
                runs = await manager.list_runs(task_id="ops-incident")

            deadline = time.monotonic() + 3.0
            while time.monotonic() < deadline:
                await _fetch()
                if runs and runs[0].status == RunStatus.AWAITING_APPROVAL:
                    break
                await asyncio.sleep(0.02)

            assert len(runs) == 1
            run = runs[0]
            assert run.trigger_type == TriggerType.EVENT
            assert run.status == RunStatus.AWAITING_APPROVAL
            assert group_state["pending"] == {}

            # Duplicate redelivery of the same event id never spawns a second run.
            await trigger.publish(
                EventEnvelope(
                    id="inc-900",
                    topic="incident.created",
                    payload={"service": "payments", "severity": "sev1"},
                    correlation_id="corr-900",
                    tenant_id="tenant-fin",
                )
            )
            await asyncio.sleep(0.1)
            assert len(await manager.list_runs(task_id="ops-incident")) == 1

            # Provenance and custom query reached the agent.
            assert agent.calls[0]["query"].endswith("Investigate payments (sev1)")
            ext = agent.calls[0]["provenance"]["external_ids"]
            assert ext["correlation_id"] == "corr-900"
            assert ext["tenant_id"] == "tenant-fin"

            # Human approves -> resume finishes the durable run.
            agent.approve(run.run_id)
            await manager.resume_run(run.run_id)
            finished = await manager.wait_for_run(run.run_id, timeout_seconds=3.0)
            assert finished.status == RunStatus.COMPLETED
    finally:
        await manager.shutdown()


@pytest.mark.asyncio
async def test_event_run_bridge_routes_missing_task_and_policy_denial_to_dlq():
    redis = FakeAsyncRedisStreams()
    policy = PolicyEnvelope(
        name="deny-events",
        mode="strict",
        rules={
            "allow": [{"rule_id": "reg", "capability": "background.task.create"}],
            "deny": [{"rule_id": "no-run", "capability": "background.run.start"}],
        },
    )
    manager = BackgroundAgentManager(
        task_store="in_memory",
        governance_engine=GovernanceEngine(policy=policy),
    )
    await manager.initialize()
    try:
        await manager.register_agent("steward", _ApprovalPausingAgent())
        await manager.register_task(_task("denied-task"))

        async with RedisStreamTrigger(client=redis) as trigger:
            bridge = EventRunBridge(trigger=trigger, manager=manager)
            sub_missing = await bridge.bind(
                topic="missing.topic",
                task_id="does-not-exist",
                config=TriggerConfig(block_ms=20, reclaim_interval_seconds=0.05),
            )
            sub_denied = await bridge.bind(
                topic="denied.topic",
                task_id="denied-task",
                config=TriggerConfig(block_ms=20, reclaim_interval_seconds=0.05),
            )

            await trigger.publish(EventEnvelope(id="e1", topic="missing.topic", payload="x"))
            await trigger.publish(EventEnvelope(id="e2", topic="denied.topic", payload="y"))

            await _wait_until(
                lambda: len(redis.streams.get(sub_missing.dlq_stream, [])) == 1
                and len(redis.streams.get(sub_denied.dlq_stream, [])) == 1
            )

            missing_dlq = await trigger.read_dlq(sub_missing.group)
            denied_dlq = await trigger.read_dlq(sub_denied.group)
            assert missing_dlq[0].permanent is True
            assert "does-not-exist" in missing_dlq[0].error
            assert denied_dlq[0].permanent is True
    finally:
        await manager.shutdown()
