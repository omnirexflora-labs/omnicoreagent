"""Approval-gated offline reflection (governed memory consolidation) for OmniCoreAgent."""

from omnicoreagent.reflection.collector import (
    collect_reflection_candidates,
    load_watermark,
    save_watermark,
)
from omnicoreagent.reflection.models import (
    MemoryPatchProposal,
    ReflectionCandidate,
    ReflectionConfig,
)
from omnicoreagent.reflection.proposals import (
    commit_staged_proposal,
    load_staged_proposal,
    validate_and_stage_patch,
    validate_target_path,
)
from omnicoreagent.reflection.worker import (
    DEFAULT_REFLECTION_QUERY,
    REFLECTION_SYSTEM_INSTRUCTION,
    build_reflection_agent,
)

__all__ = [
    "DEFAULT_REFLECTION_QUERY",
    "MemoryPatchProposal",
    "REFLECTION_SYSTEM_INSTRUCTION",
    "ReflectionCandidate",
    "ReflectionConfig",
    "build_reflection_agent",
    "collect_reflection_candidates",
    "commit_staged_proposal",
    "load_staged_proposal",
    "load_watermark",
    "save_watermark",
    "validate_and_stage_patch",
    "validate_target_path",
]
