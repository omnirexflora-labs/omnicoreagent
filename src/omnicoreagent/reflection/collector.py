"""Collects redacted, prioritized run candidates for offline reflection.

Reads directly from ``TelemetryStore`` (and optionally ``MemoryRouter`` for
human approval argument overrides and run-record outcomes) via OmniCoreAgent's
native trajectory builder — zero dependency on external exporters.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

from omnicoreagent.core.credentials import scrub_credentials
from omnicoreagent.core.telemetry.models import TraceFilter
from omnicoreagent.core.telemetry.redaction import (
    TelemetryConfig,
    _redact,
    redact_sensitive_text,
)
from omnicoreagent.core.telemetry.trajectory import build_trajectory
from omnicoreagent.reflection.models import ReflectionCandidate, ReflectionConfig

_FINISHED_RUN_STATUSES = frozenset({"completed", "blocked", "failed", "cancelled"})
_UNFINISHED_TRACE_STATUSES = frozenset({"running", "suspended"})


def _watermark_path(workspace_dir: str | Path, config: ReflectionConfig) -> Path:
    # Stored outside writable <workspace_dir>/files so the model cannot tamper with it.
    return Path(workspace_dir) / "reflection" / config.watermark_filename


def load_watermark(
    workspace_dir: str | Path | None,
    config: ReflectionConfig | None = None,
) -> dict[str, Any]:
    """Read the last reflection watermark (processed run_ids & timestamp)."""
    if not workspace_dir:
        return {"processed_run_ids": [], "updated_at": None}
    cfg = config or ReflectionConfig()
    path = _watermark_path(workspace_dir, cfg)
    if not path.exists():
        return {"processed_run_ids": [], "updated_at": None}
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        if isinstance(data, dict):
            return {
                "processed_run_ids": list(data.get("processed_run_ids") or []),
                "updated_at": data.get("updated_at"),
            }
    except (OSError, json.JSONDecodeError):
        pass
    return {"processed_run_ids": [], "updated_at": None}


def save_watermark(
    workspace_dir: str | Path | None,
    *,
    processed_run_ids: list[str],
    updated_at: str | None = None,
    config: ReflectionConfig | None = None,
) -> None:
    """Persist processed run_ids outside writable workspace files."""
    if not workspace_dir:
        return
    cfg = config or ReflectionConfig()
    path = _watermark_path(workspace_dir, cfg)
    path.parent.mkdir(parents=True, exist_ok=True)
    existing = load_watermark(workspace_dir, cfg)
    merged_ids = list(
        dict.fromkeys([*existing["processed_run_ids"], *processed_run_ids])
    )
    payload = {"processed_run_ids": merged_ids[-5000:], "updated_at": updated_at}
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(payload, indent=2) + "\n", encoding="utf-8")
    tmp.replace(path)


def _extract_agent_name(value: Any) -> str | None:
    """Extract the agent name whether ``agent`` metadata is a dict or a string."""
    if isinstance(value, dict):
        name = value.get("name")
        return str(name) if name is not None else None
    if value is None:
        return None
    return str(value)


def _latest_reward(outcomes: list[dict[str, Any]] | None) -> float | None:
    rewards = [
        float(o["reward"])
        for o in (outcomes or [])
        if isinstance(o, dict) and o.get("reward") is not None
    ]
    return rewards[-1] if rewards else None


def _scrub_deep(value: Any, redaction_cfg: TelemetryConfig) -> Any:
    """Recursively scrub runtime credentials and sensitive patterns."""
    if isinstance(value, str):
        return redact_sensitive_text(scrub_credentials(value), redaction_cfg)
    if isinstance(value, list):
        return [_scrub_deep(item, redaction_cfg) for item in value]
    if isinstance(value, dict):
        return {k: _scrub_deep(v, redaction_cfg) for k, v in value.items()}
    return value


def _redact_obj(value: Any, redaction_cfg: TelemetryConfig) -> Any:
    return _scrub_deep(_redact(value, redaction_cfg.redact_keys), redaction_cfg)


def _extract_edited_arguments(run_record: dict[str, Any] | None) -> list[dict[str, Any]]:
    """Return human approval argument overrides from a durable run record."""
    if not isinstance(run_record, dict):
        return []
    edited: list[dict[str, Any]] = []
    for appr in run_record.get("approvals") or []:
        if not isinstance(appr, dict):
            continue
        if appr.get("decision") == "approve" and appr.get("edited_arguments") is not None:
            edited.append(
                {
                    "approval_id": appr.get("approval_id"),
                    "tool_name": appr.get("tool_name"),
                    "original_arguments": appr.get("arguments"),
                    "edited_arguments": appr.get("edited_arguments"),
                    "approver": appr.get("approver"),
                }
            )
    return edited


def _priority_key(
    candidate: ReflectionCandidate, prioritize_negative: bool
) -> tuple[int, float, str]:
    if not prioritize_negative:
        return (0, 0.0, candidate.ended_at or "")
    has_edits = bool(candidate.edited_arguments)
    has_denials_or_errors = bool(candidate.policy_denials or candidate.tool_errors)
    low_reward = candidate.reward is not None and candidate.reward < 0.5
    if low_reward or has_edits or has_denials_or_errors:
        tier = 0
    elif candidate.reward is not None and candidate.reward >= 0.8:
        tier = 1
    else:
        tier = 2
    reward_sort = candidate.reward if candidate.reward is not None else 0.5
    return (tier, reward_sort, candidate.ended_at or "")


async def collect_reflection_candidates(
    telemetry_store: Any,
    *,
    memory_router: Any = None,
    workspace_dir: str | Path | None = None,
    config: ReflectionConfig | None = None,
    include_agents: set[str] | None = None,
    exclude_agents: set[str] | None = None,
) -> list[ReflectionCandidate]:
    """Load redacted, watermark-filtered run candidates prioritized for reflection."""
    cfg = config or ReflectionConfig()
    watermark = load_watermark(workspace_dir, cfg)
    seen_ids = set(watermark.get("processed_run_ids") or [])
    included = set(include_agents or set())
    excluded = set(exclude_agents or set())
    redaction_cfg = TelemetryConfig()

    traces = await telemetry_store.list_traces(TraceFilter())
    by_run: dict[str, list[Any]] = {}
    for trace in traces:
        rid = getattr(trace, "run_id", None) or (
            trace.get("run_id") if isinstance(trace, dict) else None
        )
        if not rid or rid in seen_ids:
            continue
        by_run.setdefault(str(rid), []).append(trace)

    candidates: list[ReflectionCandidate] = []
    for rid, seg_traces in by_run.items():
        seg_traces.sort(
            key=lambda t: str(
                getattr(t, "started_at", "")
                or (t.get("started_at", "") if isinstance(t, dict) else "")
            )
        )
        trajs = [build_trajectory(t) for t in seg_traces]
        last = trajs[-1]
        status = str(last.get("status") or "")
        if status in _UNFINISHED_TRACE_STATUSES or (
            status and status not in _FINISHED_RUN_STATUSES
        ):
            continue

        agent_meta = (last.get("harness") or {}).get("agent")
        agent_name = _extract_agent_name(agent_meta)
        if included and agent_name not in included:
            continue
        if excluded and agent_name in excluded:
            continue

        # Enrich with durable run-record outcomes & human approval argument overrides.
        run_rec: dict[str, Any] | None = None
        edited_args: list[dict[str, Any]] = []
        if memory_router is not None:
            try:
                get_rs = getattr(memory_router, "get_run_state", None)
                if callable(get_rs):
                    loaded_rec = await get_rs(rid)
                    if isinstance(loaded_rec, dict):
                        run_rec = loaded_rec
                        edited_args = _extract_edited_arguments(run_rec)
            except Exception:
                pass

        from omnicoreagent.core.runtime.omnicore_agent import _training_record

        rec = _training_record(trajs, run=run_rec)
        if rec is None:
            continue

        tool_sequence: list[str] = []
        policy_denials: list[str] = []
        tool_errors: list[dict[str, Any]] = []
        for step in rec.get("steps") or []:
            if not isinstance(step, dict):
                continue
            for tc in step.get("tool_calls") or []:
                if not isinstance(tc, dict):
                    continue
                tname = tc.get("name") or tc.get("tool_name")
                if tname:
                    tool_sequence.append(str(tname))
                outcome_str = str(tc.get("outcome") or tc.get("status") or "")
                if outcome_str == "denied":
                    policy_denials.append(str(tname or "unknown"))
                elif outcome_str in {"error", "failed"}:
                    tool_errors.append(
                        {
                            "tool": str(tname or "unknown"),
                            "error": str(tc.get("error") or tc.get("message") or "")[
                                :240
                            ],
                        }
                    )

        outcomes = list(rec.get("outcomes") or [])
        totals = rec.get("totals") or {}
        raw_req = rec.get("request") or ""
        raw_ans = rec.get("final_answer") or ""
        if not isinstance(raw_ans, str):
            raw_ans = json.dumps(raw_ans, default=str)

        candidates.append(
            ReflectionCandidate(
                run_id=rid,
                session_id=rec.get("session_id"),
                request=str(_redact_obj(raw_req, redaction_cfg))[:600],
                status=status,
                reward=_latest_reward(outcomes),
                outcomes=_redact_obj(outcomes, redaction_cfg),
                tool_sequence=tool_sequence,
                policy_denials=policy_denials,
                tool_errors=_redact_obj(tool_errors, redaction_cfg),
                edited_arguments=_redact_obj(edited_args, redaction_cfg),
                final_answer=str(_redact_obj(raw_ans, redaction_cfg))[:600],
                estimated_cost_usd=totals.get("estimated_cost_usd"),
                ended_at=rec.get("ended_at"),
            )
        )

    candidates.sort(key=lambda c: _priority_key(c, cfg.prioritize_negative_outcomes))
    return candidates[: cfg.max_runs_per_cycle]
