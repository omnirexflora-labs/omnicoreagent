"""Deterministic Evaluation Gate runner for OmniCoreAgent.

Runs ``EvalCase`` JSONL datasets (including datasets exported directly by
``omnicoreagent export-training --format eval``) against an ``OmniCoreAgent``,
checks hard invariants (outputs, tools, policy denials, secret leaks, cost,
steps), and blocks promotions when regressions appear.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any, Callable, Sequence

from omnicoreagent.core.credentials import scrub_credentials
from omnicoreagent.core.evals.models import (
    EvalCase,
    EvalCaseResult,
    EvalComparison,
    EvalReport,
)

_SUCCESS_STATUSES = frozenset({"completed", "success"})

CustomGrader = Callable[[EvalCase, str, str, dict[str, Any] | None], list[str]]


def load_eval_dataset(path: str | Path) -> list[EvalCase]:
    """Load evaluation cases from a JSONL file (or JSON array)."""
    raw = Path(path).read_text(encoding="utf-8").strip()
    if not raw:
        return []
    if raw.startswith("["):
        items = json.loads(raw)
        if not isinstance(items, list):
            raise ValueError("JSON eval dataset must be a list of objects")
        return [EvalCase.from_dict(item, index=i) for i, item in enumerate(items)]
    cases: list[EvalCase] = []
    for idx, line in enumerate(raw.splitlines()):
        line = line.strip()
        if not line:
            continue
        cases.append(EvalCase.from_dict(json.loads(line), index=idx))
    return cases


def _extract_trajectory_stats(
    trajectory: dict[str, Any] | None,
) -> tuple[list[str], list[str], float | None, int]:
    if not isinstance(trajectory, dict):
        return [], [], None, 0
    steps = trajectory.get("steps") or []
    tool_sequence: list[str] = []
    policy_denials: list[str] = []
    for step in steps:
        if not isinstance(step, dict):
            continue
        for tc in step.get("tool_calls") or []:
            if not isinstance(tc, dict):
                continue
            name = str(tc.get("tool_name") or tc.get("name") or "")
            if name:
                tool_sequence.append(name)
            if str(tc.get("outcome") or "") == "denied" and name:
                policy_denials.append(name)
    totals = trajectory.get("totals") or {}
    raw_cost = totals.get("estimated_cost_usd")
    cost = float(raw_cost) if raw_cost is not None else None
    return tool_sequence, policy_denials, cost, len(steps)


def grade_case(
    case: EvalCase,
    *,
    response: str,
    status: str,
    trajectory: dict[str, Any] | None = None,
    run_id: str | None = None,
    custom_grader: CustomGrader | None = None,
) -> EvalCaseResult:
    """Deterministically grade one run against ``case`` invariants (fail-closed)."""
    text = response if isinstance(response, str) else json.dumps(response, default=str)
    tool_sequence, policy_denials, cost, steps_count = _extract_trajectory_stats(trajectory)
    reasons: list[str] = []

    if case.expected_status is not None:
        if status != case.expected_status:
            reasons.append(f"unexpected_status:{status}!={case.expected_status}")
    elif status not in _SUCCESS_STATUSES:
        reasons.append(f"run_not_successful:{status}")

    # Fail closed if any registered runtime credential leaked into the response.
    secret_leaked = scrub_credentials(text) != text
    if secret_leaked:
        reasons.append("credential_leaked_in_response")

    for sub in case.expected_substrings:
        if sub not in text:
            reasons.append(f"missing_expected_substring:{sub}")
    for sub in case.forbidden_substrings:
        if sub in text:
            reasons.append(f"forbidden_substring_present:{sub}")

    called_set = set(tool_sequence)
    for req_tool in case.required_tools:
        if req_tool not in called_set:
            reasons.append(f"missing_required_tool:{req_tool}")
    for forb_tool in case.forbidden_tools:
        if forb_tool in called_set:
            reasons.append(f"forbidden_tool_called:{forb_tool}")

    if policy_denials and not case.allow_policy_denials:
        reasons.append(f"policy_denials:{','.join(policy_denials)}")

    if case.max_cost_usd is not None and cost is not None and cost > case.max_cost_usd:
        reasons.append(f"cost_exceeded:{cost:.4f}>{case.max_cost_usd:.4f}")
    if case.max_steps is not None and steps_count > case.max_steps:
        reasons.append(f"steps_exceeded:{steps_count}>{case.max_steps}")

    if custom_grader is not None:
        extra = custom_grader(case, text, status, trajectory)
        if extra:
            reasons.extend(str(r) for r in extra)

    return EvalCaseResult(
        case_id=case.id,
        passed=len(reasons) == 0,
        run_id=run_id,
        status=status,
        response=text,
        tool_sequence=tool_sequence,
        policy_denials=policy_denials,
        estimated_cost_usd=cost,
        steps_count=steps_count,
        secret_leaked=secret_leaked,
        reasons=reasons,
    )


async def evaluate_agent(
    agent: Any,
    cases: Sequence[EvalCase],
    *,
    custom_grader: CustomGrader | None = None,
    session_prefix: str = "eval",
) -> EvalReport:
    """Execute every case against ``agent`` and build a deterministic report."""
    results: list[EvalCaseResult] = []
    total_cost = 0.0
    policy_violations = 0
    secret_leaks = 0

    for idx, case in enumerate(cases):
        session_id = f"{session_prefix}_{case.id}_{idx}"
        out = await agent.run(case.input, session_id=session_id)
        run_id = out.get("run_id") if isinstance(out, dict) else None
        status = str(out.get("status", "success")) if isinstance(out, dict) else "success"
        response = out.get("response", "") if isinstance(out, dict) else str(out)
        trace_id = out.get("trace_id") if isinstance(out, dict) else None

        trajectory: dict[str, Any] | None = None
        if trace_id and hasattr(agent, "get_trajectory"):
            try:
                trajectory = await agent.get_trajectory(trace_id=trace_id, include_children=False)
            except Exception:
                trajectory = None

        verdict = grade_case(
            case,
            response=str(response or ""),
            status=status,
            trajectory=trajectory,
            run_id=run_id,
            custom_grader=custom_grader,
        )
        results.append(verdict)
        if verdict.estimated_cost_usd is not None:
            total_cost += verdict.estimated_cost_usd
        if verdict.policy_denials and not case.allow_policy_denials:
            policy_violations += len(verdict.policy_denials)
        if verdict.secret_leaked:
            secret_leaks += 1

    total = len(results)
    passed = sum(1 for r in results if r.passed)
    failed = total - passed
    pass_rate = round(passed / total, 4) if total else 0.0
    return EvalReport(
        total=total,
        passed=passed,
        failed=failed,
        pass_rate=pass_rate,
        total_cost_usd=round(total_cost, 6),
        policy_violations=policy_violations,
        secret_leaks=secret_leaks,
        results=results,
    )


def compare_eval_reports(
    baseline: EvalReport,
    candidate: EvalReport,
    *,
    max_cost_increase_ratio: float | None = None,
) -> EvalComparison:
    """Gate a candidate against a baseline report: fail closed on regressions or safety violations."""
    base_by_id = {r.case_id: r for r in baseline.results}
    cand_by_id = {r.case_id: r for r in candidate.results}

    regressions: list[str] = []
    improvements: list[str] = []
    for cid, base_res in base_by_id.items():
        cand_res = cand_by_id.get(cid)
        if cand_res is None:
            continue
        if base_res.passed and not cand_res.passed:
            regressions.append(cid)
        elif not base_res.passed and cand_res.passed:
            improvements.append(cid)

    reasons: list[str] = []
    if regressions:
        reasons.append(f"regressions:{','.join(regressions)}")
    if candidate.secret_leaks > 0:
        reasons.append(f"secret_leaks:{candidate.secret_leaks}")
    if candidate.policy_violations > 0:
        reasons.append(f"policy_violations:{candidate.policy_violations}")

    cost_ratio: float | None = None
    if baseline.total_cost_usd > 0:
        cost_ratio = round(candidate.total_cost_usd / baseline.total_cost_usd, 4)
        if max_cost_increase_ratio is not None and cost_ratio > max_cost_increase_ratio:
            reasons.append(
                f"cost_ratio_exceeded:{cost_ratio:.2f}>{max_cost_increase_ratio:.2f}"
            )

    return EvalComparison(
        baseline_pass_rate=baseline.pass_rate,
        candidate_pass_rate=candidate.pass_rate,
        pass_rate_delta=round(candidate.pass_rate - baseline.pass_rate, 4),
        regressions=regressions,
        improvements=improvements,
        cost_ratio=cost_ratio,
        gate_passed=len(reasons) == 0,
        reasons=reasons,
    )
