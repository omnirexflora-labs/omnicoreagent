"""Offline training and evaluation dataset exporter for OmniCoreAgent traces.

Converts finished runs (from ``agent.training_records(...)`` or directly from a
``TelemetryStore`` without instantiating an LLM) into schema-valid JSONL for:

- ``sft``: OpenAI Fine-Tuning and Hugging Face TRL ``SFTTrainer``
  (``{"messages": [...], "tools": [...]}``).
- ``dpo``: Direct Preference Optimization in either TRL
  (``{"prompt", "chosen", "rejected"}``) or OpenAI preference fine-tuning
  (``{"input": {"messages", "tools"}, "preferred_output", "non_preferred_output"}``).
- ``eval``: Deterministic evaluation cases compatible with Inspect AI
  ``json_dataset`` and OmniCoreAgent's own regression eval gate.
- ``raw``: Lossless ``training_records`` JSONL (including ``token_details`` /
  logprobs for GRPO / rLLM / VeRL trainers).

Every exported record passes through a fail-closed redaction pass so runtime
credentials and inline secrets never land in a training dataset.
"""

from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Any, Sequence

from omnicoreagent.core.credentials import scrub_credentials
from omnicoreagent.core.telemetry.models import TraceFilter
from omnicoreagent.core.telemetry.redaction import (
    TelemetryConfig,
    _redact,
    redact_sensitive_text,
)
from omnicoreagent.core.telemetry.trajectory import build_trajectory

EXPORT_FORMATS = ("sft", "dpo", "eval", "raw")
DPO_SCHEMAS = ("trl", "openai")
PAIR_BY_MODES = ("request", "session", "agent")
REWARD_STRATEGIES = ("latest", "mean", "min", "max")

_FINISHED_RUN_STATUSES = frozenset({"completed", "blocked", "failed", "cancelled"})
_UNFINISHED_TRACE_STATUSES = frozenset({"running", "suspended"})


@dataclass
class ExportFilter:
    """Filter criteria applied before formatting training or eval records."""

    outcome_only: bool = False
    min_reward: float | None = None
    max_reward: float | None = None
    label: str | None = None
    status: str | None = None
    agent: str | None = None
    since: str | None = None
    run_id: str | None = None
    session_id: str | None = None
    limit: int | None = None
    reward_strategy: str = "latest"

    def __post_init__(self) -> None:
        if self.reward_strategy not in REWARD_STRATEGIES:
            raise ValueError(
                f"reward_strategy must be one of {', '.join(REWARD_STRATEGIES)}"
            )


@dataclass
class ExportSummary:
    """Result returned by :func:`export_training_dataset`."""

    format: str
    total_input: int
    exported_count: int
    skipped_count: int
    rows: list[dict[str, Any]] = field(default_factory=list)
    output_path: str | None = None
    manifest_path: str | None = None


def aggregate_reward(
    outcomes: Sequence[dict[str, Any]] | None,
    *,
    strategy: str = "latest",
) -> float | None:
    """Reduce a run's attached outcome rewards to a single scalar."""
    if strategy not in REWARD_STRATEGIES:
        raise ValueError(
            f"reward_strategy must be one of {', '.join(REWARD_STRATEGIES)}"
        )
    rewards = [
        float(o["reward"])
        for o in (outcomes or [])
        if isinstance(o, dict) and o.get("reward") is not None
    ]
    if not rewards:
        return None
    if strategy == "latest":
        return rewards[-1]
    if strategy == "mean":
        return sum(rewards) / len(rewards)
    if strategy == "min":
        return min(rewards)
    return max(rewards)


def _parse_iso(value: str | None) -> datetime | None:
    if not value:
        return None
    try:
        return datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    except ValueError:
        return None


def _extract_agent_name(value: Any) -> str | None:
    """Extract the agent name whether ``record['agent']`` is a dict or a string."""
    if isinstance(value, dict):
        name = value.get("name")
        return str(name) if name is not None else None
    if value is None:
        return None
    return str(value)


def filter_training_records(
    records: Sequence[dict[str, Any]],
    filt: ExportFilter | None = None,
) -> list[dict[str, Any]]:
    """Filter training records by outcomes, reward bounds, labels, and timestamps."""
    if filt is None:
        return list(records)
    since_dt = _parse_iso(filt.since)
    matched: list[dict[str, Any]] = []
    for rec in records:
        if filt.run_id and rec.get("run_id") != filt.run_id:
            continue
        if filt.session_id and rec.get("session_id") != filt.session_id:
            continue
        if filt.agent and _extract_agent_name(rec.get("agent")) != filt.agent:
            continue
        if filt.status and rec.get("status") != filt.status:
            continue
        if since_dt is not None:
            started_dt = _parse_iso(rec.get("started_at"))
            if started_dt is None or started_dt < since_dt:
                continue
        outcomes = rec.get("outcomes") or []
        if filt.outcome_only and not outcomes:
            continue
        if filt.label is not None:
            labels = {o.get("label") for o in outcomes if isinstance(o, dict)}
            if filt.label not in labels:
                continue
        reward = aggregate_reward(outcomes, strategy=filt.reward_strategy)
        if filt.min_reward is not None:
            if reward is None or reward < filt.min_reward:
                continue
        if filt.max_reward is not None:
            if reward is None or reward > filt.max_reward:
                continue
        matched.append(rec)
        if filt.limit is not None and len(matched) >= filt.limit:
            break
    return matched


def redact_for_export(
    value: Any,
    config: TelemetryConfig | None = None,
) -> Any:
    """Fail-closed redaction pass applied to every exported dataset row.

    Scrubs both registered runtime credentials (``scrub_credentials``) and
    key-based or inline ``Bearer`` / ``key=value`` secrets (``redaction.py``)
    while preserving JSON Schema parameter names and model ``token_details``.
    """
    cfg = config or TelemetryConfig()
    scrubbed = scrub_credentials(value)
    key_redacted = _redact(scrubbed, cfg.redact_keys)
    return _redact_free_text_recursive(key_redacted, cfg)


def _redact_free_text_recursive(value: Any, cfg: TelemetryConfig) -> Any:
    if isinstance(value, dict):
        return {
            k: v
            if k == "token_details"
            else _redact_free_text_recursive(v, cfg)
            for k, v in value.items()
        }
    if isinstance(value, list):
        return [_redact_free_text_recursive(item, cfg) for item in value]
    if isinstance(value, tuple):
        return [_redact_free_text_recursive(item, cfg) for item in value]
    if isinstance(value, str):
        return redact_sensitive_text(value, cfg)
    return value


def _stringify_arguments(raw: Any) -> str:
    if raw is None:
        return "{}"
    if isinstance(raw, str):
        return raw
    return json.dumps(raw, ensure_ascii=False)


def _normalize_tool_calls(tool_calls: Any) -> list[dict[str, Any]]:
    normalized: list[dict[str, Any]] = []
    if not isinstance(tool_calls, list):
        return normalized
    for idx, call in enumerate(tool_calls):
        if not isinstance(call, dict):
            continue
        fn = call.get("function") if isinstance(call.get("function"), dict) else {}
        name = fn.get("name") or call.get("name") or ""
        arguments = _stringify_arguments(
            fn.get("arguments") if "arguments" in fn else call.get("arguments")
        )
        call_id = str(call.get("id") or call.get("tool_call_id") or f"call_{idx}")
        normalized.append(
            {
                "id": call_id,
                "type": "function",
                "function": {"name": str(name), "arguments": arguments},
            }
        )
    return normalized


def _normalize_message(msg: dict[str, Any]) -> dict[str, Any] | None:
    role = msg.get("role")
    if not role:
        return None
    role = str(role)
    content = msg.get("content")
    if role == "tool":
        out: dict[str, Any] = {
            "role": "tool",
            "tool_call_id": str(msg.get("tool_call_id") or ""),
            "content": content if isinstance(content, str) else json.dumps(content, ensure_ascii=False),
        }
        if msg.get("name"):
            out["name"] = str(msg["name"])
        return out
    if role == "assistant":
        raw_tc = msg.get("tool_calls") or (msg.get("metadata") or {}).get("tool_calls")
        tc = _normalize_tool_calls(raw_tc)
        out = {"role": "assistant", "content": content if content is not None else (None if tc else "")}
        if tc:
            out["tool_calls"] = tc
        return out
    if content is None:
        content = ""
    elif not isinstance(content, str):
        content = json.dumps(content, ensure_ascii=False)
    return {"role": role, "content": content}


def _extract_linear_messages(record: dict[str, Any]) -> tuple[list[dict[str, Any]], list[dict[str, Any]] | None]:
    """Reconstruct one deduplicated message list and tool schema list for a run."""
    steps = record.get("steps") or []
    model_steps = [s for s in steps if isinstance(s, dict) and s.get("messages")]
    if not model_steps:
        return [], None
    last_step = model_steps[-1]
    messages: list[dict[str, Any]] = []
    for raw_msg in last_step.get("messages") or []:
        if isinstance(raw_msg, dict):
            norm = _normalize_message(raw_msg)
            if norm is not None:
                messages.append(norm)

    # Append the final assistant response from the last model step (or final_answer).
    response = last_step.get("response") or {}
    final_tc = _normalize_tool_calls(response.get("tool_calls"))
    final_content = response.get("content")
    if final_content is None and not final_tc:
        final_content = record.get("final_answer")
    if final_content is not None or final_tc:
        assistant_msg: dict[str, Any] = {
            "role": "assistant",
            "content": final_content if isinstance(final_content, str) else (
                None if final_tc else ("" if final_content is None else json.dumps(final_content, ensure_ascii=False))
            ),
        }
        if final_tc:
            assistant_msg["tool_calls"] = final_tc
        messages.append(assistant_msg)

    tools = last_step.get("tools")
    if not tools:
        for s in model_steps:
            if s.get("tools"):
                tools = s["tools"]
                break
    return messages, (list(tools) if isinstance(tools, list) and tools else None)


def to_sft_record(record: dict[str, Any]) -> dict[str, Any] | None:
    """Convert one training record into OpenAI / TRL SFT JSONL format."""
    messages, tools = _extract_linear_messages(record)
    if not messages or not any(m.get("role") == "assistant" for m in messages):
        return None
    out: dict[str, Any] = {"messages": messages}
    if tools:
        out["tools"] = tools
    return out


def _group_key(record: dict[str, Any], pair_by: str) -> str | None:
    if pair_by == "request":
        req = str(record.get("request") or "").strip()
        if not req:
            return None
        return hashlib.sha256(req.encode("utf-8")).hexdigest()
    if pair_by == "session":
        sid = record.get("session_id")
        return str(sid) if sid else None
    if pair_by == "agent":
        agent = _extract_agent_name(record.get("agent"))
        return agent if agent else None
    raise ValueError(f"pair_by must be one of {', '.join(PAIR_BY_MODES)}")


def _split_prompt_and_completions(
    chosen_msgs: list[dict[str, Any]],
    rejected_msgs: list[dict[str, Any]],
) -> tuple[list[dict[str, Any]], list[dict[str, Any]], list[dict[str, Any]]]:
    """Find the shared prompt prefix ending before the first assistant divergence.

    Both ``chosen`` and ``rejected`` suffixes are guaranteed to start at an
    ``assistant`` turn so TRL ``DPOTrainer`` and OpenAI preference fine-tuning
    receive valid role alternations.
    """
    common = 0
    limit = min(len(chosen_msgs), len(rejected_msgs))
    while common < limit and chosen_msgs[common] == rejected_msgs[common]:
        common += 1
    # Back up to the earliest divergence point where both sides begin with an assistant message.
    split = common
    while split > 0:
        c_ok = split < len(chosen_msgs) and chosen_msgs[split].get("role") == "assistant"
        r_ok = split < len(rejected_msgs) and rejected_msgs[split].get("role") == "assistant"
        if c_ok and r_ok:
            break
        split -= 1
    return chosen_msgs[:split], chosen_msgs[split:], rejected_msgs[split:]


def to_dpo_pairs(
    records: Sequence[dict[str, Any]],
    *,
    schema: str = "trl",
    pair_by: str = "request",
    min_reward_margin: float = 0.1,
    reward_strategy: str = "latest",
) -> list[dict[str, Any]]:
    """Pair higher-reward vs lower-reward runs into TRL or OpenAI DPO records."""
    if schema not in DPO_SCHEMAS:
        raise ValueError(f"dpo schema must be one of {', '.join(DPO_SCHEMAS)}")
    groups: dict[str, list[tuple[float, dict[str, Any]]]] = {}
    for rec in records:
        reward = aggregate_reward(rec.get("outcomes"), strategy=reward_strategy)
        if reward is None:
            continue
        key = _group_key(rec, pair_by)
        if key is None:
            continue
        groups.setdefault(key, []).append((reward, rec))

    pairs: list[dict[str, Any]] = []
    for candidates in groups.values():
        if len(candidates) < 2:
            continue
        candidates.sort(key=lambda item: item[0])
        low_reward, rejected_rec = candidates[0]
        high_reward, chosen_rec = candidates[-1]
        if (high_reward - low_reward) < min_reward_margin:
            continue
        chosen_msgs, chosen_tools = _extract_linear_messages(chosen_rec)
        rejected_msgs, _ = _extract_linear_messages(rejected_rec)
        if not chosen_msgs or not rejected_msgs:
            continue
        prompt, chosen_tail, rejected_tail = _split_prompt_and_completions(
            chosen_msgs, rejected_msgs
        )
        if not prompt or not chosen_tail or not rejected_tail:
            continue
        if schema == "trl":
            pairs.append(
                {
                    "prompt": prompt,
                    "chosen": chosen_tail,
                    "rejected": rejected_tail,
                }
            )
        else:
            input_block: dict[str, Any] = {"messages": prompt}
            if chosen_tools:
                input_block["tools"] = chosen_tools
            pairs.append(
                {
                    "input": input_block,
                    "preferred_output": chosen_tail,
                    "non_preferred_output": rejected_tail,
                }
            )
    return pairs


def to_eval_record(
    record: dict[str, Any],
    *,
    reward_strategy: str = "latest",
) -> dict[str, Any]:
    """Convert one training record into an Inspect AI / OmniCoreAgent eval case."""
    steps = record.get("steps") or []
    tool_sequence: list[str] = []
    policy_denials: list[str] = []
    tool_errors: list[dict[str, Any]] = []
    for step in steps:
        if not isinstance(step, dict):
            continue
        for tc in step.get("tool_calls") or []:
            if not isinstance(tc, dict):
                continue
            name = tc.get("name")
            if name:
                tool_sequence.append(str(name))
            outcome = str(tc.get("outcome") or "")
            if outcome == "denied" and name:
                policy_denials.append(str(name))
            if tc.get("error"):
                tool_errors.append({"tool": name, "error": tc["error"]})

    totals = record.get("totals") or {}
    outcomes = list(record.get("outcomes") or [])
    metadata: dict[str, Any] = {
        "agent": record.get("agent"),
        "session_id": record.get("session_id"),
        "status": record.get("status"),
        "reward": aggregate_reward(outcomes, strategy=reward_strategy),
        "outcomes": outcomes,
        "tool_sequence": tool_sequence,
        "policy_denials": policy_denials,
        "tool_errors": tool_errors,
        "edited_arguments": list(record.get("edited_arguments") or []),
        "steps_count": len(steps),
        "estimated_cost_usd": totals.get("estimated_cost_usd"),
        "tokens": totals.get("tokens"),
        "policy_version": record.get("policy_version") or {},
        "started_at": record.get("started_at"),
        "ended_at": record.get("ended_at"),
    }
    return {
        "id": str(record.get("run_id") or record.get("trace_id") or ""),
        "input": str(record.get("request") or ""),
        "target": record.get("final_answer"),
        "metadata": metadata,
    }


def export_training_dataset(
    records: Sequence[dict[str, Any]],
    *,
    fmt: str = "sft",
    dpo_schema: str = "trl",
    pair_by: str = "request",
    min_reward_margin: float = 0.1,
    filt: ExportFilter | None = None,
    output_path: str | Path | None = None,
    manifest_path: str | Path | None = None,
    redaction_config: TelemetryConfig | None = None,
) -> ExportSummary:
    """Filter, format, redact, and optionally write a training/eval JSONL dataset."""
    if fmt not in EXPORT_FORMATS:
        raise ValueError(f"format must be one of {', '.join(EXPORT_FORMATS)}")
    reward_strategy = filt.reward_strategy if filt is not None else "latest"
    filtered = filter_training_records(records, filt)
    manifest_entries: list[dict[str, Any]] = []
    raw_rows: list[dict[str, Any]] = []

    if fmt == "dpo":
        raw_rows = to_dpo_pairs(
            filtered,
            schema=dpo_schema,
            pair_by=pair_by,
            min_reward_margin=min_reward_margin,
            reward_strategy=reward_strategy,
        )
        for rec in filtered:
            manifest_entries.append(_manifest_entry(rec, reward_strategy))
    else:
        for rec in filtered:
            if fmt == "sft":
                row = to_sft_record(rec)
            elif fmt == "eval":
                row = to_eval_record(rec, reward_strategy=reward_strategy)
            else:
                row = dict(rec)
            if row is None:
                continue
            raw_rows.append(row)
            manifest_entries.append(_manifest_entry(rec, reward_strategy))

    redacted_rows = [redact_for_export(row, redaction_config) for row in raw_rows]
    redacted_manifest = redact_for_export(
        {
            "format": fmt,
            "total_input": len(records),
            "exported_count": len(redacted_rows),
            "records": manifest_entries,
        },
        redaction_config,
    )

    out_str: str | None = None
    if output_path is not None:
        out_p = Path(output_path)
        out_p.parent.mkdir(parents=True, exist_ok=True)
        payload = "\n".join(json.dumps(r, ensure_ascii=False, default=str) for r in redacted_rows)
        if payload:
            payload += "\n"
        out_p.write_text(payload, encoding="utf-8")
        out_str = str(out_p)

    man_str: str | None = None
    if manifest_path is not None:
        man_p = Path(manifest_path)
        man_p.parent.mkdir(parents=True, exist_ok=True)
        man_p.write_text(
            json.dumps(redacted_manifest, indent=2, ensure_ascii=False, default=str) + "\n",
            encoding="utf-8",
        )
        man_str = str(man_p)

    return ExportSummary(
        format=fmt,
        total_input=len(records),
        exported_count=len(redacted_rows),
        skipped_count=max(0, len(records) - len(redacted_rows)),
        rows=redacted_rows,
        output_path=out_str,
        manifest_path=man_str,
    )


def _manifest_entry(record: dict[str, Any], reward_strategy: str) -> dict[str, Any]:
    totals = record.get("totals") or {}
    return {
        "run_id": record.get("run_id"),
        "trace_ids": list(record.get("trace_ids") or []),
        "session_id": record.get("session_id"),
        "agent": record.get("agent"),
        "status": record.get("status"),
        "reward": aggregate_reward(record.get("outcomes"), strategy=reward_strategy),
        "outcomes": list(record.get("outcomes") or []),
        "estimated_cost_usd": totals.get("estimated_cost_usd"),
        "policy_version": record.get("policy_version") or {},
    }


def _extract_edited_arguments(run: dict[str, Any] | None) -> list[dict[str, Any]]:
    if not isinstance(run, dict):
        return []
    edits: list[dict[str, Any]] = []
    for approval in run.get("approvals") or []:
        if not isinstance(approval, dict):
            continue
        if approval.get("edited_arguments") is not None:
            edits.append(
                {
                    "approval_id": approval.get("approval_id"),
                    "tool_call_id": approval.get("tool_call_id"),
                    "capability": approval.get("capability"),
                    "decided_by": approval.get("decided_by"),
                    "note": approval.get("note"),
                    "edited_arguments": dict(approval["edited_arguments"]),
                }
            )
    return edits


async def load_training_records_from_store(
    telemetry_store: Any,
    *,
    memory_router: Any = None,
    filt: ExportFilter | None = None,
) -> list[dict[str, Any]]:
    """Read finished runs directly from a ``TelemetryStore`` with zero LLM setup.

    Mirrors ``OmniCoreAgent.training_records`` so CLI export and offline
    reflection can operate purely on persisted telemetry archives (and enrich
    with ``edited_arguments`` approval overrides whenever ``memory_router`` is
    also provided).
    """
    from omnicoreagent.core.runtime.omnicore_agent import _training_record

    trace_filter = TraceFilter(
        run_id=filt.run_id if filt else None,
        session_id=filt.session_id if filt else None,
    )
    candidates = await telemetry_store.list_traces(trace_filter)
    records: list[dict[str, Any]] = []
    seen: set[str] = set()

    for trace in candidates:
        if not any(span.kind == "agent.run" for span in trace.spans):
            continue
        key = trace.run_id or trace.trace_id
        if key in seen:
            continue
        seen.add(key)

        run: dict[str, Any] | None = None
        if memory_router is not None and trace.run_id:
            try:
                run = await memory_router.get_run_state(trace.run_id)
            except Exception:
                run = None

        if run is not None:
            if run.get("status") not in _FINISHED_RUN_STATUSES:
                continue
            segment_ids = list(run.get("trace_ids") or [trace.trace_id])
        else:
            related = [trace]
            if trace.run_id:
                related = [
                    t
                    for t in await telemetry_store.list_traces(
                        TraceFilter(run_id=trace.run_id)
                    )
                    if any(span.kind == "agent.run" for span in t.spans)
                ] or [trace]
            related.sort(key=lambda t: t.started_at)
            last = related[-1]
            if str(getattr(last.status, "value", last.status)) in _UNFINISHED_TRACE_STATUSES:
                continue
            segment_ids = [t.trace_id for t in related]

        segments: list[dict[str, Any]] = []
        for tid in segment_ids:
            seg_trace = await telemetry_store.get_trace(tid)
            if seg_trace is not None:
                segments.append(build_trajectory(seg_trace))
        if not segments:
            continue

        record = _training_record(segments, run)
        if record is None:
            continue
        edits = _extract_edited_arguments(run)
        if edits:
            record["edited_arguments"] = edits
        records.append(record)

    return filter_training_records(records, filt)
