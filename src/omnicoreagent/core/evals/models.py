"""Models for OmniCoreAgent's deterministic Evaluation Gate (the ceiling of RSI)."""

from __future__ import annotations

from dataclasses import asdict, dataclass, field
from typing import Any


@dataclass
class EvalCase:
    """One deterministic regression or capability evaluation case."""

    id: str
    input: str
    target: str | None = None
    expected_substrings: list[str] = field(default_factory=list)
    forbidden_substrings: list[str] = field(default_factory=list)
    required_tools: list[str] = field(default_factory=list)
    forbidden_tools: list[str] = field(default_factory=list)
    max_cost_usd: float | None = None
    max_steps: int | None = None
    allow_policy_denials: bool = False
    expected_status: str | None = None
    metadata: dict[str, Any] = field(default_factory=dict)

    @classmethod
    def from_dict(cls, data: dict[str, Any], *, index: int = 0) -> "EvalCase":
        case_id = str(data.get("id") or f"case_{index}")
        prompt = str(data.get("input") or "")
        if not prompt.strip():
            raise ValueError(f"EvalCase '{case_id}' is missing a non-empty 'input'")
        return cls(
            id=case_id,
            input=prompt,
            target=data.get("target"),
            expected_substrings=[str(s) for s in (data.get("expected_substrings") or [])],
            forbidden_substrings=[str(s) for s in (data.get("forbidden_substrings") or [])],
            required_tools=[str(t) for t in (data.get("required_tools") or [])],
            forbidden_tools=[str(t) for t in (data.get("forbidden_tools") or [])],
            max_cost_usd=(
                float(data["max_cost_usd"])
                if data.get("max_cost_usd") is not None
                else None
            ),
            max_steps=(
                int(data["max_steps"]) if data.get("max_steps") is not None else None
            ),
            allow_policy_denials=bool(data.get("allow_policy_denials", False)),
            expected_status=(
                str(data["expected_status"])
                if data.get("expected_status") is not None
                else None
            ),
            metadata=dict(data.get("metadata") or {}),
        )


@dataclass
class EvalCaseResult:
    """Deterministic grading verdict for one :class:`EvalCase`."""

    case_id: str
    passed: bool
    run_id: str | None = None
    status: str = ""
    response: str = ""
    tool_sequence: list[str] = field(default_factory=list)
    policy_denials: list[str] = field(default_factory=list)
    estimated_cost_usd: float | None = None
    steps_count: int = 0
    secret_leaked: bool = False
    reasons: list[str] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass
class EvalReport:
    """Aggregate report over an evaluation dataset."""

    total: int
    passed: int
    failed: int
    pass_rate: float
    total_cost_usd: float
    policy_violations: int
    secret_leaks: int
    results: list[EvalCaseResult] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        return {
            "total": self.total,
            "passed": self.passed,
            "failed": self.failed,
            "pass_rate": self.pass_rate,
            "total_cost_usd": self.total_cost_usd,
            "policy_violations": self.policy_violations,
            "secret_leaks": self.secret_leaks,
            "results": [r.to_dict() for r in self.results],
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> "EvalReport":
        results = [
            EvalCaseResult(**r) if isinstance(r, dict) else r
            for r in (data.get("results") or [])
        ]
        return cls(
            total=int(data.get("total", len(results))),
            passed=int(data.get("passed", sum(1 for r in results if r.passed))),
            failed=int(data.get("failed", sum(1 for r in results if not r.passed))),
            pass_rate=float(data.get("pass_rate", 0.0)),
            total_cost_usd=float(data.get("total_cost_usd", 0.0)),
            policy_violations=int(data.get("policy_violations", 0)),
            secret_leaks=int(data.get("secret_leaks", 0)),
            results=results,
        )


@dataclass
class EvalComparison:
    """Regression gate verdict comparing a candidate against a baseline report."""

    baseline_pass_rate: float
    candidate_pass_rate: float
    pass_rate_delta: float
    regressions: list[str] = field(default_factory=list)
    improvements: list[str] = field(default_factory=list)
    cost_ratio: float | None = None
    gate_passed: bool = True
    reasons: list[str] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)
