"""Collects redacted, prioritized run candidates for offline reflection."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

from omnicoreagent.core.telemetry.training_export import (
    _extract_agent_name,
    aggregate_reward,
    load_training_records_from_store,
    redact_for_export,
    to_eval_record,
)
from omnicoreagent.reflection.models import ReflectionCandidate, ReflectionConfig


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
    merged_ids = list(dict.fromkeys([*existing["processed_run_ids"], *processed_run_ids]))
    payload = {"processed_run_ids": merged_ids[-5000:], "updated_at": updated_at}
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(payload, indent=2) + "\n", encoding="utf-8")
    tmp.replace(path)


def _priority_key(candidate: ReflectionCandidate, prioritize_negative: bool) -> tuple[int, float, str]:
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

    records = await load_training_records_from_store(
        telemetry_store, memory_router=memory_router
    )
    candidates: list[ReflectionCandidate] = []
    for raw_rec in records:
        rid = str(raw_rec.get("run_id") or "")
        if not rid or rid in seen_ids:
            continue
        agent_name = _extract_agent_name(raw_rec.get("agent"))
        if included and agent_name not in included:
            continue
        if excluded and agent_name in excluded:
            continue
        rec = redact_for_export(raw_rec)
        ev = to_eval_record(rec)
        meta = ev["metadata"]
        ans = rec.get("final_answer")
        ans_str = ans if isinstance(ans, str) else json.dumps(ans, default=str) if ans is not None else ""
        candidates.append(
            ReflectionCandidate(
                run_id=rid,
                session_id=rec.get("session_id"),
                request=str(rec.get("request") or "")[:600],
                status=str(rec.get("status") or ""),
                reward=aggregate_reward(rec.get("outcomes")),
                outcomes=list(rec.get("outcomes") or []),
                tool_sequence=list(meta.get("tool_sequence") or []),
                policy_denials=list(meta.get("policy_denials") or []),
                tool_errors=list(meta.get("tool_errors") or []),
                edited_arguments=list(meta.get("edited_arguments") or []),
                final_answer=ans_str[:600],
                estimated_cost_usd=meta.get("estimated_cost_usd"),
                ended_at=rec.get("ended_at"),
            )
        )

    candidates.sort(key=lambda c: _priority_key(c, cfg.prioritize_negative_outcomes))
    return candidates[: cfg.max_runs_per_cycle]
