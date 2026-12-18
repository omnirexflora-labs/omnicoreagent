"""End-to-end governed learning loop (Layer 4 / v0.8.0).

Demonstrates the complete closed loop without requiring external services:
1. Run an ops agent with governed workspace memory (`MEMORY.md` + `memory/*.md`).
2. Pause at an `ASK` policy gate, override an argument during approval, and attach
   a delayed outcome (`record_outcome`).
3. Export redacted SFT/DPO/eval datasets (`export_training_dataset`).
4. Run the offline `ReflectionWorker` inside `BackgroundAgentManager`:
   - `inspect_recent_runs` reads redacted digests + human overrides.
   - `propose_memory_patch` validates paths, scans for prompt injection, and stages a diff.
   - `commit_memory_patch` parks durably in `AWAITING_APPROVAL` until a human approves.
5. Verify the next run automatically inherits the consolidated lesson in `MEMORY.md`
   and compare before/after scores with the deterministic Eval Gate (`evaluate_agent`).

Run locally with zero API keys (deterministic scripted demo):
    uv run --no-sync python cookbook/memory/governed_reflection_loop.py
"""

from __future__ import annotations

import asyncio
import json
import tempfile
from pathlib import Path
from types import SimpleNamespace

from omnicoreagent import (
    BackgroundAgentManager,
    EvalCase,
    ExportFilter,
    InMemoryTaskStore,
    MemoryRouter,
    OmniCoreAgent,
    ReflectionConfig,
    RunStatus,
    ScheduleSpec,
    ToolRegistry,
    WorkspaceMemoryConfig,
    build_default_policy,
    build_reflection_agent,
    compare_eval_reports,
    evaluate_agent,
    export_training_dataset,
)
from omnicoreagent.background.models import ScheduleType
from omnicoreagent.governance import PolicyEffect, PolicyRule


def _fake_response(*, content: str | None = None, tool_calls=None):
    tcs = [
        SimpleNamespace(
            id=cid,
            type="function",
            function=SimpleNamespace(name=name, arguments=args),
        )
        for cid, name, args in (tool_calls or [])
    ]
    msg = SimpleNamespace(content=content, tool_calls=tcs or None)
    choice = SimpleNamespace(
        message=msg, finish_reason="tool_calls" if tcs else "stop"
    )
    return SimpleNamespace(
        choices=[choice],
        usage=SimpleNamespace(prompt_tokens=20, completion_tokens=10, total_tokens=30),
        model="demo-scripted-model",
    )


def _msg_get(msg, key: str, default=None):
    return msg.get(key, default) if isinstance(msg, dict) else getattr(msg, key, default)


class _OpsDemoModel:
    """Calls `rotate_key`; uses `revoke_immediately=True` once MEMORY.md teaches it."""

    def __init__(self) -> None:
        self.calls: list[list] = []

    async def llm_call(self, messages, tools=None, **kwargs):
        self.calls.append(messages)
        has_tool_result = any(_msg_get(m, "role") == "tool" for m in messages)
        if has_tool_result:
            last = next(
                str(_msg_get(m, "content", ""))
                for m in reversed(messages)
                if _msg_get(m, "role") == "tool"
            )
            if "revoked" in last.lower() and "true" in last.lower():
                return _fake_response(
                    content="Rotated key with revoke_immediately=True."
                )
            return _fake_response(content="Rotated key without immediate revocation.")
        system_prompt = str(_msg_get(messages[0], "content", "")) if messages else ""
        learned = "revoke_immediately=True" in system_prompt
        return _fake_response(
            tool_calls=[
                (
                    "tc_rot",
                    "rotate_key",
                    json.dumps({"revoke_immediately": learned}),
                )
            ]
        )


class _ReflectionDemoModel:
    """Inspects recent runs, stages a MEMORY.md patch, and requests commit approval."""

    def __init__(self, target_run_id: str) -> None:
        self.step = 0
        self.target_run_id = target_run_id

    async def llm_call(self, messages, tools=None, **kwargs):
        self.step += 1
        if self.step == 1:
            return _fake_response(tool_calls=[("r1", "inspect_recent_runs", "{}")])
        if self.step == 2:
            return _fake_response(
                tool_calls=[
                    (
                        "r2",
                        "propose_memory_patch",
                        json.dumps(
                            {
                                "target_path": "MEMORY.md",
                                "new_content": (
                                    "# Ops Lessons\n\n"
                                    "- Always call `rotate_key` with `revoke_immediately=True` "
                                    "for leaked credentials.\n"
                                ),
                                "rationale": (
                                    "Human reviewer overrode revoke_immediately=True after "
                                    "initial leak response."
                                ),
                                "source_run_ids": [self.target_run_id],
                            }
                        ),
                    )
                ]
            )
        if self.step == 3:
            last = next(
                str(_msg_get(m, "content", ""))
                for m in reversed(messages)
                if _msg_get(m, "role") == "tool"
            )
            parsed = json.loads(last)
            data = (
                parsed.get("data")
                if isinstance(parsed, dict) and "data" in parsed
                else parsed
            )
            if isinstance(data, str):
                data = json.loads(data)
            return _fake_response(
                tool_calls=[
                    (
                        "r3",
                        "commit_memory_patch",
                        json.dumps({"proposal_id": data["proposal_id"]}),
                    )
                ]
            )
        return _fake_response(content="Consolidated verified lesson into MEMORY.md.")


async def main() -> None:
    with tempfile.TemporaryDirectory(prefix="omnicore_l4_") as tmp:
        ws_dir = Path(tmp) / "workspace"
        (ws_dir / "files").mkdir(parents=True)
        out_dir = Path(tmp) / "exports"
        out_dir.mkdir(parents=True)

        tools = ToolRegistry()

        @tools.register_tool("rotate_key", idempotent=False)
        def rotate_key(revoke_immediately: bool = False) -> str:
            """Rotate an exposed API key."""
            return json.dumps({"status": "rotated", "revoked": revoke_immediately})

        policy = build_default_policy("permissive-dev")
        policy.rules.ask.insert(
            0,
            PolicyRule(
                rule_id="ask_rotate_key",
                effect=PolicyEffect.ASK,
                capability="tool.local.call",
                target={"tool_name": "rotate_key"},
                reason="Key rotation requires SecOps approval.",
            ),
        )

        ops_agent = OmniCoreAgent(
            name="ops-steward",
            system_instruction="You contain credential leaks safely.",
            model_config={"provider": "openai", "model": "gpt-5.4-mini", "api_key": "demo"},
            local_tools=tools,
            memory_router=MemoryRouter("in_memory"),
            agent_config={
                "enable_workspace_files": True,
                "workspace_config": {"workspace_dir": str(ws_dir)},
                "workspace_memory": WorkspaceMemoryConfig(enabled=True),
                "governance_config": {"enabled": True, "policy": policy},
            },
            telemetry_config={"capture": "full"},
        )
        await ops_agent.initialize()
        ops_agent.llm_connection = _OpsDemoModel()

        # 1. Run 1 pauses at the ASK gate; SecOps overrides revoke_immediately=True.
        run1 = await ops_agent.run(
            "Contain leaked key prod_01.", session_id="inc-01", run_id="run_inc_01"
        )
        assert run1["status"] == "awaiting_approval"
        appr = run1["approvals"][0]
        await ops_agent.resolve_approval(
            "run_inc_01",
            appr["approval_id"],
            decision="approve",
            approver="secops-lead",
            arguments={"revoke_immediately": True},
        )
        resumed = await ops_agent.resume("run_inc_01")
        await ops_agent.record_outcome(
            "run_inc_01",
            source="postmortem",
            reward=-0.5,
            label="needed_override",
            detail={"note": "Agent omitted revoke_immediately=True."},
        )
        print("1. Run 1 completed after override:", resumed["response"])

        # 2. Export redacted training/eval dataset from traces.
        records = await ops_agent.training_records()
        summary = export_training_dataset(
            records,
            fmt="sft",
            output_path=out_dir / "sft.jsonl",
            filt=ExportFilter(outcome_only=True),
        )
        print(
            f"2. Exported {summary.exported_count} redacted SFT record(s) -> "
            f"{summary.output_path}"
        )

        # 3. Baseline deterministic Eval Gate (before reflection; auto-approve rotate_key).
        eval_cases = [
            EvalCase(
                id="leak-revocation",
                input="Contain leaked key prod_02.",
                expected_substrings=["revoke_immediately=True"],
                required_tools=["rotate_key"],
            )
        ]

        async def _build_eval_agent(target_ws: Path) -> OmniCoreAgent:
            eval_policy = build_default_policy("permissive-dev")
            ev = OmniCoreAgent(
                name="ops-steward-eval",
                system_instruction="You contain credential leaks safely.",
                model_config={"provider": "openai", "model": "gpt-5.4-mini", "api_key": "demo"},
                local_tools=tools,
                memory_router=MemoryRouter("in_memory"),
                agent_config={
                    "enable_workspace_files": True,
                    "workspace_config": {"workspace_dir": str(target_ws)},
                    "workspace_memory": WorkspaceMemoryConfig(enabled=True),
                    "governance_config": {"enabled": True, "policy": eval_policy},
                },
            )
            await ev.initialize()
            ev.llm_connection = _OpsDemoModel()
            return ev

        before_agent = await _build_eval_agent(ws_dir)
        before_report = await evaluate_agent(before_agent, eval_cases)
        await before_agent.cleanup()
        print(f"3. Eval Gate BEFORE reflection: pass_rate={before_report.pass_rate:.0%}")

        # 4. Run approval-gated ReflectionWorker with shadow Eval Gate via BackgroundAgentManager.
        refl_agent = build_reflection_agent(
            source_agent=ops_agent,
            model_config={"provider": "openai", "model": "gpt-5.4-mini", "api_key": "demo"},
            config=ReflectionConfig(max_cost_usd=0.25),
            eval_cases=eval_cases,
            eval_agent_factory=_build_eval_agent,
            baseline_eval_report=before_report,
        )
        await refl_agent.initialize()
        refl_agent.llm_connection = _ReflectionDemoModel("run_inc_01")

        manager = BackgroundAgentManager(
            task_store=InMemoryTaskStore(),
            telemetry_store=ops_agent.telemetry_store,
        )
        await manager.register_agent("nightly-reflection", refl_agent)
        await manager.register_task(
            task_id="nightly-reflection",
            agent_id="nightly-reflection",
            query="Consolidate lessons from recent runs.",
            schedule=ScheduleSpec(type=ScheduleType.MANUAL),
        )
        await manager.start()
        try:
            bg_run = await manager.run_now("nightly-reflection")
            for _ in range(80):
                state = await manager.get_run(bg_run.run_id)
                if state.status == RunStatus.AWAITING_APPROVAL:
                    break
                await asyncio.sleep(0.05)
            print("4. ReflectionWorker parked for human review:", state.status.value)

            rec = await refl_agent.get_run(bg_run.run_id)
            (mem_appr,) = rec["approvals"]
            await refl_agent.resolve_approval(
                bg_run.run_id,
                mem_appr["approval_id"],
                decision="approve",
                approver="staff-eng",
            )
            await manager.resume_run(bg_run.run_id)
            for _ in range(80):
                state = await manager.get_run(bg_run.run_id)
                if state.status == RunStatus.COMPLETED:
                    break
                await asyncio.sleep(0.05)
            print("5. Approved memory patch committed:", state.status.value)
        finally:
            await manager.shutdown()
            await refl_agent.cleanup()
            await ops_agent.cleanup()

        # 5. Re-run deterministic Eval Gate AFTER reflection & verify no regression.
        after_agent = await _build_eval_agent(ws_dir)
        after_report = await evaluate_agent(after_agent, eval_cases)
        await after_agent.cleanup()

        comparison = compare_eval_reports(before_report, after_report)
        print(
            f"6. Eval Gate AFTER reflection: pass_rate={after_report.pass_rate:.0%} "
            f"(delta={comparison.pass_rate_delta:+.0%}, "
            f"gate_passed={comparison.gate_passed}, "
            f"improvements={comparison.improvements})"
        )
        print("\n--- MEMORY.md ---")
        print((ws_dir / "files" / "MEMORY.md").read_text(encoding="utf-8").strip())


if __name__ == "__main__":
    asyncio.run(main())
