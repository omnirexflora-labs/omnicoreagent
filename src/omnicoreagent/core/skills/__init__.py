"""
Agent Skills Module

Provides support for loading and executing Agent Skills following the
agentskills.io specification.

Skills are reusable capability packages that give agents specialized knowledge
and executable scripts. Each skill lives in a directory with a SKILL.md file.
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from omnicoreagent.core.skills.manager import SkillManager
    from omnicoreagent.core.skills.models import SkillMetadata
    from omnicoreagent.core.skills.tools import build_skill_tools

__all__ = ["SkillMetadata", "SkillManager", "build_skill_tools"]

_WHERE = {"SkillMetadata": "models", "SkillManager": "manager", "build_skill_tools": "tools"}


def __getattr__(name: str) -> Any:
    # Loaded when it is asked for: every agent asks this package what it learned, and
    # one without skills starts without loading them.
    if name not in _WHERE:
        raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
    from importlib import import_module

    return getattr(import_module(f"{__name__}.{_WHERE[name]}"), name)
