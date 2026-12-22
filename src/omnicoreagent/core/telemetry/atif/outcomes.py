"""Delayed ``record_outcome`` support via append-only ATIF v2.0 ``ExtensionRecord`` rows.

In production and RL pipelines, ground-truth outcomes (CI checks, merged PRs,
human reviews) arrive minutes or hours after a trajectory finishes. ATIF v2.0
explicitly supports appending top-level ``type="extension"`` NDJSON lines
keyed by ``session_id`` and ``trajectory_id`` without mutating the original
immutable trajectory bytes.
"""

from __future__ import annotations

import json
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Mapping

from atif.v2.records import ExtensionRecord

from omnicoreagent.core.telemetry.atif.normalizer import OUTCOME_EXTENSION_NAMESPACE


def _rfc3339_now() -> str:
    return datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")


def _normalize_timestamp(value: Any) -> str:
    if isinstance(value, datetime):
        return value.astimezone(timezone.utc).isoformat().replace("+00:00", "Z")
    if isinstance(value, str) and value.strip():
        text = value.strip()
        if text.endswith("+00:00"):
            return text[:-6] + "Z"
        return text
    return _rfc3339_now()


def build_outcome_extension_record(
    outcome: Mapping[str, Any],
    *,
    session_id: str | None = None,
    trajectory_id: str | None = None,
    run_id: str | None = None,
    namespace: str = OUTCOME_EXTENSION_NAMESPACE,
) -> dict[str, Any]:
    """Build and validate an ATIF v2.0 ``ExtensionRecord`` dictionary for an OmniCoreAgent outcome."""
    data: dict[str, Any] = {
        "schema_version": "1.0",
        "recorded_at": _normalize_timestamp(outcome.get("recorded_at")),
    }
    if outcome.get("outcome_id") is not None:
        data["outcome_id"] = str(outcome["outcome_id"])
    if outcome.get("source") is not None:
        data["source"] = str(outcome["source"])
    if outcome.get("reward") is not None:
        data["reward"] = float(outcome["reward"])
    if outcome.get("label") is not None:
        data["label"] = str(outcome["label"])
    if outcome.get("detail") is not None:
        data["detail"] = dict(outcome["detail"]) if isinstance(outcome["detail"], Mapping) else outcome["detail"]
    if run_id:
        data["run_id"] = str(run_id)

    record: dict[str, Any] = {
        "type": "extension",
        "extension": {
            "namespace": namespace,
            "data": data,
        },
    }
    if session_id:
        record["session_id"] = str(session_id)
    if trajectory_id:
        record["trajectory_id"] = str(trajectory_id)

    # Validate eagerly against the official ATIF v2.0 Pydantic model so invalid
    # extension records can never corrupt an existing ATIF file.
    ExtensionRecord.model_validate(record)
    return record


def append_outcome_extension(
    path: str | Path,
    record: Mapping[str, Any] | ExtensionRecord,
) -> None:
    """Append an ATIF v2.0 ``ExtensionRecord`` line to ``path`` without rewriting existing bytes."""
    validated = (
        record
        if isinstance(record, ExtensionRecord)
        else ExtensionRecord.model_validate(dict(record))
    )
    payload = validated.model_dump(mode="json", exclude_none=True)
    line = json.dumps(payload, separators=(",", ":"), ensure_ascii=False) + "\n"
    target = Path(path)
    target.parent.mkdir(parents=True, exist_ok=True)
    with target.open("a", encoding="utf-8") as handle:
        handle.write(line)
        handle.flush()
