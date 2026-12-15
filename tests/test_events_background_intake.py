"""Unit tests for Unit E2: broker-agnostic event intake on BackgroundAgentManager."""

from __future__ import annotations

from pathlib import Path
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
from omnicoreagent.events.models import EventEnvelope
from omnicoreagent.governance import (
    GovernanceEngine,
    GovernanceError,
    PolicyEnvelope,
)


class _RecordingAgent:
    """Minimal agent stub capturing run() arguments including provenance and tags."""

    def __init__(self) -> None:
        self.calls: list[dict[str, Any]] = []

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
        return {"status": "success", "response": f"handled:{run_id}", "run_id": run_id}


def _make_task(task_id: str = "incident-triage", agent_id: str = "ops") -> BackgroundTaskSpec:
    return BackgroundTaskSpec(
        task_id=task_id,
        agent_id=agent_id,
        query="Default triage query",
        schedule=ScheduleSpec(type=ScheduleType.MANUAL),
        overlap_policy=OverlapPolicy.ALLOW_PARALLEL,
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("backend", ["in_memory", "sql"])
async def test_enqueue_event_run_is_idempotent_and_propagates_provenance(
    tmp_path: Path, backend: str
):
    store_cfg: Any = (
        "in_memory"
        if backend == "in_memory"
        else {"backend": "sql", "url": f"sqlite:///{tmp_path / 'events.db'}"}
    )
    manager = BackgroundAgentManager(task_store=store_cfg)
    agent = _RecordingAgent()
    await manager.initialize()
    try:
        await manager.register_agent("ops", agent)
        await manager.register_task(_make_task())

        event = EventEnvelope(
            id="evt-42",
            topic="incident.created",
            payload={"service": "checkout", "severity": "sev1"},
            correlation_id="corr-99",
            causation_id="cause-77",
            tenant_id="tenant-acme",
            source="pagerduty",
        )

        first = await manager.enqueue_event_run(
            "incident-triage",
            event,
            stream_entry_id="1700000000000-0",
        )
        duplicate = await manager.enqueue_event_run(
            "incident-triage",
            event,
            stream_entry_id="1700000000000-0",
        )

        assert first.trigger_type == TriggerType.EVENT
        assert first.occurrence_id == "event:evt-42"
        assert duplicate.run_id == first.run_id
        assert len(await manager.list_runs(task_id="incident-triage")) == 1

        event_meta = first.metadata["event"]
        assert event_meta["event_id"] == "evt-42"
        assert event_meta["topic"] == "incident.created"
        assert event_meta["correlation_id"] == "corr-99"
        assert event_meta["causation_id"] == "cause-77"
        assert event_meta["tenant_id"] == "tenant-acme"
        assert event_meta["source"] == "pagerduty"
        assert event_meta["stream_entry_id"] == "1700000000000-0"

        finished = await manager.run_until_terminal(first.run_id, timeout_seconds=5.0)
        assert finished.status == RunStatus.COMPLETED
        assert len(agent.calls) == 1

        call = agent.calls[0]
        assert "checkout" in call["query"]
        assert "trigger:event" in call["tags"]
        assert "topic:incident.created" in call["tags"]
        ext = call["provenance"]["external_ids"]
        assert ext["event_id"] == "evt-42"
        assert ext["topic"] == "incident.created"
        assert ext["correlation_id"] == "corr-99"
        assert ext["causation_id"] == "cause-77"
        assert ext["tenant_id"] == "tenant-acme"
        assert ext["source"] == "pagerduty"
    finally:
        await manager.shutdown()


@pytest.mark.asyncio
async def test_enqueue_event_run_enforces_governance_policy():
    policy = PolicyEnvelope(
        name="events-test",
        mode="strict",
        rules={
            "allow": [
                {
                    "rule_id": "allow_register",
                    "capability": "background.task.create",
                }
            ],
            "deny": [
                {
                    "rule_id": "deny_event_start",
                    "capability": "background.run.start",
                    "reason": "Background runs blocked by policy",
                }
            ],
        },
    )
    engine = GovernanceEngine(policy=policy)
    manager = BackgroundAgentManager(task_store="in_memory", governance_engine=engine)
    await manager.initialize()
    try:
        await manager.register_agent("ops", _RecordingAgent())
        await manager.register_task(_make_task())
        event = EventEnvelope(id="evt-denied", topic="incident.created", payload="sev1")

        with pytest.raises(GovernanceError):
            await manager.enqueue_event_run("incident-triage", event)

        assert await manager.list_runs(task_id="incident-triage") == []
    finally:
        await manager.shutdown()
