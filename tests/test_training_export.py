"""Unit tests for Layer 4-1: training and eval dataset exporter core.

Verifies offline export from training records / JsonlTelemetryStore into:
- SFT (OpenAI + TRL SFTTrainer compatible, deduplicated messages, JSON-string tool args)
- DPO (both TRL prompt/chosen/rejected and OpenAI input/preferred_output/non_preferred_output)
- Eval (Inspect AI & OmniCoreAgent deterministic eval-gate compatible)
- Raw (lossless training_records JSONL with token_details preserved)
- Filtering (--outcome-only, reward bounds, label, status, since, reward aggregation)
- Fail-closed credential/secret redaction across exported datasets
"""

from __future__ import annotations

import json

import pytest

from omnicoreagent.core.credentials import register_credential
from omnicoreagent.core.telemetry.training_export import (
    ExportFilter,
    aggregate_reward,
    export_training_dataset,
    load_training_records_from_store,
    to_dpo_pairs,
    to_eval_record,
    to_sft_record,
)


def _sample_record(
    *,
    run_id: str = "run_1",
    session_id: str = "sess_1",
    request: str = "Check order #402",
    final_answer: str = "Order #402 is shipped.",
    reward: float | None = 1.0,
    label: str | None = "merged",
    status: str = "completed",
    agent: str = "ops-steward",
    started_at: str = "2026-12-18T10:00:00+00:00",
    tool_args: object = '{"order_id": "402"}',
    tool_obs: str = '{"status": "shipped"}',
    tool_outcome: str = "success",
    edited_arguments: list[dict] | None = None,
) -> dict:
    outcomes = []
    if reward is not None or label is not None:
        outcomes.append(
            {
                "outcome_id": f"out_{run_id}",
                "reward": reward,
                "label": label,
                "source": "github",
                "detail": {},
                "recorded_at": "2026-12-18T10:05:00+00:00",
            }
        )
    tools = [
        {
            "type": "function",
            "function": {
                "name": "lookup_order",
                "description": "Look up an order by ID.",
                "parameters": {
                    "type": "object",
                    "properties": {"order_id": {"type": "string"}},
                    "required": ["order_id"],
                },
            },
        }
    ]
    step1_msgs = [
        {"role": "system", "content": "You are an ops steward."},
        {"role": "user", "content": request},
    ]
    step2_msgs = [
        *step1_msgs,
        {
            "role": "assistant",
            "content": None,
            "tool_calls": [
                {
                    "id": "call_1",
                    "type": "function",
                    "function": {"name": "lookup_order", "arguments": tool_args},
                }
            ],
        },
        {
            "role": "tool",
            "tool_call_id": "call_1",
            "name": "lookup_order",
            "content": tool_obs,
        },
    ]
    rec = {
        "run_id": run_id,
        "trace_id": f"trace_{run_id}",
        "trace_ids": [f"trace_{run_id}"],
        "session_id": session_id,
        "agent": agent,
        "status": status,
        "started_at": started_at,
        "ended_at": "2026-12-18T10:01:00+00:00",
        "policy_version": {"model": "gpt-6.1-terra"},
        "request": request,
        "final_answer": final_answer,
        "outcomes": outcomes,
        "totals": {"tokens": 420, "estimated_cost_usd": 0.004, "duration_ms": 1200},
        "evidence_status": "complete",
        "steps": [
            {
                "step": 1,
                "segment": 0,
                "resumed": False,
                "messages": step1_msgs,
                "tools": tools,
                "response": {
                    "content": None,
                    "tool_calls": step2_msgs[2]["tool_calls"],
                },
                "token_details": [{"token": "lookup", "logprob": -0.05}],
                "finish_reason": "tool_calls",
                "tokens": {"input": 100, "output": 20},
                "tool_calls": [
                    {
                        "tool_call_id": "call_1",
                        "name": "lookup_order",
                        "arguments": tool_args,
                        "outcome": tool_outcome,
                        "observation": tool_obs,
                        "error": None,
                    }
                ],
            },
            {
                "step": 2,
                "segment": 0,
                "resumed": False,
                "messages": step2_msgs,
                "tools": tools,
                "response": {"content": final_answer},
                "token_details": [{"token": "Order", "logprob": -0.02}],
                "finish_reason": "stop",
                "tokens": {"input": 250, "output": 50},
                "tool_calls": [],
            },
        ],
    }
    if edited_arguments is not None:
        rec["edited_arguments"] = edited_arguments
    return rec


def test_sft_record_deduplicates_steps_and_stringifies_tool_arguments():
    # Dict tool_call arguments must be JSON-serialized strings for OpenAI & TRL compatibility.
    rec = _sample_record(tool_args={"order_id": "402"})
    sft = to_sft_record(rec)
    assert sft is not None
    assert set(sft.keys()) == {"messages", "tools"}
    roles = [m["role"] for m in sft["messages"]]
    assert roles == ["system", "user", "assistant", "tool", "assistant"]
    tool_call_args = sft["messages"][2]["tool_calls"][0]["function"]["arguments"]
    assert isinstance(tool_call_args, str)
    assert json.loads(tool_call_args) == {"order_id": "402"}
    assert sft["messages"][-1]["content"] == "Order #402 is shipped."


def test_dpo_pairs_support_both_trl_and_openai_schemas():
    good = _sample_record(
        run_id="run_good",
        reward=1.0,
        final_answer="Order #402 is shipped and arrives tomorrow.",
    )
    bad = _sample_record(
        run_id="run_bad",
        reward=0.0,
        label="rejected",
        final_answer="I cannot find order #402.",
        tool_obs='{"error": "wrong query"}',
    )
    # Close tie within margin should not form a pair
    tie = _sample_record(
        run_id="run_tie",
        request="Different task",
        reward=0.5,
    )
    tie2 = _sample_record(
        run_id="run_tie2",
        request="Different task",
        reward=0.55,
    )

    trl_pairs = to_dpo_pairs([good, bad, tie, tie2], schema="trl", min_reward_margin=0.2)
    assert len(trl_pairs) == 1
    pair = trl_pairs[0]
    assert set(pair.keys()) == {"prompt", "chosen", "rejected"}
    assert [m["role"] for m in pair["prompt"]] == ["system", "user"]
    assert pair["chosen"][-1]["content"] == "Order #402 is shipped and arrives tomorrow."
    assert pair["rejected"][-1]["content"] == "I cannot find order #402."

    openai_pairs = to_dpo_pairs([good, bad], schema="openai", min_reward_margin=0.2)
    assert len(openai_pairs) == 1
    op = openai_pairs[0]
    assert set(op.keys()) == {"input", "preferred_output", "non_preferred_output"}
    assert "messages" in op["input"] and "tools" in op["input"]
    assert op["preferred_output"][0]["role"] == "assistant"
    assert op["non_preferred_output"][0]["role"] == "assistant"
    assert op["preferred_output"][-1]["content"] == "Order #402 is shipped and arrives tomorrow."
    assert op["non_preferred_output"][-1]["content"] == "I cannot find order #402."


def test_eval_record_extracts_tool_sequence_denials_and_approval_edits():
    rec = _sample_record(
        run_id="run_eval",
        tool_outcome="denied",
        edited_arguments=[
            {
                "approval_id": "appr_1",
                "tool_call_id": "call_1",
                "edited_arguments": {"revoke_immediately": True},
            }
        ],
    )
    ev = to_eval_record(rec)
    assert ev["id"] == "run_eval"
    assert ev["input"] == "Check order #402"
    assert ev["target"] == "Order #402 is shipped."
    meta = ev["metadata"]
    assert meta["reward"] == 1.0
    assert meta["tool_sequence"] == ["lookup_order"]
    assert meta["policy_denials"] == ["lookup_order"]
    assert meta["edited_arguments"][0]["edited_arguments"] == {"revoke_immediately": True}
    assert meta["steps_count"] == 2


def test_filtering_and_reward_aggregation_and_redaction(tmp_path):
    secret = "sk-live-secret-training-99999"
    register_credential(secret)

    r_ok = _sample_record(
        run_id="run_ok",
        reward=1.0,
        label="merged",
        tool_obs=f"Authorization: Bearer {secret} password=supersecretvalue",
    )
    r_no_out = _sample_record(run_id="run_no_out", reward=None, label=None)
    r_low = _sample_record(run_id="run_low", reward=0.1, label="closed")

    assert aggregate_reward([{"reward": 0.2}, {"reward": 0.8}], strategy="latest") == 0.8
    assert aggregate_reward([{"reward": 0.2}, {"reward": 0.8}], strategy="mean") == pytest.approx(0.5)
    assert aggregate_reward([{"reward": 0.2}, {"reward": 0.8}], strategy="min") == 0.2
    assert aggregate_reward([{"reward": 0.2}, {"reward": 0.8}], strategy="max") == 0.8

    out_file = tmp_path / "sft.jsonl"
    manifest_file = tmp_path / "sft.manifest.json"
    summary = export_training_dataset(
        [r_ok, r_no_out, r_low],
        fmt="sft",
        filt=ExportFilter(outcome_only=True, min_reward=0.5, label="merged"),
        output_path=out_file,
        manifest_path=manifest_file,
    )
    assert summary.exported_count == 1
    assert summary.skipped_count == 2
    raw_text = out_file.read_text(encoding="utf-8")
    assert secret not in raw_text
    assert "supersecretvalue" not in raw_text
    assert "[REDACTED" in raw_text

    manifest = json.loads(manifest_file.read_text(encoding="utf-8"))
    assert [m["run_id"] for m in manifest["records"]] == ["run_ok"]


@pytest.mark.asyncio
async def test_offline_load_from_jsonl_telemetry_store_preserves_resumed_runs_and_outcomes(tmp_path):
    from omnicoreagent.core.telemetry.store import shared_jsonl_telemetry_store
    from test_telemetry_tool_record import ScriptedModel, _agent

    trace_path = tmp_path / "telemetry" / "traces.jsonl"
    agent = await _agent(
        ScriptedModel(("call_1", "lookup", '{"key": "a"}')),
        telemetry_config={"storage": "jsonl", "storage_path": str(trace_path), "capture": "full"},
    )
    res = await agent.run("inspect alpha", session_id="offline_s")
    await agent.record_outcome(res["run_id"], reward=1.0, label="merged", source="github")
    await agent.cleanup()

    # Load completely offline from JsonlTelemetryStore without instantiating an agent or LLM.
    store = shared_jsonl_telemetry_store(str(trace_path))
    records = await load_training_records_from_store(store)
    assert len(records) == 1
    assert records[0]["run_id"] == res["run_id"]
    assert records[0]["outcomes"][0]["label"] == "merged"
    assert records[0]["outcomes"][0]["reward"] == 1.0
