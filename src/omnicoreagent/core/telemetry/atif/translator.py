"""Translate OmniCoreAgent trajectories + WAL state into native ATIF v2.0 streams and documents.

Reuses the official ``atif==2.0.0`` SDK primitives directly:
  - ``atif.adapters._common.events.make_atif_event`` for event record framing
  - ``atif.parse_record`` + ``atif.consolidate`` for Three-Phase consolidation
  - ``atif.normalize_document_actions`` with ``OmniCoreAgentActionNormalizer`` + ``BuiltinActionNormalizer``
  - ``atif.dump`` for consolidated ``.atif.jsonl`` emission
"""

from __future__ import annotations

from datetime import datetime, timezone
import json
from pathlib import Path
from typing import Any, Mapping, Sequence

import atif
from atif.adapters._common.events import make_atif_event
from atif.v2.documents import AtifTrajectoriesDocument

from omnicoreagent.core.telemetry.atif.blobs import (
    DEFAULT_INLINE_LIMIT_BYTES,
    build_text_output_part,
)
from omnicoreagent.core.telemetry.atif.normalizer import (
    GOVERNANCE_EXTENSION_NAMESPACE,
    OUTCOME_EXTENSION_NAMESPACE,
    TOOL_META_EXTENSION_NAMESPACE,
    WAL_EXTENSION_NAMESPACE,
    build_omnicoreagent_normalizer,
)
from omnicoreagent.core.telemetry.atif.outcomes import build_outcome_extension_record
from omnicoreagent.core.telemetry.atif.stream import AtifEventStreamSink
from omnicoreagent.core.telemetry.models import TelemetryTrace
from omnicoreagent.core.telemetry.trajectory import build_trajectory

EPOCH_ISO = "1970-01-01T00:00:00Z"


def _rfc3339(value: Any, fallback: str = EPOCH_ISO) -> str:
    if isinstance(value, datetime):
        return value.astimezone(timezone.utc).isoformat().replace("+00:00", "Z")
    if isinstance(value, str) and value.strip():
        text = value.strip()
        if text.endswith("+00:00"):
            return text[:-6] + "Z"
        return text
    return fallback


def _map_status(status: Any) -> str:
    raw = str(status or "").strip().lower()
    mapping = {
        "success": "completed",
        "completed": "completed",
        "ok": "completed",
        "interrupted": "cancelled",
        "cancelled": "cancelled",
        "canceled": "cancelled",
        "error": "failed",
        "failed": "failed",
        "blocked": "failed",
        "timeout": "failed",
        "max_steps": "max_steps",
        "context_limit": "context_limit",
        "running": "running",
        "awaiting_approval": "running",
        "awaiting_budget": "running",
    }
    return mapping.get(raw, "completed")


def _map_stop_reason(reason: Any) -> str | None:
    if not reason:
        return None
    raw = str(reason).strip().lower()
    mapping = {
        "stop": "completed",
        "end_turn": "completed",
        "completed": "completed",
        "tool_calls": "tools",
        "tool_use": "tools",
        "tools": "tools",
        "length": "max_tokens",
        "max_tokens": "max_tokens",
        "context_limit": "context_limit",
        "content_filter": "refused",
        "refused": "refused",
        "cancelled": "cancelled",
        "timeout": "timed_out",
        "timed_out": "timed_out",
        "error": "errored",
        "errored": "errored",
    }
    return mapping.get(raw, raw)


def _map_cost_source(source: Any) -> str | None:
    if not source:
        return None
    raw = str(source).strip().lower()
    if raw in {"reported", "provider", "billing"}:
        return "reported"
    return "estimated"


def _map_compaction_trigger(trigger: Any) -> str:
    raw = str(trigger or "").strip().lower()
    mapping = {
        "token_limit": "limit",
        "context_limit": "limit",
        "limit": "limit",
        "manual": "manual",
        "agent": "agent",
        "subagent_handoff": "subagent_handoff",
        "pruning": "pruning",
        "injection": "injection",
    }
    return mapping.get(raw, "limit")


def _map_executor(provider: str | None) -> str:
    raw = (provider or "").strip().lower()
    if raw in {"mcp", "remote"}:
        return "external"
    if raw in {"code", "sandbox", "shell"}:
        return "environment"
    return "client"


def _parse_arguments(call: Mapping[str, Any]) -> dict[str, Any] | None:
    raw = call.get("raw_arguments")
    arguments = raw if raw is not None else call.get("arguments")
    if arguments is None:
        return None
    if isinstance(arguments, str):
        try:
            parsed = json.loads(arguments)
            if isinstance(parsed, dict):
                return parsed
            return {"value": parsed}
        except (TypeError, ValueError):
            return {"raw": arguments}
    if isinstance(arguments, Mapping):
        return dict(arguments)
    return {"value": arguments}


def _extract_tool_definitions(trace: Mapping[str, Any]) -> list[dict[str, Any]]:
    """Extract OpenAI/function-calling tool schemas from the first model call that carried them."""
    for step in trace.get("steps") or []:
        if not isinstance(step, Mapping):
            continue
        for call in step.get("model_calls") or []:
            if not isinstance(call, Mapping):
                continue
            tools = (call.get("request") or {}).get("tools")
            if not isinstance(tools, list) or not tools:
                continue
            defs: list[dict[str, Any]] = []
            seen: set[str] = set()
            for item in tools:
                if not isinstance(item, Mapping):
                    continue
                fn = item.get("function") if isinstance(item.get("function"), Mapping) else item
                name = str(fn.get("name") or "").strip()
                if not name or name in seen:
                    continue
                seen.add(name)
                entry: dict[str, Any] = {"name": name}
                if fn.get("description"):
                    entry["description"] = str(fn["description"])
                params = fn.get("parameters") or fn.get("input_schema")
                if isinstance(params, Mapping):
                    entry["input_schema"] = dict(params)
                defs.append(entry)
            if defs:
                return defs
    return []


def _extract_instruction(trace: Mapping[str, Any]) -> str:
    req = trace.get("request")
    if isinstance(req, Mapping):
        msg = req.get("message") or req.get("query") or req.get("instruction")
        if isinstance(msg, str) and msg.strip():
            return msg
    for step in trace.get("steps") or []:
        if not isinstance(step, Mapping):
            continue
        for call in step.get("model_calls") or []:
            if not isinstance(call, Mapping):
                continue
            for message in reversed((call.get("request") or {}).get("messages") or []):
                if isinstance(message, Mapping) and message.get("role") == "user":
                    content = message.get("content")
                    if isinstance(content, str) and content.strip():
                        return content
    return ""


def _build_environments(harness: Mapping[str, Any]) -> list[dict[str, Any]]:
    sandbox = harness.get("sandbox")
    if not isinstance(sandbox, Mapping) or not sandbox:
        return []
    sandbox_meta: dict[str, Any] = {}
    if sandbox.get("provider"):
        sandbox_meta["type"] = str(sandbox["provider"])
    if sandbox.get("image"):
        sandbox_meta["image"] = str(sandbox["image"])
    net = sandbox.get("network_policy")
    if isinstance(net, Mapping):
        default_net = str(net.get("default") or "").lower()
        if default_net in {"deny", "none", "disabled", "restricted"}:
            sandbox_meta["network_restricted"] = True
        elif default_net in {"allow", "open"}:
            sandbox_meta["network_restricted"] = False
    elif isinstance(sandbox.get("network_restricted"), bool):
        sandbox_meta["network_restricted"] = sandbox["network_restricted"]
    if isinstance(sandbox.get("filesystem_restricted"), bool):
        sandbox_meta["filesystem_restricted"] = sandbox["filesystem_restricted"]
    if isinstance(sandbox.get("writable_roots"), list):
        sandbox_meta["writable_roots"] = [str(p) for p in sandbox["writable_roots"]]

    env: dict[str, Any] = {"name": "sandbox"}
    if sandbox.get("working_dir"):
        env["cwd"] = str(sandbox["working_dir"])
    if sandbox_meta:
        env["sandbox"] = sandbox_meta
    return [env]


def _build_mcp_servers(harness: Mapping[str, Any]) -> list[dict[str, Any]]:
    servers: list[dict[str, Any]] = []
    for item in harness.get("mcp_servers") or []:
        if not isinstance(item, Mapping) or not item.get("name"):
            continue
        entry: dict[str, Any] = {"name": str(item["name"])}
        transport = item.get("transport_type") or item.get("transport")
        if transport:
            t_str = str(transport).replace("-", "_")
            entry["transport"] = t_str
        if item.get("url") or item.get("uri"):
            entry["uri"] = str(item.get("url") or item.get("uri"))
        if item.get("command"):
            entry["command"] = str(item["command"])
        if isinstance(item.get("args"), list) and item["args"]:
            entry["args"] = [str(a) for a in item["args"]]
        if item.get("version"):
            entry["version"] = str(item["version"])
        mcp_ext: dict[str, Any] = {}
        if item.get("status") is not None:
            mcp_ext["status"] = str(item["status"])
        if item.get("tool_count") is not None:
            mcp_ext["tool_count"] = int(item["tool_count"])
        if item.get("error"):
            mcp_ext["error"] = str(item["error"])
        if mcp_ext:
            entry["extensions"] = {"com.omnicoreagent.mcp": mcp_ext}
        servers.append(entry)
    return servers


def _build_model_metadata(
    harness: Mapping[str, Any],
    *,
    model_name: str | None = None,
    provider_override: str | None = None,
) -> dict[str, Any] | None:
    model_info = harness.get("model") if isinstance(harness.get("model"), Mapping) else {}
    resolved_name = model_name or model_info.get("model") or model_info.get("name")
    resolved_provider = provider_override or model_info.get("provider")
    if not resolved_name and not resolved_provider:
        return None
    meta: dict[str, Any] = {}
    if resolved_name:
        meta["name"] = str(resolved_name)
    if resolved_provider:
        meta["provider"] = str(resolved_provider)
    return meta


def _build_step_metrics(call: Mapping[str, Any] | None) -> dict[str, Any] | None:
    if not isinstance(call, Mapping):
        return None
    facts = call.get("facts") if isinstance(call.get("facts"), Mapping) else {}
    tokens = facts.get("tokens") if isinstance(facts.get("tokens"), Mapping) else {}
    response = call.get("response") if isinstance(call.get("response"), Mapping) else {}
    token_details = (
        response.get("token_details")
        if isinstance(response.get("token_details"), Mapping)
        else {}
    )

    metrics: dict[str, Any] = {}
    if tokens.get("input") is not None:
        metrics["input_tokens"] = int(tokens["input"])
    if tokens.get("output") is not None:
        metrics["output_tokens"] = int(tokens["output"])
    if tokens.get("cached_input") is not None:
        metrics["cache_read_tokens"] = int(tokens["cached_input"])
    if tokens.get("cache_write") is not None:
        metrics["cache_write_tokens"] = int(tokens["cache_write"])
    if tokens.get("reasoning") is not None:
        metrics["reasoning_tokens"] = int(tokens["reasoning"])
    if facts.get("estimated_cost_usd") is not None:
        metrics["cost_usd"] = float(facts["estimated_cost_usd"])
    cost_src = _map_cost_source(facts.get("cost_source"))
    if cost_src:
        metrics["cost_source"] = cost_src
    if facts.get("latency_ms") is not None:
        metrics["duration_ms"] = float(facts["latency_ms"])
    if facts.get("provider_response_id"):
        metrics["response_id"] = str(facts["provider_response_id"])
    if isinstance(facts.get("retries"), list) and facts["retries"]:
        metrics["retry_count"] = len(facts["retries"])

    # Exact token IDs and logprobs prevent retokenization drift in RL trainers (GRPO/PPO).
    prompt_ids = token_details.get("prompt_token_ids")
    if isinstance(prompt_ids, list) and prompt_ids:
        metrics["prompt_token_ids"] = [int(x) for x in prompt_ids if isinstance(x, int) and not isinstance(x, bool)]
    completion_ids = token_details.get("completion_token_ids")
    if isinstance(completion_ids, list) and completion_ids:
        metrics["completion_token_ids"] = [
            int(x) for x in completion_ids if isinstance(x, int) and not isinstance(x, bool)
        ]

    logprobs: list[float] = []
    if isinstance(token_details.get("logprobs"), list):
        logprobs = [float(x) for x in token_details["logprobs"] if isinstance(x, (int, float))]
    elif isinstance(token_details.get("content"), list):
        for entry in token_details["content"]:
            if isinstance(entry, Mapping) and isinstance(entry.get("logprob"), (int, float)):
                logprobs.append(float(entry["logprob"]))
    if logprobs:
        metrics["logprobs"] = logprobs

    return metrics or None


def _build_compaction_info(step: Mapping[str, Any]) -> dict[str, Any] | None:
    for item in step.get("context") or []:
        if not isinstance(item, Mapping):
            continue
        kind = str(item.get("type") or item.get("event") or "").lower()
        if kind in {"context_compression", "compaction", "summarization", "context_summary"} or (
            item.get("tokens_before") is not None and item.get("tokens_after") is not None
        ):
            compaction: dict[str, Any] = {
                "trigger": _map_compaction_trigger(item.get("trigger")),
            }
            if item.get("boundary") in {"replace", "truncate", "append"}:
                compaction["boundary"] = item["boundary"]
            if item.get("summary"):
                compaction["summary"] = str(item["summary"])
            if item.get("tokens_before") is not None:
                compaction["tokens_before"] = int(item["tokens_before"])
            if item.get("tokens_after") is not None:
                compaction["tokens_after"] = int(item["tokens_after"])
            return compaction
    return None


def _build_approval_info(
    call: Mapping[str, Any],
    wal_approvals_by_call: Mapping[str, Mapping[str, Any]],
    wal_approvals_by_id: Mapping[str, Mapping[str, Any]],
) -> dict[str, Any] | None:
    call_id = str(call.get("tool_call_id") or "")
    wal_approval = wal_approvals_by_call.get(call_id)
    gov_list = [g for g in (call.get("governance") or []) if isinstance(g, Mapping)]
    ask_gov = next(
        (g for g in gov_list if str(g.get("effect") or "").lower() == "ask" or g.get("approval_id")),
        None,
    )
    if wal_approval is None and ask_gov and ask_gov.get("approval_id"):
        wal_approval = wal_approvals_by_id.get(str(ask_gov["approval_id"]))

    if wal_approval is None and ask_gov is None:
        return None

    raw_decision = str(
        (wal_approval or {}).get("decision")
        or (ask_gov or {}).get("decision")
        or ("approved" if (ask_gov or {}).get("approved_by") else "")
    ).strip().lower()
    if raw_decision in {"approve", "approved", "allow", "used"}:
        decision = "approved"
    elif raw_decision in {"deny", "denied", "reject", "rejected"}:
        decision = "rejected"
    elif raw_decision == "timeout":
        decision = "timeout"
    else:
        decision = "approved" if (wal_approval or {}).get("status") == "used" else "rejected"

    reviewer = (
        (wal_approval or {}).get("approver")
        or (ask_gov or {}).get("approved_by")
        or (ask_gov or {}).get("reviewer")
    )
    reviewer_str = str(reviewer).strip() if reviewer else None
    if reviewer_str and reviewer_str not in {"omnicoreagent-cli", "policy", "system"}:
        authority = "user"
    elif reviewer_str == "omnicoreagent-cli":
        authority = "policy"
    else:
        authority = "user" if wal_approval else "policy"

    approval: dict[str, Any] = {
        "decision": decision,
        "authority": authority,
    }
    if reviewer_str:
        approval["reviewer"] = reviewer_str
    reason = (wal_approval or {}).get("reason") or (wal_approval or {}).get("note") or (ask_gov or {}).get("reason")
    if reason:
        approval["reason"] = str(reason)
    decided_at = (wal_approval or {}).get("decided_at")
    if decided_at:
        approval["decision_time"] = _rfc3339(decided_at)
    return approval


def _build_action_payload(
    call: Mapping[str, Any],
    *,
    parent_action_id: str | None,
    wal_entry: Mapping[str, Any] | None,
    wal_reconciled: bool,
    wal_approvals_by_call: Mapping[str, Mapping[str, Any]],
    wal_approvals_by_id: Mapping[str, Mapping[str, Any]],
    blob_store: Any | None,
    inline_limit_bytes: int,
    fallback_time: str,
) -> dict[str, Any]:
    action_id = str(call.get("tool_call_id") or "")
    tool_name = str(call.get("tool_name") or "unknown_tool")
    provider = str(call.get("provider") or (wal_entry or {}).get("provider") or "local").lower()
    server = call.get("server") or (wal_entry or {}).get("server")

    action: dict[str, Any] = {
        "action_id": action_id,
        "type": "tool",
        "executor": _map_executor(provider),
        "name": tool_name,
    }
    if parent_action_id:
        action["parent_action_id"] = parent_action_id

    arguments = _parse_arguments(call)
    if arguments is not None:
        action["arguments"] = arguments

    outcome_raw = str(call.get("outcome") or (wal_entry or {}).get("outcome") or "").lower()
    error_obj = call.get("error")
    if outcome_raw in {"error", "failed", "denied", "cancelled", "timeout", "unknown"} or error_obj:
        action["errored"] = True
        if isinstance(error_obj, Mapping):
            err_info: dict[str, Any] = {}
            if error_obj.get("type") or error_obj.get("code"):
                err_info["code"] = str(error_obj.get("type") or error_obj.get("code"))
            if error_obj.get("message"):
                err_info["message"] = str(error_obj["message"])
            if err_info:
                action["error"] = err_info
        elif error_obj:
            action["error"] = {"message": str(error_obj)}
        elif outcome_raw in {"cancelled", "unknown", "denied", "timeout"}:
            action["error"] = {"code": outcome_raw, "message": f"Tool call ended with outcome={outcome_raw}"}
    else:
        action["errored"] = False

    # Output content (with 16 KiB head truncation + SHA-256 BlobReference).
    observation = call.get("observation") if isinstance(call.get("observation"), Mapping) else {}
    content = observation.get("content")
    if content is None and error_obj is not None:
        content = error_obj.get("message") if isinstance(error_obj, Mapping) else str(error_obj)
    if content is not None:
        text = content if isinstance(content, str) else json.dumps(content, ensure_ascii=False, default=str)
        action["output"] = [
            build_text_output_part(
                text,
                blob_store=blob_store,
                inline_limit_bytes=inline_limit_bytes,
                filename=f"{action_id or tool_name}.txt",
            )
        ]

    # Native ApprovalInfo when governance/WAL recorded an approval decision.
    approval = _build_approval_info(call, wal_approvals_by_call, wal_approvals_by_id)
    if approval:
        action["approval"] = approval

    # Extensions: tool metadata (used by OmniCoreAgentActionNormalizer), WAL, and Governance.
    extensions: dict[str, dict[str, Any]] = {}
    executions = [e for e in (call.get("executions") or []) if isinstance(e, Mapping)]
    first_exec = executions[0] if executions else {}
    tool_meta: dict[str, Any] = {"provider": provider, "tool_name": tool_name}
    if server:
        tool_meta["server"] = str(server)
    if first_exec.get("exit_code") is not None:
        tool_meta["exit_code"] = int(first_exec["exit_code"])
    child_traj = call.get("child_trajectory")
    if isinstance(child_traj, Mapping):
        if child_traj.get("trace_id"):
            tool_meta["child_trajectory_id"] = str(child_traj["trace_id"])
        if child_traj.get("agent_id"):
            tool_meta["subagent_name"] = str(child_traj["agent_id"])
    extensions[TOOL_META_EXTENSION_NAMESPACE] = tool_meta

    if wal_entry is not None or wal_reconciled:
        wal_ext: dict[str, Any] = {"wal_reconciled": wal_reconciled}
        if wal_entry:
            if wal_entry.get("state") is not None:
                wal_ext["wal_state"] = str(wal_entry["state"])
            if wal_entry.get("outcome") is not None:
                wal_ext["wal_outcome"] = str(wal_entry["outcome"])
            if wal_entry.get("idempotent") is not None:
                wal_ext["idempotent"] = bool(wal_entry["idempotent"])
            if wal_entry.get("arguments_digest"):
                wal_ext["arguments_digest"] = str(wal_entry["arguments_digest"])
        extensions[WAL_EXTENSION_NAMESPACE] = wal_ext

    gov_entries = [g for g in (call.get("governance") or []) if isinstance(g, Mapping)]
    matched_rules: list[str] = []
    for g in gov_entries:
        for rule_id in g.get("matched_rule_ids") or []:
            if str(rule_id) not in matched_rules:
                matched_rules.append(str(rule_id))
    for rule_id in first_exec.get("matched_rule_ids") or []:
        if str(rule_id) not in matched_rules:
            matched_rules.append(str(rule_id))
    if gov_entries or matched_rules or first_exec.get("sandbox_provider"):
        gov_ext: dict[str, Any] = {}
        if matched_rules:
            gov_ext["matched_rule_ids"] = matched_rules
        if gov_entries:
            last_gov = gov_entries[-1]
            if last_gov.get("effect"):
                gov_ext["effect"] = str(last_gov["effect"])
            if last_gov.get("capability"):
                gov_ext["capability"] = str(last_gov["capability"])
            if last_gov.get("approval_id"):
                gov_ext["approval_id"] = str(last_gov["approval_id"])
            if last_gov.get("approved_by"):
                gov_ext["approved_by"] = str(last_gov["approved_by"])
        if first_exec.get("sandbox_provider"):
            gov_ext["sandbox_provider"] = str(first_exec["sandbox_provider"])
        extensions[GOVERNANCE_EXTENSION_NAMESPACE] = gov_ext

    if extensions:
        action["extensions"] = extensions

    if call.get("started_at"):
        action["start_time"] = _rfc3339(call["started_at"], fallback_time)
    if call.get("ended_at"):
        action["end_time"] = _rfc3339(call["ended_at"], fallback_time)

    # Populate Action.canonical directly on emitted events so Harbor 0.31+ adapter
    # imports, Redis Streams consumers, and live .atif-e.jsonl readers keep canonical
    # overlays even when consolidated with ATIF's default BuiltinActionNormalizer.
    from atif.v2.models import Action as AtifAction

    canonical = build_omnicoreagent_normalizer().normalize(AtifAction.model_validate(action))
    if canonical is not None:
        action["canonical"] = canonical.model_dump(mode="json", exclude_none=True)

    return action


def _extract_segments(source: Mapping[str, Any]) -> list[dict[str, Any]]:
    segments = source.get("segments")
    if isinstance(segments, list) and segments:
        result: list[dict[str, Any]] = []
        for seg in segments:
            if not isinstance(seg, Mapping):
                continue
            traj = seg.get("trajectory")
            if isinstance(traj, Mapping) and traj:
                merged = dict(traj)
                if not merged.get("trace_id") and seg.get("trace_id"):
                    merged["trace_id"] = seg["trace_id"]
                if not merged.get("status") and seg.get("status"):
                    merged["status"] = seg["status"]
                result.append(merged)
        if result:
            return result
    return [dict(source)]


def _build_final_metrics(trace: Mapping[str, Any]) -> dict[str, Any] | None:
    totals = trace.get("totals")
    if not isinstance(totals, Mapping) or not totals:
        return None
    tokens = totals.get("tokens") if isinstance(totals.get("tokens"), Mapping) else {}
    fm: dict[str, Any] = {}
    if tokens.get("input") is not None:
        fm["total_input_tokens"] = int(tokens["input"])
    if tokens.get("output") is not None:
        fm["total_output_tokens"] = int(tokens["output"])
    if tokens.get("cached_input") is not None:
        fm["total_cache_read_tokens"] = int(tokens["cached_input"])
    if tokens.get("cache_write") is not None:
        fm["total_cache_write_tokens"] = int(tokens["cache_write"])
    if tokens.get("reasoning") is not None:
        fm["total_reasoning_tokens"] = int(tokens["reasoning"])
    if totals.get("estimated_cost_usd") is not None:
        fm["total_cost_usd"] = float(totals["estimated_cost_usd"])
    if totals.get("duration_ms") is not None:
        fm["total_duration_ms"] = float(totals["duration_ms"])
    model_calls = totals.get("model_calls")
    if isinstance(model_calls, Mapping) and model_calls.get("total") is not None:
        fm["total_llm_calls"] = int(model_calls["total"])
    if totals.get("steps") is not None:
        fm["total_steps"] = int(totals["steps"])
    return fm or None


def trajectory_to_atif_events(
    source: Mapping[str, Any] | TelemetryTrace,
    *,
    wal_record: Mapping[str, Any] | None = None,
    blob_store: Any | None = None,
    inline_limit_bytes: int = DEFAULT_INLINE_LIMIT_BYTES,
    session_id: str | None = None,
    agent_name: str | None = None,
    agent_version: str | None = None,
    model_name: str | None = None,
) -> list[dict[str, Any]]:
    """Convert an OmniCoreAgent run trajectory (or single trace) + WAL record into ATIF v2.0 events.

    Returns a list of ATIF v2.0 ``EventRecord`` and ``ExtensionRecord`` dictionaries ready
    for streaming via ``AtifEventStreamSink``, publishing to ``RedisAtifStreamPublisher``,
    or consolidating via ``consolidate_to_atif_v2(...)``.
    """
    payload: Mapping[str, Any]
    if isinstance(source, TelemetryTrace):
        payload = build_trajectory(source)
    else:
        payload = source

    segments = _extract_segments(payload)
    first_seg = segments[0] if segments else {}
    run_id = str(payload.get("run_id") or first_seg.get("run_id") or (wal_record or {}).get("run_id") or "")
    resolved_session_id = str(
        session_id
        or payload.get("session_id")
        or first_seg.get("session_id")
        or (wal_record or {}).get("session_id")
        or run_id
        or "omnicoreagent-session"
    )
    first_timestamp = _rfc3339(first_seg.get("started_at"), EPOCH_ISO)

    # Index WAL tool calls & approvals so every telemetry action can be enriched
    # and any SIGKILL-orphaned WAL call missing from telemetry is reconciled.
    wal_calls: list[Mapping[str, Any]] = [
        c for c in ((wal_record or {}).get("tool_calls") or payload.get("tool_calls") or []) if isinstance(c, Mapping)
    ]
    wal_calls_by_id: dict[str, Mapping[str, Any]] = {
        str(c["tool_call_id"]): c for c in wal_calls if c.get("tool_call_id")
    }
    wal_approvals: list[Mapping[str, Any]] = [
        a for a in ((wal_record or {}).get("approvals") or payload.get("approvals") or []) if isinstance(a, Mapping)
    ]
    wal_approvals_by_call = {str(a["tool_call_id"]): a for a in wal_approvals if a.get("tool_call_id")}
    wal_approvals_by_id = {str(a["approval_id"]): a for a in wal_approvals if a.get("approval_id")}

    events: list[dict[str, Any]] = []
    event_counter = 0

    def next_event_id(prefix: str) -> str:
        nonlocal event_counter
        event_counter += 1
        return f"ev_{prefix}_{event_counter}"

    # 1. Session-level event (ATIF v2.0 requires session events to omit trajectory_id;
    #    SessionEvent omits start_time/end_time because the consolidator derives them).
    session_payload: dict[str, Any] = {
        "title": f"OmniCoreAgent run {run_id}" if run_id else "OmniCoreAgent session",
    }
    if run_id:
        session_payload["extensions"] = {
            WAL_EXTENSION_NAMESPACE: {
                "run_id": run_id,
                "attempt": int(payload.get("attempt") or (wal_record or {}).get("attempt") or 1),
            }
        }
    events.append(
        make_atif_event(
            session_id=resolved_session_id,
            event_id=next_event_id("session"),
            timestamp=first_timestamp,
            session=session_payload,
        )
    )

    emitted_action_ids: set[str] = set()
    action_location: dict[str, tuple[str, str, str]] = {}  # action_id -> (trajectory_id, response_id, timestamp)
    last_step_location: tuple[str, str, str] | None = None
    last_trajectory_id: str | None = None
    collected_outcomes: list[tuple[str, Mapping[str, Any]]] = []
    seen_outcome_ids: set[str] = set()

    def _collect_outcomes(traj_id: str, container: Mapping[str, Any]) -> None:
        for item in container.get("outcomes") or []:
            if not isinstance(item, Mapping):
                continue
            oid = str(item.get("outcome_id") or "")
            if oid and oid in seen_outcome_ids:
                continue
            if oid:
                seen_outcome_ids.add(oid)
            collected_outcomes.append((traj_id, item))

    def _emit_trajectory(
        trace: Mapping[str, Any],
        *,
        traj_id: str,
        parent_trajectory_id: str | None = None,
        parent_reason: str | None = None,
        parent_action_id: str | None = None,
        default_agent_name: str = "omnicoreagent",
        default_agent_version: str | None = None,
        default_model_name: str | None = None,
        emit_user_instruction: bool = True,
    ) -> None:
        nonlocal last_step_location, last_trajectory_id

        harness = trace.get("harness") if isinstance(trace.get("harness"), Mapping) else {}
        t_start = _rfc3339(trace.get("started_at"), first_timestamp)
        harness_agent = harness.get("agent")
        harness_agent_dict = harness_agent if isinstance(harness_agent, Mapping) else {}
        harness_agent_str = harness_agent if isinstance(harness_agent, str) else None
        resolved_agent_name = str(
            harness.get("agent_name")
            or harness_agent_dict.get("name")
            or harness_agent_str
            or trace.get("agent_id")
            or default_agent_name
            or "omnicoreagent"
        )
        resolved_agent_version = (
            str(harness["agent_version"])
            if harness.get("agent_version")
            else (
                str(harness_agent_dict["version"])
                if harness_agent_dict.get("version") and not default_agent_version
                else default_agent_version
            )
        )

        agent_meta: dict[str, Any] = {"name": resolved_agent_name}
        if resolved_agent_version:
            agent_meta["version"] = resolved_agent_version
        model_meta = _build_model_metadata(harness, model_name=default_model_name)
        if model_meta:
            agent_meta["model"] = model_meta
        mcp_servers = _build_mcp_servers(harness)
        if mcp_servers:
            agent_meta["mcp_servers"] = mcp_servers
        tool_defs = _extract_tool_definitions(trace)
        if tool_defs:
            agent_meta["tools"] = tool_defs

        # Event-mode trajectory payloads omit start_time/end_time (derived by consolidation from event timestamps).
        traj_payload: dict[str, Any] = {
            "status": _map_status(trace.get("status")),
            "agent": agent_meta,
        }
        if parent_trajectory_id:
            traj_payload["parent_trajectory_id"] = parent_trajectory_id
        if parent_reason:
            traj_payload["parent_reason"] = parent_reason
        if parent_action_id:
            traj_payload["parent_action_id"] = parent_action_id
        environments = _build_environments(harness)
        if environments:
            traj_payload["environments"] = environments
        final_metrics = _build_final_metrics(trace)
        if final_metrics:
            traj_payload["final_metrics"] = final_metrics

        traj_extensions: dict[str, dict[str, Any]] = {}
        if trace.get("evidence_status") or run_id:
            wal_traj_ext: dict[str, Any] = {}
            if run_id:
                wal_traj_ext["run_id"] = run_id
            if trace.get("evidence_status"):
                wal_traj_ext["evidence_status"] = str(trace["evidence_status"])
            if wal_traj_ext:
                traj_extensions[WAL_EXTENSION_NAMESPACE] = wal_traj_ext
        warnings = [
            str(w["code"])
            for w in (harness.get("security_warnings") or [])
            if isinstance(w, Mapping) and w.get("code")
        ]
        gov_traj_ext: dict[str, Any] = {}
        if warnings:
            gov_traj_ext["security_warnings"] = list(dict.fromkeys(warnings))
        raw_status = str(trace.get("status") or "").strip().lower()
        if raw_status in {"awaiting_budget", "awaiting_approval", "suspended"}:
            gov_traj_ext["runtime_status"] = raw_status
        if gov_traj_ext:
            traj_extensions[GOVERNANCE_EXTENSION_NAMESPACE] = gov_traj_ext
        if traj_extensions:
            traj_payload["extensions"] = traj_extensions

        events.append(
            make_atif_event(
                session_id=resolved_session_id,
                trajectory_id=traj_id,
                event_id=next_event_id("traj"),
                timestamp=t_start,
                trajectory=traj_payload,
            )
        )
        last_trajectory_id = traj_id

        # Initial user prompt step (only on the root trajectory / subagent with request).
        instruction = _extract_instruction(trace) if emit_user_instruction else ""
        if instruction:
            events.append(
                make_atif_event(
                    session_id=resolved_session_id,
                    trajectory_id=traj_id,
                    event_id=next_event_id("user"),
                    timestamp=t_start,
                    step={
                        "source": "user",
                        "content": [{"type": "text", "text": instruction}],
                    },
                )
            )

        deferred_subagents: list[tuple[str, Mapping[str, Any]]] = []
        raw_steps = [s for s in (trace.get("steps") or []) if isinstance(s, Mapping)]

        for step_idx, step in enumerate(raw_steps, start=1):
            step_start = _rfc3339(step.get("started_at"), t_start)
            step_end = _rfc3339(step.get("ended_at"), step_start)
            compaction = _build_compaction_info(step)
            agent_calls = [
                c
                for c in (step.get("model_calls") or [])
                if isinstance(c, Mapping) and c.get("purpose", "agent_turn") == "agent_turn"
            ]
            step_tool_calls = [c for c in (step.get("tool_calls") or []) if isinstance(c, Mapping)]

            call_slots: list[Mapping[str, Any] | None] = list(agent_calls) if agent_calls else [None]
            for slot_idx, model_call in enumerate(call_slots):
                is_last_slot = slot_idx == len(call_slots) - 1
                facts = (model_call or {}).get("facts") or {}
                response = (model_call or {}).get("response") or {}
                resp_id = str(
                    facts.get("provider_response_id")
                    or f"{traj_id}_step{step.get('step', step_idx)}_{slot_idx}"
                )

                step_payload: dict[str, Any] = {
                    "source": "agent",
                    "agent_name": resolved_agent_name,
                    "start_time": step_start,
                    "end_time": step_end,
                }
                provider_model = facts.get("provider_model") or facts.get("model")
                call_model_name = (
                    default_model_name
                    or provider_model
                    or (model_meta or {}).get("name")
                )
                if call_model_name:
                    step_model: dict[str, Any] = {"name": str(call_model_name)}
                    if (model_meta or {}).get("provider"):
                        step_model["provider"] = model_meta["provider"]
                    if provider_model and str(provider_model) != str(call_model_name):
                        step_model["version"] = str(provider_model)
                    step_payload["model"] = step_model
                if slot_idx == 0 and compaction:
                    step_payload["compaction"] = compaction

                content_parts: list[dict[str, Any]] = []
                msg = response.get("content")
                if isinstance(msg, str) and msg:
                    content_parts.append({"type": "text", "text": msg})
                elif msg is not None and msg != "":
                    content_parts.append({"type": "text", "text": json.dumps(msg, ensure_ascii=False, default=str)})
                if content_parts:
                    step_payload["content"] = content_parts

                stop_reason = _map_stop_reason(facts.get("finish_reason"))
                if stop_reason:
                    step_payload["stop_reason"] = stop_reason
                metrics = _build_step_metrics(model_call)
                if metrics:
                    step_payload["metrics"] = metrics

                events.append(
                    make_atif_event(
                        session_id=resolved_session_id,
                        trajectory_id=traj_id,
                        event_id=next_event_id("step"),
                        timestamp=step_start,
                        response_id=resp_id,
                        step=step_payload,
                    )
                )
                last_step_location = (traj_id, resp_id, step_end)

                if not is_last_slot:
                    continue

                for call in step_tool_calls:
                    cid = str(call.get("tool_call_id") or next_event_id("call"))
                    action_payload = _build_action_payload(
                        {**call, "tool_call_id": cid},
                        parent_action_id=None,
                        wal_entry=wal_calls_by_id.get(cid),
                        wal_reconciled=False,
                        wal_approvals_by_call=wal_approvals_by_call,
                        wal_approvals_by_id=wal_approvals_by_id,
                        blob_store=blob_store,
                        inline_limit_bytes=inline_limit_bytes,
                        fallback_time=step_end,
                    )
                    events.append(
                        make_atif_event(
                            session_id=resolved_session_id,
                            trajectory_id=traj_id,
                            event_id=next_event_id("action"),
                            timestamp=_rfc3339(call.get("ended_at") or call.get("started_at"), step_end),
                            response_id=resp_id,
                            action=action_payload,
                        )
                    )
                    emitted_action_ids.add(cid)
                    action_location[cid] = (traj_id, resp_id, step_end)

                    # Emit inner code_mode tool calls as child actions linked via parent_action_id.
                    for inner in call.get("code_calls") or []:
                        if not isinstance(inner, Mapping):
                            continue
                        inner_id = str(inner.get("tool_call_id") or next_event_id("codecall"))
                        inner_payload = _build_action_payload(
                            {**inner, "tool_call_id": inner_id},
                            parent_action_id=cid,
                            wal_entry=wal_calls_by_id.get(inner_id),
                            wal_reconciled=False,
                            wal_approvals_by_call=wal_approvals_by_call,
                            wal_approvals_by_id=wal_approvals_by_id,
                            blob_store=blob_store,
                            inline_limit_bytes=inline_limit_bytes,
                            fallback_time=step_end,
                        )
                        events.append(
                            make_atif_event(
                                session_id=resolved_session_id,
                                trajectory_id=traj_id,
                                event_id=next_event_id("action"),
                                timestamp=_rfc3339(inner.get("ended_at") or inner.get("started_at"), step_end),
                                response_id=resp_id,
                                action=inner_payload,
                            )
                        )
                        emitted_action_ids.add(inner_id)
                        action_location[inner_id] = (traj_id, resp_id, step_end)

                    child_traj = call.get("child_trajectory")
                    if isinstance(child_traj, Mapping) and child_traj:
                        deferred_subagents.append((cid, child_traj))

        # If a trajectory had zero steps (e.g., failed before the first model call),
        # emit one minimal step so downstream ATIF consumers always have a valid timeline.
        if not raw_steps and not instruction:
            resp_id = f"{traj_id}_empty"
            events.append(
                make_atif_event(
                    session_id=resolved_session_id,
                    trajectory_id=traj_id,
                    event_id=next_event_id("step"),
                    timestamp=t_start,
                    response_id=resp_id,
                    step={
                        "source": "agent",
                        "agent_name": resolved_agent_name,
                        "content": [{"type": "text", "text": f"Run ended with status={trace.get('status') or 'unknown'}."}],
                    },
                )
            )
            last_step_location = (traj_id, resp_id, t_start)

        _collect_outcomes(traj_id, trace)

        # Emit flattened sibling trajectories for delegated subagents (no nested trees in ATIF v2.0).
        for parent_cid, child_trace in deferred_subagents:
            child_traj_id = str(child_trace.get("trace_id") or f"{traj_id}_sub_{parent_cid}")
            _emit_trajectory(
                child_trace,
                traj_id=child_traj_id,
                parent_trajectory_id=traj_id,
                parent_reason="subagent",
                parent_action_id=parent_cid,
                default_agent_name=str(child_trace.get("agent_id") or "subagent"),
                default_agent_version=resolved_agent_version,
                default_model_name=default_model_name,
                emit_user_instruction=True,
            )

    # 2. Emit every segment in chronological order; segment N>0 continues segment N-1.
    prev_seg_traj_id: str | None = None
    for idx, seg_trace in enumerate(segments):
        seg_traj_id = str(seg_trace.get("trace_id") or f"{run_id or 'traj'}_seg_{idx + 1}")
        _emit_trajectory(
            seg_trace,
            traj_id=seg_traj_id,
            parent_trajectory_id=prev_seg_traj_id,
            parent_reason="continuation" if prev_seg_traj_id else None,
            default_agent_name=agent_name or "omnicoreagent",
            default_agent_version=agent_version,
            default_model_name=model_name,
            emit_user_instruction=(idx == 0),
        )
        prev_seg_traj_id = seg_traj_id

    # 3. WAL reconciliation: any tool call persisted in WAL that telemetry missed (e.g. SIGKILL)
    #    is synthesized onto the matching parent's step (or the last known step) with wal_reconciled=True.
    for wal_call in wal_calls:
        cid = str(wal_call.get("tool_call_id") or "")
        if not cid or cid in emitted_action_ids:
            continue
        parent_cid = str(wal_call.get("parent_tool_call_id") or "") or None
        target = action_location.get(parent_cid) if parent_cid else None
        if target is None:
            target = last_step_location
        if target is None:
            continue
        target_traj_id, target_resp_id, target_ts = target
        reconciled_payload = _build_action_payload(
            {
                "tool_call_id": cid,
                "tool_name": wal_call.get("tool_name") or "unknown_tool",
                "provider": wal_call.get("provider") or "local",
                "server": wal_call.get("server"),
                "outcome": wal_call.get("outcome") or "unknown",
            },
            parent_action_id=parent_cid,
            wal_entry=wal_call,
            wal_reconciled=True,
            wal_approvals_by_call=wal_approvals_by_call,
            wal_approvals_by_id=wal_approvals_by_id,
            blob_store=blob_store,
            inline_limit_bytes=inline_limit_bytes,
            fallback_time=target_ts,
        )
        events.append(
            make_atif_event(
                session_id=resolved_session_id,
                trajectory_id=target_traj_id,
                event_id=next_event_id("wal_action"),
                timestamp=target_ts,
                response_id=target_resp_id,
                action=reconciled_payload,
            )
        )
        emitted_action_ids.add(cid)

    # 4. Collect any run-level or WAL-level outcomes and emit as appendable ATIF v2.0 ExtensionRecords.
    final_traj_id = prev_seg_traj_id or last_trajectory_id
    if final_traj_id:
        _collect_outcomes(final_traj_id, payload)
        if wal_record:
            _collect_outcomes(final_traj_id, wal_record)

    for outcome_traj_id, outcome in collected_outcomes:
        events.append(
            build_outcome_extension_record(
                outcome,
                session_id=resolved_session_id,
                trajectory_id=outcome_traj_id,
                run_id=run_id or None,
                namespace=OUTCOME_EXTENSION_NAMESPACE,
            )
        )

    return events


def consolidate_to_atif_v2(
    records: Sequence[Mapping[str, Any]],
    *,
    normalize: bool = True,
) -> AtifTrajectoriesDocument:
    """Consolidate ATIF v2.0 event/extension records using ``atif.consolidate()`` and normalize actions."""
    parsed = [
        atif.parse_record(json.dumps(dict(rec), separators=(",", ":"), ensure_ascii=False, default=str))
        for rec in records
    ]
    doc = atif.consolidate(parsed)
    if normalize:
        doc = atif.normalize_document_actions(doc, normalizer=build_omnicoreagent_normalizer())
    return doc


def write_atif_v2_bundle(
    source: Mapping[str, Any] | TelemetryTrace,
    *,
    events_path: str | Path | None = None,
    trajectory_path: str | Path | None = None,
    wal_record: Mapping[str, Any] | None = None,
    blob_store: Any | None = None,
    inline_limit_bytes: int = DEFAULT_INLINE_LIMIT_BYTES,
    session_id: str | None = None,
    agent_name: str | None = None,
    agent_version: str | None = None,
    model_name: str | None = None,
    normalize: bool = True,
) -> AtifTrajectoriesDocument:
    """Translate ``source`` + optional WAL record into ``.atif-e.jsonl`` and/or consolidated ``.atif.jsonl``."""
    records = trajectory_to_atif_events(
        source,
        wal_record=wal_record,
        blob_store=blob_store,
        inline_limit_bytes=inline_limit_bytes,
        session_id=session_id,
        agent_name=agent_name,
        agent_version=agent_version,
        model_name=model_name,
    )
    if events_path is not None:
        with AtifEventStreamSink(events_path, mode="w") as sink:
            sink.write_all(records)

    doc = consolidate_to_atif_v2(records, normalize=normalize)

    if trajectory_path is not None:
        dest = Path(trajectory_path)
        dest.parent.mkdir(parents=True, exist_ok=True)
        atif.dump(doc, dest)

    return doc
