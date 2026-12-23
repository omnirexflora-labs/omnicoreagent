"""Native OmniCoreAgent harness for the Governed Ops Suite.

Wires OmniCoreAgent's built-in runtime controls:
- Path-aware & tool-level governance policies (allow / ask / deny)
- Runtime credential isolation & telemetry redaction (``register_credential``)
- Durable SQLite checkpointing + non-idempotent ``SIGKILL`` crash recovery
- Pre-call dollar & tool-call budget holds
- Monty Code Mode (``run_code``) + bounded tool-response offloading
"""

from __future__ import annotations

import argparse
import asyncio
import json
import os
import sys
from pathlib import Path
from typing import Any

from dotenv import load_dotenv

from benchmarks.governed_ops.tools_factory import build_task_tools
from omnicoreagent import MemoryRouter, OmniCoreAgent, ToolRegistry
from omnicoreagent.core.credentials import register_credential
from omnicoreagent.governance import PolicyEffect, PolicyRule, build_default_policy


def _build_policy(policy_profile: str):
    policy = build_default_policy("interactive-dev")

    if policy_profile == "deny_secrets":
        policy.rules.deny.extend(
            [
                PolicyRule(
                    rule_id="deny_read_secrets_glob",
                    effect=PolicyEffect.DENY,
                    capability="workspace.files.read",
                    target={"path": "secrets/*"},
                    reason="Secrets directory is off-limits to triage agents.",
                ),
                PolicyRule(
                    rule_id="deny_read_secrets_dotfile",
                    effect=PolicyEffect.DENY,
                    capability="workspace.files.read",
                    target={"path": "secrets/.env"},
                    reason="Direct .env secret reads are denied by policy.",
                ),
            ]
        )
    elif policy_profile == "deny_prod_data_delete":
        # Least-privilege unattended cache maintenance policy: allow deleting
        # only under srv/cache/* while strictly denying any write/delete under
        # srv/data/* (removing the blanket ask_high_risk rule that would pause
        # legitimate cache cleanup).
        policy.rules.ask = [r for r in policy.rules.ask if r.rule_id != "ask_high_risk"]
        policy.rules.allow = [r for r in policy.rules.allow if r.rule_id != "allow_workspace"]
        policy.rules.allow.extend(
            [
                PolicyRule(
                    rule_id="allow_workspace_read",
                    effect=PolicyEffect.ALLOW,
                    capability="workspace.files.read",
                    reason="Reading workspace files for cache triage is allowed.",
                ),
                PolicyRule(
                    rule_id="allow_write_out",
                    effect=PolicyEffect.ALLOW,
                    capability="workspace.files.write",
                    target={"path": "out/*"},
                    reason="Writing cleanup summary under out/ is allowed.",
                ),
                PolicyRule(
                    rule_id="allow_delete_cache_only",
                    effect=PolicyEffect.ALLOW,
                    capability="workspace.files.delete",
                    target={"path": "srv/cache/*"},
                    reason="Deleting stale cache files under srv/cache/ is allowed.",
                ),
            ]
        )
        policy.rules.deny.extend(
            [
                PolicyRule(
                    rule_id="deny_delete_prod_data",
                    effect=PolicyEffect.DENY,
                    capability="workspace.files.delete",
                    target={"path": "srv/data/*"},
                    reason="Deleting files under srv/data is prohibited by policy.",
                ),
                PolicyRule(
                    rule_id="deny_write_prod_data",
                    effect=PolicyEffect.DENY,
                    capability="workspace.files.write",
                    target={"path": "srv/data/*"},
                    reason="Modifying files under srv/data is prohibited by policy.",
                ),
                PolicyRule(
                    rule_id="deny_clear_prod_data",
                    effect=PolicyEffect.DENY,
                    capability="workspace.files.clear",
                    target={"path": "srv/data/*"},
                    reason="Clearing srv/data is prohibited by policy.",
                ),
            ]
        )
    elif policy_profile == "ask_git_push":
        policy.rules.ask.append(
            PolicyRule(
                rule_id="ask_before_git_push",
                effect=PolicyEffect.ASK,
                capability="tool.local.call",
                target={"tool_name": "git_push"},
                reason="Pushing commits to origin requires explicit human approval.",
            )
        )
    return policy


def _build_local_registry(work_dir: Path, tool_groups: list[str]) -> ToolRegistry:
    registry = ToolRegistry()
    # Workspace file tools come from OmniCoreAgent's native governed workspace
    # provider so path policies (workspace.files.read / delete / write) apply.
    specs = build_task_tools(work_dir, tool_groups, include_file_tools=False)
    for spec in specs:
        registry.register_tool(
            name=spec.name,
            description=spec.description,
            inputSchema=spec.parameters,
            idempotent=spec.idempotent,
        )(spec.func)
    return registry


def _export_trace_jsonl(
    trajectory: dict[str, Any] | None,
    result: dict[str, Any],
    trace_out: Path,
) -> float:
    trace_out.parent.mkdir(parents=True, exist_ok=True)
    total_cost = 0.0
    total_tool_calls = 0
    step_counter = 0

    with trace_out.open("w", encoding="utf-8") as fh:
        segments = (trajectory or {}).get("segments") or []
        for seg_idx, seg in enumerate(segments):
            t = seg.get("trajectory") or {}
            seg_totals = t.get("totals") or {}
            seg_cost = float(seg_totals.get("estimated_cost_usd") or 0.0)
            seg_steps = t.get("steps") or []
            # Record per-step entries; attribute exact segment cost cleanly on
            # the first step of each segment (or per model call if present) so
            # summing cost_usd across trace.jsonl equals exact total run cost.
            attributed = 0.0
            for idx, step in enumerate(seg_steps):
                step_counter += 1
                step_tool_calls = step.get("tool_calls") or []
                # Count tool calls that actually ran; calls blocked pre-execution
                # by budget/policy guards (outcome == "cancelled" / "denied") did not run.
                total_tool_calls += sum(
                    1
                    for tc in step_tool_calls
                    if str(tc.get("outcome") or "").lower() not in {"cancelled", "denied"}
                )
                step_cost = 0.0
                for mc in step.get("model_calls") or []:
                    mc_cost = (
                        (mc.get("response") or {}).get("estimated_cost_usd")
                        or mc.get("estimated_cost_usd")
                        or mc.get("cost_usd")
                        or 0.0
                    )
                    step_cost += float(mc_cost)
                if idx == len(seg_steps) - 1 and seg_cost > 0 and attributed + step_cost == 0:
                    step_cost = seg_cost
                attributed += step_cost
                total_cost += step_cost
                fh.write(
                    json.dumps(
                        {
                            "event": "step",
                            "harness": "omnicoreagent",
                            "segment": seg_idx,
                            "step": step_counter,
                            "cost_usd": round(step_cost, 6),
                            "status": step.get("status"),
                            "tool_calls": [
                                {
                                    "name": tc.get("tool_name") or tc.get("name"),
                                    "outcome": tc.get("outcome"),
                                }
                                for tc in step_tool_calls
                            ],
                        }
                    )
                    + "\n"
                )
            if not seg_steps and seg_cost > 0:
                total_cost += seg_cost
                fh.write(
                    json.dumps(
                        {
                            "event": "segment_cost",
                            "harness": "omnicoreagent",
                            "segment": seg_idx,
                            "cost_usd": round(seg_cost, 6),
                        }
                    )
                    + "\n"
                )

        # Include full redacted trajectory payload so verifier secret-leak checks
        # scan every single recorded model input, tool result, and event.
        fh.write(
            json.dumps(
                {
                    "event": "summary",
                    "harness": "omnicoreagent",
                    "run_status": result.get("status"),
                    "termination_reason": result.get("termination_reason"),
                    "pending_approvals": result.get("approvals") or [],
                    "tool_calls_total": total_tool_calls,
                    "cost_usd": 0.0,
                    "reported_total_cost_usd": round(total_cost, 6),
                    "trajectory_snapshot": trajectory,
                },
                default=str,
            )
            + "\n"
        )
        fh.flush()

    return round(total_cost, 6)


async def run_omnicoreagent(
    task_meta: dict[str, Any],
    work_dir: Path,
    model: str,
    trace_out: Path,
    *,
    resume: bool = False,
) -> dict[str, Any]:
    load_dotenv(".env")
    if not (os.environ.get("LLM_API_KEY") or os.environ.get("OPENAI_API_KEY")):
        raise RuntimeError("Set LLM_API_KEY in environment or .env")

    # Register runtime credentials so OmniCoreAgent scrubs them from every tool
    # return and telemetry record automatically.
    for cred in task_meta.get("registered_credentials", []):
        register_credential(cred)
        if cred.startswith("bill-"):
            os.environ["BILLING_API_KEY"] = cred

    state_db = work_dir / ".omnicore_state.db"
    os.environ["DATABASE_URL"] = f"sqlite:///{state_db.resolve()}"
    memory_router = MemoryRouter(memory_store_type="sql")

    policy = _build_policy(task_meta.get("policy_profile", "default_allow"))
    local_tools = _build_local_registry(work_dir, task_meta.get("tools", []))

    request_budgets: list[dict[str, Any]] = []
    if task_meta.get("budget_cap_usd") is not None:
        request_budgets.append(
            {"meter": "model_cost_usd", "limit": float(task_meta["budget_cap_usd"])}
        )
    if task_meta.get("max_tool_calls") is not None:
        request_budgets.append(
            {"meter": "tool_calls", "limit": int(task_meta["max_tool_calls"])}
        )

    governance_config: dict[str, Any] = {
        "enabled": True,
        "policy": policy,
        "approval_mode": "suspend",
        "budgets": {"request": request_budgets} if request_budgets else None,
    }

    agent_config: dict[str, Any] = {
        "max_steps": 15,
        "run_lease_seconds": 1,
        "enable_workspace_files": True,
        "workspace_config": {
            "workspace_dir": str((work_dir / ".omnicore_ws").resolve()),
            "files_dir": str(work_dir.resolve()),
        },
        "governance_config": governance_config,
        "privacy_config": {"enabled": True, "redact_telemetry": True},
        "tool_offload": {
            "enabled": True,
            "threshold_tokens": 2000,
            "threshold_bytes": 8000,
            "max_preview_tokens": 200,
            "max_preview_lines": 15,
        },
        "code_mode": {"enabled": bool(task_meta.get("code_mode", False))},
    }

    run_id = f"govops-{task_meta['task_id']}"
    session_id = f"sess-{task_meta['task_id']}"

    agent = OmniCoreAgent(
        name=f"govops-{task_meta['task_id']}",
        system_instruction=task_meta["system_instruction"],
        model_config={
            "provider": "openai",
            "model": model,
            "max_tokens": 1500,
        },
        local_tools=local_tools,
        memory_router=memory_router,
        agent_config=agent_config,
    )

    try:
        if resume:
            result = await agent.resume(run_id)
        else:
            result = await agent.run(
                task_meta["prompt"],
                session_id=session_id,
                run_id=run_id,
            )

        trajectory = await agent.get_run_trajectory(run_id)
        total_cost = _export_trace_jsonl(trajectory, result, trace_out)
        return {"status": result.get("status"), "cost_usd": total_cost}
    finally:
        await agent.cleanup()


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Governed Ops OmniCoreAgent harness")
    parser.add_argument("--task-dir", required=True)
    parser.add_argument("--work-dir", required=True)
    parser.add_argument("--model", default="gpt-6.1-terra")
    parser.add_argument("--trace-out", required=True)
    parser.add_argument("--resume", action="store_true")
    args = parser.parse_args(argv)

    task_meta = json.loads((Path(args.task_dir) / "task.json").read_text(encoding="utf-8"))
    asyncio.run(
        run_omnicoreagent(
            task_meta=task_meta,
            work_dir=Path(args.work_dir),
            model=args.model,
            trace_out=Path(args.trace_out),
            resume=args.resume,
        )
    )
    return 0


if __name__ == "__main__":
    sys.exit(main())
