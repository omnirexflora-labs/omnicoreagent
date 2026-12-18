"""Pre-approval validation, diffing, staging, and atomic commit for memory patches."""

from __future__ import annotations

import difflib
import hashlib
import json
import re
import uuid
from pathlib import Path
from typing import Any

from omnicoreagent.core.credentials import scrub_credentials
from omnicoreagent.core.telemetry.redaction import TelemetryConfig, redact_sensitive_text
from omnicoreagent.core.workspace.memory import _has_symlink_component
from omnicoreagent.reflection.models import MemoryPatchProposal, ReflectionConfig

_SAFE_SLUG_MD = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,63}\.md$")


def validate_target_path(target_path: str, config: ReflectionConfig) -> str:
    """Allow writes strictly to MEMORY.md, memory/<slug>.md, memory/users/<uid>.md,
    or memory/proposals/<slug>.md — never active policy.json or live code."""
    cleaned = str(target_path or "").strip().lstrip("/")
    if not cleaned or ".." in cleaned or "\\" in cleaned:
        raise ValueError(f"target_path '{target_path}' is not allowed")

    if cleaned == config.index_file:
        return cleaned

    topics = config.topics_dir.strip("/")
    proposals = config.proposals_dir.strip("/")
    parts = cleaned.split("/")

    if len(parts) == 2 and parts[0] == topics and _SAFE_SLUG_MD.match(parts[1]):
        return cleaned
    if (
        len(parts) == 3
        and parts[0] == topics
        and parts[1] == "users"
        and _SAFE_SLUG_MD.match(parts[2])
    ):
        return cleaned
    if (
        (config.allow_policy_proposals or config.allow_skill_proposals)
        and cleaned.startswith(proposals + "/")
        and len(parts) == len(proposals.split("/")) + 1
        and _SAFE_SLUG_MD.match(parts[-1])
    ):
        return cleaned

    raise ValueError(
        f"target_path '{target_path}' is not allowed; reflection may only target "
        f"{config.index_file}, {topics}/<name>.md, {topics}/users/<user>.md, "
        f"or {proposals}/<name>.md"
    )


def validate_patch_draft(
    *,
    files_dir: Path,
    target_path: str,
    new_content: str,
    rationale: str,
    source_run_ids: list[str],
    valid_run_ids: set[str],
    config: ReflectionConfig,
    guardrail: Any = None,
) -> tuple[str, list[str], str]:
    """Validate target path, citations, size caps, guardrail, and redact secrets.

    Returns ``(safe_rel, cited_run_ids, sanitized_content)``. Called before any
    optional shadow eval so invalid or prompt-injected drafts fail fast without
    spending eval compute.
    """
    safe_rel = validate_target_path(target_path, config)

    if not source_run_ids or not isinstance(source_run_ids, list):
        raise ValueError("source_run_ids must cite at least one inspected run_id")
    cited = [str(r).strip() for r in source_run_ids if str(r).strip()]
    unknown = [r for r in cited if valid_run_ids and r not in valid_run_ids]
    if unknown:
        raise ValueError(f"source_run_ids not in collected batch: {', '.join(unknown)}")

    if not str(rationale or "").strip():
        raise ValueError("rationale must explain why this update is needed")

    dest = files_dir / safe_rel
    if _has_symlink_component(files_dir, dest):
        raise ValueError(f"Refused: target_path '{safe_rel}' traverses a symlink")

    # Enforce hard line/byte caps on MEMORY.md before staging.
    raw_text = str(new_content or "")
    lines = raw_text.splitlines()
    raw_bytes = raw_text.encode("utf-8")
    if safe_rel == config.index_file:
        if len(lines) > config.max_memory_lines:
            raise ValueError(
                f"{config.index_file} exceeds max_memory_lines "
                f"({len(lines)} > {config.max_memory_lines})"
            )
        if len(raw_bytes) > config.max_memory_bytes:
            raise ValueError(
                f"{config.index_file} exceeds max_memory_bytes "
                f"({len(raw_bytes)} > {config.max_memory_bytes})"
            )

    # OWASP ASI06 defense: run prompt-injection guardrail BEFORE ever creating an approval!
    if guardrail is not None and raw_text.strip():
        check = guardrail.check(raw_text)
        if not getattr(check, "is_safe", True):
            raise ValueError(
                f"Draft refused by injection guardrail before approval: {check.message}"
            )

    # Scrub any accidentally echoed secrets/credentials.
    sanitized = redact_sensitive_text(scrub_credentials(raw_text), TelemetryConfig())
    if not sanitized.endswith("\n"):
        sanitized += "\n"
    return safe_rel, cited, sanitized


def validate_and_stage_patch(
    *,
    workspace_dir: Path,
    files_dir: Path,
    target_path: str,
    new_content: str,
    rationale: str,
    source_run_ids: list[str],
    valid_run_ids: set[str],
    config: ReflectionConfig,
    guardrail: Any = None,
    eval_summary: dict[str, Any] | None = None,
) -> MemoryPatchProposal:
    """Validate, guardrail-scan, scrub, diff, and stage a candidate memory patch."""
    safe_rel, cited, sanitized = validate_patch_draft(
        files_dir=files_dir,
        target_path=target_path,
        new_content=new_content,
        rationale=rationale,
        source_run_ids=source_run_ids,
        valid_run_ids=valid_run_ids,
        config=config,
        guardrail=guardrail,
    )
    dest = files_dir / safe_rel

    old_text = dest.read_text(encoding="utf-8", errors="replace") if dest.exists() else ""
    diff_lines = list(
        difflib.unified_diff(
            old_text.splitlines(keepends=True),
            sanitized.splitlines(keepends=True),
            fromfile=f"a/{safe_rel}",
            tofile=f"b/{safe_rel}",
        )
    )
    unified_diff = "".join(diff_lines) or "(no changes)"
    digest = hashlib.sha256(sanitized.encode("utf-8")).hexdigest()
    proposal_id = f"prop_{uuid.uuid4().hex[:12]}"

    proposal = MemoryPatchProposal(
        proposal_id=proposal_id,
        target_path=safe_rel,
        new_content=sanitized,
        rationale=str(rationale).strip(),
        source_run_ids=cited,
        unified_diff=unified_diff,
        content_sha256=digest,
        eval_summary=eval_summary,
    )

    pending_dir = workspace_dir / "reflection" / "pending"
    pending_dir.mkdir(parents=True, exist_ok=True)
    staged_file = pending_dir / f"{proposal_id}.json"
    staged_file.write_text(
        json.dumps(proposal.to_dict(), indent=2, ensure_ascii=False) + "\n",
        encoding="utf-8",
    )
    return proposal


def load_staged_proposal(workspace_dir: Path, proposal_id: str) -> MemoryPatchProposal:
    """Load a staged proposal from ``<workspace_dir>/reflection/pending``."""
    safe_id = str(proposal_id or "").strip()
    if not re.match(r"^prop_[a-f0-9]{12}$", safe_id):
        raise ValueError(f"Invalid proposal_id: {proposal_id!r}")
    staged_file = workspace_dir / "reflection" / "pending" / f"{safe_id}.json"
    if not staged_file.exists():
        raise FileNotFoundError(f"No staged proposal found for {safe_id}")
    data = json.loads(staged_file.read_text(encoding="utf-8"))
    return MemoryPatchProposal(**data)


def commit_staged_proposal(
    *,
    workspace_dir: Path,
    files_dir: Path,
    proposal_id: str,
    config: ReflectionConfig,
    guardrail: Any = None,
) -> Path:
    """Re-verify and atomically commit an approved staged proposal to workspace memory."""
    proposal = load_staged_proposal(workspace_dir, proposal_id)
    safe_rel = validate_target_path(proposal.target_path, config)
    actual_sha = hashlib.sha256(proposal.new_content.encode("utf-8")).hexdigest()
    if actual_sha != proposal.content_sha256:
        raise ValueError("Staged proposal digest mismatch; refusing to commit")

    # Defense in depth: re-run guardrail before writing to disk.
    if guardrail is not None and proposal.new_content.strip():
        check = guardrail.check(proposal.new_content)
        if not getattr(check, "is_safe", True):
            raise ValueError(f"Refused by injection guardrail on commit: {check.message}")

    dest = files_dir / safe_rel
    if _has_symlink_component(files_dir, dest):
        raise ValueError(f"Refused: target_path '{safe_rel}' traverses a symlink")

    dest.parent.mkdir(parents=True, exist_ok=True)
    provenance = (
        f"<!-- reflection: proposal_id={proposal.proposal_id} "
        f"sources={','.join(proposal.source_run_ids)} -->\n"
    )
    body = proposal.new_content
    if f"proposal_id={proposal.proposal_id}" not in body:
        body = body.rstrip("\n") + "\n\n" + provenance

    tmp = dest.with_suffix(dest.suffix + ".tmp")
    tmp.write_text(body, encoding="utf-8")
    tmp.replace(dest)

    staged_file = workspace_dir / "reflection" / "pending" / f"{proposal.proposal_id}.json"
    if staged_file.exists():
        staged_file.unlink()
    return dest
