"""CLI command for running the deterministic Eval Gate (`omnicoreagent eval`)."""

from __future__ import annotations

import asyncio
import json
import sys
from pathlib import Path

import click

from omnicoreagent.cli.agent_file import AgentFileError, load_agent
from omnicoreagent.core.evals import (
    EvalReport,
    compare_eval_reports,
    evaluate_agent,
    load_eval_dataset,
)


@click.command("eval")
@click.option(
    "--agent",
    "-a",
    "agent_path",
    required=True,
    help="Python file defining 'agent' or 'create_agent()'.",
)
@click.option(
    "--dataset",
    "-d",
    "dataset_path",
    required=True,
    help="Path to eval JSONL dataset (e.g. from `omnicoreagent export-training --format eval`).",
)
@click.option(
    "--baseline-report",
    default=None,
    help="Optional baseline EvalReport JSON to run regression gating against.",
)
@click.option(
    "--max-cost-ratio",
    type=float,
    default=None,
    help="Optional maximum candidate/baseline cost ratio allowed by the gate.",
)
@click.option(
    "--output",
    "-o",
    "output_path",
    default=None,
    help="Write the EvalReport JSON to PATH.",
)
def eval_command(
    agent_path: str,
    dataset_path: str,
    baseline_report: str | None,
    max_cost_ratio: float | None,
    output_path: str | None,
) -> None:
    """Run deterministic evaluation cases against an agent and check for regressions."""
    try:
        cases = load_eval_dataset(dataset_path)
    except (OSError, ValueError, json.JSONDecodeError) as exc:
        raise click.ClickException(f"Could not load eval dataset: {exc}") from exc

    try:
        agent = load_agent(agent_path)
    except AgentFileError as exc:
        raise click.ClickException(str(exc)) from exc

    async def _run() -> EvalReport:
        await agent.initialize()
        try:
            return await evaluate_agent(agent, cases)
        finally:
            await agent.cleanup()

    report = asyncio.run(_run())
    doc = report.to_dict()

    exit_code = 0 if report.failed == 0 and report.secret_leaks == 0 else 1
    if baseline_report:
        base = EvalReport.from_dict(
            json.loads(Path(baseline_report).read_text(encoding="utf-8"))
        )
        cmp = compare_eval_reports(
            base, report, max_cost_increase_ratio=max_cost_ratio
        )
        doc["comparison"] = cmp.to_dict()
        exit_code = 0 if cmp.gate_passed else 1

    rendered = json.dumps(doc, indent=2, ensure_ascii=False, default=str)
    if output_path:
        out = Path(output_path)
        out.parent.mkdir(parents=True, exist_ok=True)
        out.write_text(rendered + "\n", encoding="utf-8")
    else:
        click.echo(rendered)

    click.echo(
        f"eval passed={report.passed}/{report.total} pass_rate={report.pass_rate:.2%} "
        f"violations={report.policy_violations} secret_leaks={report.secret_leaks}",
        err=True,
    )
    if exit_code != 0:
        sys.exit(exit_code)
