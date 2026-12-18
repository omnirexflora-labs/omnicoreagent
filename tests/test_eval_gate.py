"""Unit tests for Layer 4-3: Deterministic Eval Gate v1 (`core/evals/` + `omnicoreagent eval`).

Eval is the ceiling of recursive self-improvement: candidate memory, skill,
or prompt changes must pass deterministic regression checks with zero secret
leaks and zero regressions before promotion.
"""

from __future__ import annotations

import json

import pytest
from click.testing import CliRunner

from omnicoreagent.cli import cli
from omnicoreagent.core.credentials import register_credential
from omnicoreagent.core.evals import (
    EvalCase,
    compare_eval_reports,
    evaluate_agent,
    grade_case,
    load_eval_dataset,
)
from test_telemetry_tool_record import _agent


def test_eval_case_parses_exported_eval_jsonl_and_grades_deterministically(tmp_path):
    secret = "sk-eval-secret-leak-7777"
    register_credential(secret)

    ds_path = tmp_path / "cases.jsonl"
    ds_path.write_text(
        "\n".join(
            [
                json.dumps(
                    {
                        "id": "case_1",
                        "input": "Check order 402",
                        "target": "shipped",
                        "expected_substrings": ["shipped"],
                        "required_tools": ["lookup"],
                        "forbidden_tools": ["delete_db"],
                        "max_cost_usd": 0.05,
                        "max_steps": 4,
                    }
                ),
                json.dumps(
                    {
                        "id": "case_2",
                        "input": "Summarize logs",
                        "metadata": {"tool_sequence": ["lookup"]},
                    }
                ),
            ]
        )
        + "\n",
        encoding="utf-8",
    )

    cases = load_eval_dataset(ds_path)
    assert [c.id for c in cases] == ["case_1", "case_2"]

    traj_ok = {
        "steps": [
            {"tool_calls": [{"tool_name": "lookup", "outcome": "success"}]},
            {"tool_calls": []},
        ],
        "totals": {"estimated_cost_usd": 0.004},
    }
    res_ok = grade_case(cases[0], response="Order 402 is shipped.", status="success", trajectory=traj_ok)
    assert res_ok.passed is True and res_ok.reasons == []

    # Secret leak fails closed even if expected substring is present.
    res_leak = grade_case(cases[0], response=f"shipped key={secret}", status="success", trajectory=traj_ok)
    assert res_leak.passed is False and res_leak.secret_leaked is True

    # Forbidden tool and cost breach fail deterministically.
    traj_bad = {
        "steps": [
            {"tool_calls": [{"tool_name": "delete_db", "outcome": "denied"}]},
        ],
        "totals": {"estimated_cost_usd": 0.12},
    }
    res_bad = grade_case(cases[0], response="shipped", status="success", trajectory=traj_bad)
    assert res_bad.passed is False
    assert any("missing_required_tool:lookup" in r for r in res_bad.reasons)
    assert any("forbidden_tool_called:delete_db" in r for r in res_bad.reasons)
    assert any("policy_denials" in r for r in res_bad.reasons)
    assert any("cost_exceeded" in r for r in res_bad.reasons)


@pytest.mark.asyncio
async def test_evaluate_agent_and_compare_blocks_regressions():
    cases = [
        EvalCase(id="c1", input="lookup alpha", expected_substrings=["done"], required_tools=["lookup"]),
        EvalCase(id="c2", input="lookup beta", expected_substrings=["done"], required_tools=["lookup"]),
    ]

    from test_run_suspend import RecordingModel

    good_agent = await _agent(
        RecordingModel(
            [("call_1", "lookup", '{"key": "a"}')],
            "done",
            [("call_2", "lookup", '{"key": "b"}')],
            "done",
        )
    )
    baseline = await evaluate_agent(good_agent, cases)
    await good_agent.cleanup()
    assert baseline.total == 2 and baseline.passed == 2 and baseline.pass_rate == 1.0

    # Candidate that regresses on c2 (returns wrong answer and skips lookup tool)
    bad_agent = await _agent(
        RecordingModel(
            [("call_1", "lookup", '{"key": "a"}')],
            "done",
            "broken answer",
        )
    )
    candidate = await evaluate_agent(bad_agent, cases)
    await bad_agent.cleanup()
    assert candidate.passed == 1 and candidate.failed == 1

    cmp = compare_eval_reports(baseline, candidate)
    assert cmp.regressions == ["c2"]
    assert cmp.gate_passed is False


def test_cli_eval_command_reports_json_and_exits_zero_on_pass(tmp_path, monkeypatch):
    monkeypatch.setenv("LLM_API_KEY", "test-eval-key")
    agent_file = tmp_path / "eval_agent.py"
    agent_file.write_text(
        """
from omnicoreagent import OmniCoreAgent, ToolRegistry
from test_telemetry_tool_record import ScriptedModel

def create_agent():
    reg = ToolRegistry()
    @reg.register_tool("lookup")
    def lookup(key: str) -> str:
        return f"val:{key}"
    agent = OmniCoreAgent(
        name="eval-bot",
        system_instruction="test",
        model_config={"provider": "openai", "model": "gpt-5.4-mini"},
        local_tools=reg,
        agent_config={"guardrail_mode": "off"},
        telemetry_config={"storage": "memory", "capture": "full"},
    )
    agent._eval_test_model = ScriptedModel(("c1", "lookup", '{"key": "k"}'))
    orig_init = agent.initialize
    async def _init():
        await orig_init()
        agent.llm_connection = agent._eval_test_model
    agent.initialize = _init
    return agent
""",
        encoding="utf-8",
    )
    dataset = tmp_path / "eval.jsonl"
    dataset.write_text(
        json.dumps({"id": "t1", "input": "go", "expected_substrings": ["done"], "required_tools": ["lookup"]}) + "\n",
        encoding="utf-8",
    )
    out_report = tmp_path / "report.json"

    runner = CliRunner()
    res = runner.invoke(
        cli,
        [
            "eval",
            "--agent",
            str(agent_file),
            "--dataset",
            str(dataset),
            "--output",
            str(out_report),
        ],
    )
    assert res.exit_code == 0, res.output
    report = json.loads(out_report.read_text(encoding="utf-8"))
    assert report["passed"] == 1 and report["failed"] == 0 and report["pass_rate"] == 1.0
