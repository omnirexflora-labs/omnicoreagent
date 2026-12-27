from __future__ import annotations

from collections import defaultdict
from dataclasses import fields, replace
import logging
from typing import Any

from omnicoreagent.core.guardrails.engine import DetectionEngine
from omnicoreagent.core.guardrails.models import DetectionConfig, DetectionResult


class PromptInjectionGuard:
    """
    Production-ready prompt injection guardrail.

    Features:
    - Multi-stage detection pipeline
    - Advanced normalization and obfuscation detection
    - Context-aware pattern matching
    - Heuristic and entropy analysis
    - Sequential pattern detection
    - Comprehensive logging and monitoring
    - Extensible pattern management
    - Structured results with recommendations
    """

    def __init__(self, config: DetectionConfig | None = None):
        self.config = config or DetectionConfig()
        self.detection_engine = DetectionEngine(self.config)
        self.detection_stats = defaultdict(int)

    def check(self, user_input: str, *, max_length: int | None = None) -> DetectionResult:
        """
        Analyze input for prompt injection attempts.

        Args:
            user_input: The text to analyze
            max_length: Used in place of ``max_input_length`` for a text whose
                size is already bounded elsewhere, such as an instructions file

        Returns:
            DetectionResult: Structured analysis result
        """
        result = self.detection_engine.analyze(user_input, max_length=max_length)

        self.detection_stats[result.threat_level.value] += 1
        self.detection_stats["total_checks"] += 1

        return result

    def check_batch(self, inputs: list[str]) -> list[DetectionResult]:
        """Analyze multiple inputs"""
        return [self.check(input_text) for input_text in inputs]

    def get_stats(self) -> dict[str, Any]:
        """Get detection statistics"""
        return {
            "total_checks": self.detection_stats["total_checks"],
            "safe_count": self.detection_stats.get("safe", 0),
            "low_risk_count": self.detection_stats.get("low_risk", 0),
            "suspicious_count": self.detection_stats.get("suspicious", 0),
            "dangerous_count": self.detection_stats.get("dangerous", 0),
            "critical_count": self.detection_stats.get("critical", 0),
        }

    @property
    def suspicious_output_action(self) -> str:
        """Return the explicit policy for suspicious tool output."""
        return self.config.suspicious_output_action

    def update_config(self, **kwargs):
        """Atomically validate and apply configuration updates.

        Unknown keys used to be silently ignored and individual assignments
        could leave the engine with a partially updated policy.  Build a new
        ``DetectionConfig`` first, then swap both references only after every
        field has passed validation.
        """
        valid_keys = {item.name for item in fields(DetectionConfig)}
        unknown = sorted(set(kwargs) - valid_keys)
        if unknown:
            raise ValueError(f"Unknown detection configuration field(s): {', '.join(unknown)}")
        candidate = replace(self.config, **kwargs)
        self.config = candidate
        self.detection_engine.config = candidate
        self.detection_engine.logger.setLevel(getattr(logging, candidate.log_level))

    def add_custom_pattern(self, group: str, pattern: str, **kwargs):
        """Add custom detection pattern"""
        self.detection_engine.pattern_manager.add_pattern(group, pattern, **kwargs)


def check_bounded_text(guardrail: Any, text: str) -> DetectionResult:
    """Check a file that has a size limit of its own (AGENTS.md, MEMORY.md).

    ``max_input_length`` bounds a user's message. Applied to these files, it
    refused every one over 10,000 characters as "too long", well below the
    limit that each documents, and the agent ran without it. The whole text is
    checked, at whatever length its own limit let through.
    """
    limit = getattr(getattr(guardrail, "config", None), "max_input_length", None)
    if limit is None or len(text) <= limit:
        return guardrail.check(text)
    return guardrail.check(text, max_length=len(text))


def create_guard(
    strict: bool = False, sensitivity: float = 1.0, **kwargs
) -> PromptInjectionGuard:
    """Factory function to create a guard instance"""
    config = DetectionConfig(strict_mode=strict, sensitivity=sensitivity, **kwargs)
    return PromptInjectionGuard(config)


def quick_check(user_input: str, strict: bool = False) -> dict[str, Any]:
    """Quick one-off check for prompt injection"""
    guard = create_guard(strict=strict)
    result = guard.check(user_input)
    return result.to_dict()
