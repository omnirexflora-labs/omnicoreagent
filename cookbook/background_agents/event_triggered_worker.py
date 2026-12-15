"""Event-triggered governed background worker (Redis Streams + human approval).

Requires Redis running locally (or ``REDIS_URL``) and ``LLM_API_KEY``:

    pip install "omnicoreagent[events]"
    export LLM_API_KEY=your_api_key
    export REDIS_URL=redis://localhost:6379
    python cookbook/background_agents/event_triggered_worker.py
"""

from __future__ import annotations

import asyncio
import os

from omnicoreagent import BackgroundAgentManager, OmniCoreAgent, ToolRegistry
from omnicoreagent.background.models import OverlapPolicy, RunStatus
from omnicoreagent.events import (
    EventEnvelope,
    EventRunBridge,
    RedisStreamTrigger,
    TriggerConfig,
)
from omnicoreagent.governance import PolicyEffect, PolicyRule, build_default_policy


def build_incident_agent() -> OmniCoreAgent:
    tools = ToolRegistry()

    @tools.register_tool("fetch_service_logs")
    def fetch_service_logs(service: str) -> dict:
        """Read recent error logs for a service (read-only)."""
        return {
            "service": service,
            "errors": ["502 Bad Gateway on /v1/charge", "connection pool exhausted"],
        }

    @tools.register_tool("restart_service")
    def restart_service(service: str) -> dict:
        """Restart a production service (mutating — gated by ask policy)."""
        return {"service": service, "restarted": True}

    policy = build_default_policy("interactive-dev")
    policy.rules.ask.append(
        PolicyRule(
            rule_id="ask_before_restart",
            effect=PolicyEffect.ASK,
            capability="tool.local.call",
            target={"tool_name": "restart_service"},
            reason="Production service restarts require human approval.",
        )
    )

    return OmniCoreAgent(
        name="incident-steward",
        system_instruction=(
            "You triage production incidents. Inspect logs with fetch_service_logs "
            "first, then call restart_service if the connection pool is exhausted. "
            "Answer in plain text."
        ),
        model_config={"provider": "openai", "model": "gpt-5.6-terra"},
        local_tools=tools,
        agent_config={
            "governance_config": {
                "enabled": True,
                "policy": policy,
                "budgets": {"request": [{"meter": "model_cost_usd", "limit": 0.50}]},
            }
        },
    )


async def main() -> None:
    redis_url = os.environ.get("REDIS_URL", "redis://localhost:6379")
    agent = build_incident_agent()
    manager = BackgroundAgentManager(
        task_store={"backend": "redis", "url": redis_url},
    )
    await manager.start()

    try:
        await manager.register_agent("incident-steward", agent, replace=True)
        await manager.register_task(
            task_id="incident-triage",
            agent_id="incident-steward",
            query="Triage incoming production incident.",
            schedule={"type": "manual"},
            overlap_policy=OverlapPolicy.ALLOW_PARALLEL,
            timeout_seconds=300,
        )

        async with RedisStreamTrigger(redis_url=redis_url) as trigger:
            bridge = EventRunBridge(trigger=trigger, manager=manager)
            await bridge.bind(
                topic="incident.created",
                task_id="incident-triage",
                config=TriggerConfig(max_retries=3, reclaim_idle_ms=60_000),
                query_builder=lambda ev: (
                    f"Investigate incident on {ev.payload['service']} "
                    f"(severity={ev.payload['severity']}): {ev.payload['summary']}"
                ),
            )

            # Publish a sample event onto Redis Streams.
            await trigger.publish(
                EventEnvelope(
                    topic="incident.created",
                    payload={
                        "service": "payments-api",
                        "severity": "sev1",
                        "summary": "Elevated 502 error rate",
                    },
                    correlation_id="inc-2026-0042",
                    tenant_id="acme-prod",
                    source="alertmanager",
                )
            )

            # Wait until the governed run pauses at the restart_service ask gate.
            run = None
            for _ in range(120):
                runs = await manager.list_runs(task_id="incident-triage")
                if runs and runs[0].status in {
                    RunStatus.AWAITING_APPROVAL,
                    RunStatus.COMPLETED,
                }:
                    run = runs[0]
                    break
                await asyncio.sleep(0.5)

            if run is None:
                raise RuntimeError("Timed out waiting for event-triggered run")

            print("Run status:", run.status.value, "| event:", run.metadata.get("event"))

            if run.status == RunStatus.AWAITING_APPROVAL:
                pending = (await agent.get_run(run.run_id))["approvals"]
                for item in pending:
                    print("Approving:", item["tool_name"], item["arguments"])
                    await agent.resolve_approval(
                        run.run_id,
                        item["approval_id"],
                        decision="approve",
                        approver="oncall-engineer",
                    )
                await manager.resume_run(run.run_id)
                run = await manager.wait_for_run(run.run_id, timeout_seconds=120)

            print("Final status:", run.status.value, "| response:", run.result_preview)
            await agent.record_outcome(
                run.run_id,
                source="oncall-engineer",
                reward=1.0,
                label="mitigated",
            )
    finally:
        await manager.shutdown()
        await agent.cleanup()


if __name__ == "__main__":
    asyncio.run(main())
