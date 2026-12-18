"""Models for OmniCoreAgent's approval-gated offline reflection worker."""

from __future__ import annotations

from dataclasses import asdict, dataclass, field
from typing import Any


@dataclass
class ReflectionConfig:
    """Bounds and policy settings for an offline reflection cycle."""

    index_file: str = "MEMORY.md"
    topics_dir: str = "memory"
    proposals_dir: str = "memory/proposals"
    max_runs_per_cycle: int = 20
    prioritize_negative_outcomes: bool = True
    require_approval: bool = True
    max_cost_usd: float = 0.10
    max_memory_lines: int = 200
    max_memory_bytes: int = 24 * 1024
    allow_policy_proposals: bool = True
    allow_skill_proposals: bool = True
    eval_max_cost_ratio: float | None = None
    watermark_filename: str = "state.json"

    def __post_init__(self) -> None:
        if self.max_runs_per_cycle < 1:
            raise ValueError("max_runs_per_cycle must be positive")
        if self.max_cost_usd <= 0:
            raise ValueError("max_cost_usd must be positive")
        if self.max_memory_lines < 1 or self.max_memory_bytes < 1:
            raise ValueError("memory limits must be positive integers")
        if self.eval_max_cost_ratio is not None and self.eval_max_cost_ratio <= 0:
            raise ValueError("eval_max_cost_ratio must be positive when set")


@dataclass
class ReflectionCandidate:
    """Compact, redacted summary of a finished run surfaced to reflection."""

    run_id: str
    request: str
    status: str
    session_id: str | None = None
    reward: float | None = None
    outcomes: list[dict[str, Any]] = field(default_factory=list)
    tool_sequence: list[str] = field(default_factory=list)
    policy_denials: list[str] = field(default_factory=list)
    tool_errors: list[dict[str, Any]] = field(default_factory=list)
    edited_arguments: list[dict[str, Any]] = field(default_factory=list)
    final_answer: str = ""
    estimated_cost_usd: float | None = None
    ended_at: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass
class MemoryPatchProposal:
    """Validated, guardrail-checked staged diff awaiting human ASK approval."""

    proposal_id: str
    target_path: str
    new_content: str
    rationale: str
    source_run_ids: list[str]
    unified_diff: str
    content_sha256: str
    eval_summary: dict[str, Any] | None = None

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)
