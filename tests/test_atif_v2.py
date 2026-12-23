"""Comprehensive tests for OmniCoreAgent native ATIF v2.0 support.

Every emitted `.atif-e.jsonl` and `.atif.jsonl` artifact is validated against
BOTH:
  1. The official `atif.validate()` SDK validator (zero errors), AND
  2. The 3 vendored official https://atif.dev/schema/v2.0/ JSON Schema 2020-12
     files under `tests/fixtures/atif_v2/`.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import atif
import pytest
from jsonschema import Draft202012Validator
from referencing import Registry, Resource

SCHEMA_DIR = Path(__file__).parent / "fixtures" / "atif_v2"


def _official_record_validator() -> Draft202012Validator:
    """Build a Draft 2020-12 JSON Schema validator from the vendored official ATIF v2.0 schemas."""
    record_schema = json.loads((SCHEMA_DIR / "atif-record.schema.json").read_text())
    canonical_schema = json.loads((SCHEMA_DIR / "canonical-actions.schema.json").read_text())
    common_schema = json.loads((SCHEMA_DIR / "common-defs.schema.json").read_text())
    registry = Registry().with_resources(
        [
            (record_schema["$id"], Resource.from_contents(record_schema)),
            (canonical_schema["$id"], Resource.from_contents(canonical_schema)),
            (common_schema["$id"], Resource.from_contents(common_schema)),
        ]
    )
    return Draft202012Validator(record_schema, registry=registry)


def assert_strict_atif_v2(path: Path) -> list[dict[str, Any]]:
    """Assert that every NDJSON line at ``path`` passes official JSON Schema 2020-12 AND atif.validate()."""
    validator = _official_record_validator()
    raw_lines = [line for line in path.read_text(encoding="utf-8").splitlines() if line.strip()]
    assert raw_lines, f"empty ATIF file: {path}"
    records = [json.loads(line) for line in raw_lines]
    for index, record in enumerate(records, start=1):
        errors = list(validator.iter_errors(record))
        assert not errors, f"{path.name} line {index} failed JSON Schema 2020-12: {errors[0].message}\n{record}"
    findings = atif.validate(path)
    hard_errors = [f for f in findings if str(getattr(f, "severity", "")).lower().endswith("error")]
    assert not hard_errors, f"{path.name} failed atif.validate(): {hard_errors}"
    return records


def _sample_multi_segment_run() -> tuple[dict[str, Any], dict[str, Any]]:
    """A realistic durable run with:
    - Segment 1 interrupted by SIGKILL (execute + run_code with inner child calls + subagent + approval)
    - Segment 2 resumed continuation (auto-replayed MCP tool + compaction + delayed outcome)
    - WAL record containing an extra tool call that telemetry missed before SIGKILL
    """
    seg1_trace = {
        "trajectory_version": "1",
        "trace_id": "trace_seg_1",
        "run_id": "run_durable_01",
        "session_id": "sess_ops_01",
        "agent_id": "cloudops",
        "status": "interrupted",
        "evidence_status": "partial",
        "started_at": "2026-12-22T10:00:00+00:00",
        "ended_at": "2026-12-22T10:00:05+00:00",
        "harness": {
            "agent_name": "cloudops",
            "agent_version": "0.7.1",
            "model": {"provider": "openai", "model": "gpt-6.1-terra"},
            "sandbox": {
                "provider": "docker",
                "image": "python:3.12-slim",
                "network_policy": {"default": "deny"},
                "working_dir": "/app",
            },
            "mcp_servers": [
                {
                    "name": "cf_docs",
                    "transport_type": "streamable_http",
                    "url": "https://docs.mcp.cloudflare.com/mcp",
                    "status": "connected",
                    "tool_count": 2,
                }
            ],
        },
        "request": {"message": "Diagnose INC-101, run tests, and publish status update."},
        "steps": [
            {
                "step": 1,
                "started_at": "2026-12-22T10:00:00+00:00",
                "ended_at": "2026-12-22T10:00:04+00:00",
                "model_calls": [
                    {
                        "purpose": "agent_turn",
                        "request": {
                            "messages": [
                                {"role": "user", "content": "Diagnose INC-101, run tests, and publish status update."}
                            ],
                            "tools": [
                                {
                                    "type": "function",
                                    "function": {
                                        "name": "execute",
                                        "description": "Run a shell command.",
                                        "parameters": {"type": "object", "properties": {"command": {"type": "string"}}},
                                    },
                                }
                            ],
                        },
                        "response": {
                            "content": "Running checks and publishing update.",
                            "token_details": {
                                "prompt_token_ids": [101, 102, 103],
                                "completion_token_ids": [201, 202],
                                "content": [
                                    {"token": "Run", "logprob": -0.02},
                                    {"token": "ning", "logprob": -0.15},
                                ],
                            },
                        },
                        "facts": {
                            "model": "gpt-6.1-terra",
                            "provider_model": "gpt-6.1-terra-2026-10",
                            "finish_reason": "tool_calls",
                            "latency_ms": 420.5,
                            "provider_response_id": "resp_seg1_step1",
                            "tokens": {"input": 1200, "output": 85, "cached_input": 300, "reasoning": 12},
                            "estimated_cost_usd": 0.0018,
                            "cost_source": "pricing_table",
                        },
                    }
                ],
                "tool_calls": [
                    {
                        "tool_call_id": "call_exec_1",
                        "tool_name": "execute",
                        "provider": "local",
                        "outcome": "success",
                        "arguments": {"command": "pytest -q", "cwd": "/app"},
                        "observation": {"content": "12 passed in 0.4s"},
                        "executions": [
                            {
                                "exit_code": 0,
                                "sandbox_provider": "docker",
                                "matched_rule_ids": ["allow_sandbox_exec"],
                            }
                        ],
                        "governance": [
                            {
                                "effect": "allow",
                                "capability": "process.exec",
                                "matched_rule_ids": ["allow_sandbox_exec"],
                            }
                        ],
                    },
                    {
                        "tool_call_id": "call_code_1",
                        "tool_name": "run_code",
                        "provider": "code",
                        "outcome": "cancelled",
                        "arguments": {"code": "publish_status_update('INC-101')\nwait_sync()"},
                        "code_calls": [
                            {
                                "tool_call_id": "call_code_1.1",
                                "tool_name": "publish_status_update",
                                "provider": "local",
                                "outcome": "success",
                                "arguments": {"incident_id": "INC-101"},
                                "observation": {"content": '{"published": true}'},
                                "governance": [
                                    {
                                        "effect": "ask",
                                        "capability": "tool.local.call",
                                        "approval_id": "approval_1",
                                        "approved_by": "oncall-lead",
                                        "matched_rule_ids": ["publish_needs_approval"],
                                    }
                                ],
                            }
                        ],
                    },
                    {
                        "tool_call_id": "call_sub_1",
                        "tool_name": "delegate_researcher",
                        "provider": "subagent",
                        "outcome": "success",
                        "arguments": {"query": "Check Cloudflare Workers limits"},
                        "observation": {"content": "Workers subrequest limit is 10,000 on Paid."},
                        "child_trajectory": {
                            "trace_id": "trace_child_1",
                            "run_id": "run_child_01",
                            "session_id": "sess_ops_01",
                            "agent_id": "researcher",
                            "status": "completed",
                            "started_at": "2026-12-22T10:00:01+00:00",
                            "ended_at": "2026-12-22T10:00:03+00:00",
                            "steps": [
                                {
                                    "step": 1,
                                    "started_at": "2026-12-22T10:00:01+00:00",
                                    "model_calls": [
                                        {
                                            "purpose": "agent_turn",
                                            "response": {"content": "Workers subrequest limit is 10,000 on Paid."},
                                            "facts": {
                                                "model": "gpt-6.1-terra",
                                                "tokens": {"input": 200, "output": 20},
                                            },
                                        }
                                    ],
                                    "tool_calls": [],
                                }
                            ],
                            "totals": {"tokens": {"input": 200, "output": 20}, "estimated_cost_usd": 0.0002},
                        },
                    },
                ],
            }
        ],
        "totals": {
            "tokens": {"input": 1200, "output": 85, "cached_input": 300, "reasoning": 12},
            "estimated_cost_usd": 0.0018,
        },
    }

    big_doc = "Cloudflare Workers documentation line.\n" * 900  # > 30 KiB (triggers 16 KiB BlobReference!)
    seg2_trace = {
        "trajectory_version": "1",
        "trace_id": "trace_seg_2",
        "run_id": "run_durable_01",
        "session_id": "sess_ops_01",
        "agent_id": "cloudops",
        "status": "completed",
        "evidence_status": "complete",
        "started_at": "2026-12-22T10:00:10+00:00",
        "ended_at": "2026-12-22T10:00:14+00:00",
        "steps": [
            {
                "step": 2,
                "started_at": "2026-12-22T10:00:10+00:00",
                "ended_at": "2026-12-22T10:00:13+00:00",
                "context": [
                    {
                        "type": "context_compression",
                        "trigger": "token_limit",
                        "summary": "Summarized earlier diagnostics.",
                        "tokens_before": 14000,
                        "tokens_after": 3200,
                    }
                ],
                "model_calls": [
                    {
                        "purpose": "agent_turn",
                        "response": {"content": "INC-101 resolved and verified."},
                        "facts": {
                            "model": "gpt-6.1-terra",
                            "finish_reason": "stop",
                            "latency_ms": 310.0,
                            "provider_response_id": "resp_seg2_step2",
                            "tokens": {"input": 900, "output": 45, "cached_input": 400},
                            "estimated_cost_usd": 0.0011,
                        },
                    }
                ],
                "tool_calls": [
                    {
                        "tool_call_id": "call_mcp_1",
                        "tool_name": "search_cloudflare_documentation",
                        "provider": "mcp",
                        "server": "cf_docs",
                        "outcome": "success",
                        "arguments": {"query": "Workers limits"},
                        "observation": {"content": big_doc},
                    }
                ],
            }
        ],
        "outcomes": [
            {
                "outcome_id": "outcome_ci_1",
                "source": "github_actions_ci",
                "reward": 1.0,
                "label": "verified_success",
                "detail": {"pr": 347, "tests_passed": 68},
                "recorded_at": "2026-12-22T10:15:00+00:00",
            }
        ],
        "totals": {
            "tokens": {"input": 900, "output": 45, "cached_input": 400},
            "estimated_cost_usd": 0.0011,
        },
    }

    run_trajectory = {
        "run_id": "run_durable_01",
        "session_id": "sess_ops_01",
        "status": "completed",
        "attempt": 1,
        "segments": [
            {"trace_id": "trace_seg_1", "status": "interrupted", "trajectory": seg1_trace},
            {"trace_id": "trace_seg_2", "status": "completed", "trajectory": seg2_trace},
        ],
    }

    wal_record = {
        "run_id": "run_durable_01",
        "session_id": "sess_ops_01",
        "status": "completed",
        "attempt": 1,
        "trace_ids": ["trace_seg_1", "trace_seg_2"],
        "approvals": [
            {
                "approval_id": "approval_1",
                "tool_call_id": "call_code_1.1",
                "tool_name": "publish_status_update",
                "status": "used",
                "decision": "approve",
                "approver": "oncall-lead",
                "reason": "Public status update needs on-call approval",
                "decided_at": "2026-12-22T10:00:02+00:00",
            }
        ],
        "tool_calls": [
            {
                "tool_call_id": "call_exec_1",
                "tool_name": "execute",
                "provider": "local",
                "idempotent": False,
                "state": "completed",
                "outcome": "success",
                "arguments_digest": "sha256:exec1",
            },
            {
                "tool_call_id": "call_code_1",
                "tool_name": "run_code",
                "provider": "code",
                "idempotent": False,
                "state": "completed",
                "outcome": "unknown",
                "arguments_digest": "sha256:code1",
            },
            {
                "tool_call_id": "call_code_1.1",
                "parent_tool_call_id": "call_code_1",
                "tool_name": "publish_status_update",
                "provider": "local",
                "idempotent": False,
                "state": "completed",
                "outcome": "success",
                "arguments_digest": "sha256:pub1",
            },
            # Committed to WAL right before SIGKILL, never reached telemetry!
            {
                "tool_call_id": "call_code_1.2",
                "parent_tool_call_id": "call_code_1",
                "tool_name": "wait_for_external_sync",
                "provider": "local",
                "idempotent": True,
                "state": "completed",
                "outcome": "unknown",
                "arguments_digest": "sha256:sync2",
            },
            {
                "tool_call_id": "call_mcp_1",
                "tool_name": "search_cloudflare_documentation",
                "provider": "mcp",
                "idempotent": True,
                "state": "completed",
                "outcome": "success",
                "arguments_digest": "sha256:mcp1",
            },
        ],
    }
    return run_trajectory, wal_record


def test_multi_segment_wal_joined_atif_v2_passes_official_schema_and_sdk_validator(tmp_path):
    from omnicoreagent.core.telemetry.atif import (
        GOVERNANCE_EXTENSION_NAMESPACE,
        OUTCOME_EXTENSION_NAMESPACE,
        WAL_EXTENSION_NAMESPACE,
        LocalAtifBlobStore,
        write_atif_v2_bundle,
    )

    run_traj, wal = _sample_multi_segment_run()
    blob_store = LocalAtifBlobStore(tmp_path / "blobs")
    events_path = tmp_path / "trajectory.atif-e.jsonl"
    traj_path = tmp_path / "trajectory.atif.jsonl"

    doc = write_atif_v2_bundle(
        run_traj,
        events_path=events_path,
        trajectory_path=traj_path,
        wal_record=wal,
        blob_store=blob_store,
        agent_name="cloudops",
        agent_version="0.7.1",
        model_name="gpt-6.1-terra",
    )

    # Both `.atif-e.jsonl` and `.atif.jsonl` pass JSON Schema 2020-12 AND atif.validate()!
    event_records = assert_strict_atif_v2(events_path)
    traj_records = assert_strict_atif_v2(traj_path)

    assert event_records[0]["meta"]["schema_version"] == "ATIF-v2.0"
    assert event_records[0]["meta"]["document_type"] == "events"
    assert traj_records[0]["meta"]["schema_version"] == "ATIF-v2.0"
    assert traj_records[0]["meta"]["document_type"] == "trajectories"

    # 3 trajectories: seg1 (root), seg2 (continuation of seg1), child subagent (subagent of seg1)
    trajectories = {r["trajectory_id"]: r["trajectory"] for r in traj_records if r["type"] == "trajectory"}
    assert "trace_seg_1" in trajectories
    assert "trace_seg_2" in trajectories
    assert "trace_child_1" in trajectories
    assert trajectories["trace_seg_2"]["parent_trajectory_id"] == "trace_seg_1"
    assert trajectories["trace_seg_2"]["parent_reason"] == "continuation"
    assert trajectories["trace_child_1"]["parent_trajectory_id"] == "trace_seg_1"
    assert trajectories["trace_child_1"]["parent_reason"] == "subagent"
    assert trajectories["trace_child_1"]["parent_action_id"] == "call_sub_1"

    # Sandbox + MCP server metadata preserved natively on root trajectory
    root = trajectories["trace_seg_1"]
    assert root["environments"][0]["sandbox"]["type"] == "docker"
    assert root["environments"][0]["sandbox"]["network_restricted"] is True
    assert root["agent"]["mcp_servers"][0]["name"] == "cf_docs"

    # Collect all consolidated actions across steps
    steps = [r["step"] for r in traj_records if r["type"] == "step"]
    actions_by_id = {a["action_id"]: a for s in steps for a in (s.get("actions") or [])}

    # Canonical action mappings
    assert actions_by_id["call_exec_1"]["canonical"]["type"] == "shell_command"
    assert actions_by_id["call_exec_1"]["canonical"]["shell_command"]["exit_code"] == 0
    assert actions_by_id["call_code_1"]["canonical"]["type"] == "script_exec"
    assert actions_by_id["call_code_1.1"]["parent_action_id"] == "call_code_1"
    assert actions_by_id["call_sub_1"]["canonical"]["type"] == "subagent"
    assert actions_by_id["call_mcp_1"]["canonical"]["type"] == "mcp_tool"
    assert actions_by_id["call_mcp_1"]["canonical"]["mcp"]["server_name"] == "cf_docs"

    # WAL reconciliation: call_code_1.2 was in WAL even though telemetry missed it on SIGKILL!
    assert "call_code_1.2" in actions_by_id
    assert actions_by_id["call_code_1.2"]["parent_action_id"] == "call_code_1"
    assert actions_by_id["call_code_1.2"]["extensions"][WAL_EXTENSION_NAMESPACE]["wal_reconciled"] is True
    assert actions_by_id["call_exec_1"]["extensions"][WAL_EXTENSION_NAMESPACE]["wal_state"] == "completed"
    assert actions_by_id["call_exec_1"]["extensions"][GOVERNANCE_EXTENSION_NAMESPACE]["matched_rule_ids"] == [
        "allow_sandbox_exec"
    ]

    # Native ApprovalInfo on approved call
    assert actions_by_id["call_code_1.1"]["approval"]["decision"] == "approved"
    assert actions_by_id["call_code_1.1"]["approval"]["authority"] == "user"
    assert actions_by_id["call_code_1.1"]["approval"]["reviewer"] == "oncall-lead"

    # 16 KiB truncation + SHA-256 BlobReference on oversized MCP output
    mcp_part = actions_by_id["call_mcp_1"]["output"][0]
    assert len(mcp_part["text"].encode("utf-8")) <= 16_384
    trunc = mcp_part["modified_fields"]["text"]["truncation"]
    assert trunc["original_bytes"] > 16_384
    assert trunc["blob"]["digest"].startswith("urn:sha256:")
    # BlobStore actually holds the full untruncated payload
    from atif.v2.models import BlobReference

    full_bytes = blob_store.open(BlobReference.model_validate(trunc["blob"])).read()
    assert len(full_bytes) == trunc["original_bytes"]

    # Native Step.compaction + RL token_ids + logprobs
    compaction_steps = [s for s in steps if s.get("compaction")]
    assert len(compaction_steps) == 1
    assert compaction_steps[0]["compaction"]["tokens_before"] == 14000
    assert compaction_steps[0]["compaction"]["tokens_after"] == 3200
    metric_steps = [s for s in steps if (s.get("metrics") or {}).get("completion_token_ids")]
    assert metric_steps[0]["metrics"]["prompt_token_ids"] == [101, 102, 103]
    assert metric_steps[0]["metrics"]["completion_token_ids"] == [201, 202]
    assert metric_steps[0]["metrics"]["logprobs"] == [-0.02, -0.15]

    # Outcome emitted as a valid ExtensionRecord
    ext_records = [r for r in traj_records if r["type"] == "extension"]
    assert any(
        r["extension"]["namespace"] == OUTCOME_EXTENSION_NAMESPACE
        and r["extension"]["data"]["reward"] == 1.0
        and r["extension"]["data"]["source"] == "github_actions_ci"
        for r in ext_records
    )
    assert doc.meta.schema_version == "ATIF-v2.0"


def test_delayed_record_outcome_appends_valid_extension_without_mutating_trajectory(tmp_path):
    from omnicoreagent.core.telemetry.atif import (
        OUTCOME_EXTENSION_NAMESPACE,
        append_outcome_extension,
        build_outcome_extension_record,
        write_atif_v2_bundle,
    )

    run_traj, wal = _sample_multi_segment_run()
    traj_path = tmp_path / "run.atif.jsonl"
    write_atif_v2_bundle(run_traj, trajectory_path=traj_path, wal_record=wal)
    before_bytes = traj_path.read_bytes()

    ext = build_outcome_extension_record(
        {
            "outcome_id": "outcome_human_2",
            "source": "human_reviewer",
            "reward": 0.95,
            "label": "approved_in_prod",
            "detail": {"reviewer": "abiola"},
            "recorded_at": "2026-12-22T12:00:00+00:00",
        },
        session_id="sess_ops_01",
        trajectory_id="trace_seg_2",
    )
    append_outcome_extension(traj_path, ext)

    # Original bytes untouched (strictly append-only!)
    after_bytes = traj_path.read_bytes()
    assert after_bytes.startswith(before_bytes)

    records = assert_strict_atif_v2(traj_path)
    last = records[-1]
    assert last["type"] == "extension"
    assert last["extension"]["namespace"] == OUTCOME_EXTENSION_NAMESPACE
    assert last["extension"]["data"]["outcome_id"] == "outcome_human_2"


@pytest.mark.asyncio
async def test_live_atif_event_writer_and_redis_streams_publisher(tmp_path):
    from omnicoreagent.core.telemetry.atif import (
        AtifEventStreamSink,
        RedisAtifStreamPublisher,
        trajectory_to_atif_events,
    )

    class FakeRedis:
        def __init__(self) -> None:
            self.entries: list[tuple[str, dict[str, str], int | None]] = []

        async def xadd(self, name: str, fields: dict[str, str], maxlen: int | None = None, approximate: bool = True):
            self.entries.append((name, dict(fields), maxlen))
            return f"{len(self.entries)}-0"

    run_traj, wal = _sample_multi_segment_run()
    records = trajectory_to_atif_events(run_traj, wal_record=wal)

    fake_redis = FakeRedis()
    redis_pub = RedisAtifStreamPublisher(client=fake_redis, stream_key="omnicoreagent:atif:events")
    events_path = tmp_path / "live.atif-e.jsonl"

    with AtifEventStreamSink(events_path) as sink:
        for rec in records:
            sink.write(rec)
            await redis_pub.publish(rec)

    assert_strict_atif_v2(events_path)
    assert len(fake_redis.entries) == len(records)
    stream_name, fields, _ = fake_redis.entries[0]
    assert stream_name == "omnicoreagent:atif:events"
    payload = json.loads(fields["data"])
    assert payload["type"] in {"event", "extension"}


def test_atif_plugin_entry_point_and_harbor_v2_adapter_discovery(tmp_path):
    from atif import adapters

    names = {info.format for info in adapters.list_adapters()}
    assert "omnicoreagent" in names, f"Expected omnicoreagent in atif.adapters: {sorted(names)}"

    # Write a native OmniCoreAgent trajectory.json and convert via official `atif.adapters.convert`!
    run_traj, _ = _sample_multi_segment_run()
    native_file = tmp_path / "trajectory.json"
    native_file.write_text(json.dumps(run_traj), encoding="utf-8")

    discovered = adapters.discover_sessions("omnicoreagent", roots=(tmp_path,))
    assert len(discovered) == 1 and discovered[0].path == native_file

    events_out = tmp_path / "out.atif-e.jsonl"
    traj_out = tmp_path / "out.atif.jsonl"
    res1 = adapters.convert(native_file, events_out, from_format="omnicoreagent", to_format="atif-e@2.0")
    assert res1.records_written > 0
    res2 = adapters.convert(events_out, traj_out, from_format="atif-e@2.0")
    assert res2.records_written > 0
    assert_strict_atif_v2(events_out)
    traj_records = assert_strict_atif_v2(traj_out)
    # Harbor 0.31+ converts via atif.adapters without a custom normalizer; canonical
    # overlays must survive adapter import + default consolidation untouched.
    actions_by_id = {
        a["action_id"]: a
        for r in traj_records
        if r.get("type") == "step"
        for a in (r["step"].get("actions") or [])
    }
    assert actions_by_id["call_exec_1"]["canonical"]["type"] == "shell_command"
    assert actions_by_id["call_code_1"]["canonical"]["type"] == "script_exec"
    assert actions_by_id["call_mcp_1"]["canonical"]["type"] == "mcp_tool"


@pytest.mark.asyncio
async def test_atif_telemetry_exporter_and_delayed_outcome_hook(tmp_path):
    from omnicoreagent.core.telemetry import (
        AtifTelemetryExporter,
        TelemetryTrace,
        TelemetryTraceMetadata,
        TraceStatus,
        build_telemetry_exporter,
    )
    from omnicoreagent.core.telemetry.atif import OUTCOME_EXTENSION_NAMESPACE

    exporter = build_telemetry_exporter("atif", output_dir=tmp_path / "atif_out")
    assert isinstance(exporter, AtifTelemetryExporter)

    trace = TelemetryTrace(
        trace_id="trace_exporter_1",
        root_span_id="span_root_1",
        run_id="run_exporter_1",
        session_id="sess_exporter_1",
        agent_id="ops",
        status=TraceStatus.COMPLETED,
        metadata=TelemetryTraceMetadata(
            agent_name="ops",
            model_provider="openai",
            model="gpt-6.1-terra",
        ),
    )

    result = await exporter.export_trace(trace)
    assert result.exporter == "atif"
    assert result.metadata["schema_version"] == "ATIF-v2.0"

    events_path = Path(result.metadata["events_path"])
    traj_path = Path(result.metadata["trajectory_path"])
    assert_strict_atif_v2(events_path)
    assert_strict_atif_v2(traj_path)

    # Delayed outcome appends cleanly to BOTH files without mutating existing bytes
    before_traj = traj_path.read_bytes()
    await exporter.append_outcome(
        "trace_exporter_1",
        {
            "outcome_id": "outcome_delayed_1",
            "source": "eval_harness",
            "reward": 1.0,
            "label": "passed",
            "detail": {"suite": "e2e"},
        },
        session_id="sess_exporter_1",
        run_id="run_exporter_1",
    )
    assert traj_path.read_bytes().startswith(before_traj)
    events_records = assert_strict_atif_v2(events_path)
    traj_records = assert_strict_atif_v2(traj_path)
    assert events_records[-1]["extension"]["namespace"] == OUTCOME_EXTENSION_NAMESPACE
    assert traj_records[-1]["extension"]["namespace"] == OUTCOME_EXTENSION_NAMESPACE
    assert traj_records[-1]["extension"]["data"]["reward"] == 1.0


def test_cache_write_tokens_flow_from_llm_usage_into_atif_step_and_final_metrics(tmp_path):
    from omnicoreagent.core.agents.llm_response import extract_response_usage
    from omnicoreagent.core.telemetry.atif import write_atif_v2_bundle
    from omnicoreagent.core.telemetry.models import (
        ActorType,
        TelemetryActor,
        TelemetryEvent,
        TelemetryTrace,
        TelemetryTraceMetadata,
        TraceStatus,
    )
    from omnicoreagent.core.telemetry.summary import summarize_trace

    raw_response = {
        "usage": {
            "prompt_tokens": 1200,
            "completion_tokens": 180,
            "total_tokens": 1380,
            "cache_creation_input_tokens": 640,
            "prompt_tokens_details": {"cached_tokens": 320},
        }
    }
    usage = extract_response_usage(raw_response)
    assert usage is not None
    assert usage.details["cached_input_tokens"] == 320
    assert usage.details["cache_write_tokens"] == 640

    model_actor = TelemetryActor(type=ActorType.MODEL, id="claude-sonnet-4-6")
    trace = TelemetryTrace(
        trace_id="trace_cache_write",
        root_span_id="span_root",
        run_id="run_cache_write",
        session_id="sess_cache_write",
        agent_id="cache-agent",
        status=TraceStatus.COMPLETED,
        metadata=TelemetryTraceMetadata(
            agent_name="cache-agent",
            model_provider="anthropic",
            model="claude-sonnet-4-6",
        ),
        events=[
            TelemetryEvent(
                trace_id="trace_cache_write",
                span_id="span_root",
                event_type="model_call",
                actor=model_actor,
                metadata={"purpose": "agent_turn"},
            ),
            TelemetryEvent(
                trace_id="trace_cache_write",
                span_id="span_root",
                event_type="model_response",
                actor=model_actor,
                metadata={
                    "model_call": {
                        "purpose": "agent_turn",
                        "tokens": {
                            "input": 1200,
                            "output": 180,
                            "total": 1380,
                            "cached_input": 320,
                            "cache_write": 640,
                        },
                        "estimated_cost_usd": 0.0042,
                        "cost_source": "price_table",
                        "latency_ms": 420.0,
                    }
                },
            ),
        ],
    )
    summary = summarize_trace(trace)
    assert summary["tokens"]["cache_write"] == 640

    traj_path = tmp_path / "cache_write.atif.jsonl"
    write_atif_v2_bundle(trace, trajectory_path=traj_path)
    records = assert_strict_atif_v2(traj_path)
    traj_row = next(r for r in records if r["type"] == "trajectory")
    final_metrics = traj_row["trajectory"]["final_metrics"]
    assert final_metrics["total_cache_read_tokens"] == 320
    assert final_metrics["total_cache_write_tokens"] == 640
    assert final_metrics["total_llm_calls"] == 1
    assert final_metrics["total_duration_ms"] >= 0


def test_budget_halt_surfaces_runtime_status_in_governance_extension(tmp_path):
    from omnicoreagent.core.telemetry.atif import GOVERNANCE_EXTENSION_NAMESPACE, write_atif_v2_bundle

    budget_trace = {
        "trajectory_version": "1",
        "trace_id": "trace_budget_halt",
        "run_id": "run_budget_halt",
        "session_id": "sess_budget_halt",
        "agent_id": "budget-agent",
        "status": "awaiting_budget",
        "started_at": "2026-12-23T10:00:00+00:00",
        "ended_at": "2026-12-23T10:00:05+00:00",
        "harness": {"agent_name": "budget-agent", "model": {"provider": "openai", "model": "gpt-6.1-terra"}},
        "steps": [],
    }
    traj_path = tmp_path / "budget_halt.atif.jsonl"
    write_atif_v2_bundle(budget_trace, trajectory_path=traj_path)
    records = assert_strict_atif_v2(traj_path)
    traj_row = next(r for r in records if r["type"] == "trajectory")
    assert traj_row["trajectory"]["status"] == "running"
    gov_ext = traj_row["trajectory"]["extensions"][GOVERNANCE_EXTENSION_NAMESPACE]
    assert gov_ext["runtime_status"] == "awaiting_budget"


