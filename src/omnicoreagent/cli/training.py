"""CLI commands for training/eval export and delayed outcome recording.

- ``omnicoreagent export-training``: exports finished runs to SFT, DPO
  (TRL or OpenAI schemas), Eval (Inspect AI / OmniCoreAgent eval gate), or Raw
  JSONL directly from ``--telemetry-path`` or an ``--agent`` file.
- ``omnicoreagent record-outcome``: attaches a delayed outcome reward/label
  offline to ``--telemetry-path``, via ``--agent``, or over HTTP against an
  OmniServe ``--server`` URL (``POST /runs/{run_id}/outcome``).
"""

from __future__ import annotations

import asyncio
import json
import os
import urllib.error
import urllib.request
from typing import Any

import click

from omnicoreagent.cli.agent_file import AgentFileError, load_agent
from omnicoreagent.core.telemetry.models import (
    ActorType,
    TelemetryActor,
    TelemetryEvent,
    TraceFilter,
    telemetry_id,
    utc_now,
)
from omnicoreagent.core.telemetry.store import shared_jsonl_telemetry_store
from omnicoreagent.core.telemetry.training_export import (
    DPO_SCHEMAS,
    EXPORT_FORMATS,
    PAIR_BY_MODES,
    REWARD_STRATEGIES,
    ExportFilter,
    export_training_dataset,
    load_training_records_from_store,
)

DEFAULT_TELEMETRY_PATH = "./workspace/telemetry/traces.jsonl"


@click.command("export-training")
@click.option(
    "--telemetry-path",
    default=None,
    help=f"Path to traces.jsonl (default: {DEFAULT_TELEMETRY_PATH} when --agent is omitted).",
)
@click.option(
    "--agent",
    "-a",
    "agent_path",
    default=None,
    help="Python file defining 'agent' or 'create_agent()' (for DB-backed stores).",
)
@click.option(
    "--format",
    "fmt",
    type=click.Choice(EXPORT_FORMATS),
    default="sft",
    show_default=True,
    help="Output dataset format.",
)
@click.option(
    "--dpo-schema",
    type=click.Choice(DPO_SCHEMAS),
    default="trl",
    show_default=True,
    help="Preference schema when --format dpo.",
)
@click.option(
    "--pair-by",
    type=click.Choice(PAIR_BY_MODES),
    default="request",
    show_default=True,
    help="Grouping key for DPO pairs.",
)
@click.option(
    "--min-reward-margin",
    type=float,
    default=0.1,
    show_default=True,
    help="Minimum reward gap between chosen and rejected DPO runs.",
)
@click.option(
    "--outcome-only",
    is_flag=True,
    default=False,
    help="Export only runs that have at least one recorded outcome.",
)
@click.option("--min-reward", type=float, default=None, help="Minimum aggregated reward.")
@click.option("--max-reward", type=float, default=None, help="Maximum aggregated reward.")
@click.option("--label", default=None, help="Keep only runs with an outcome matching this label.")
@click.option("--status", default=None, help="Filter by terminal run status (e.g. completed).")
@click.option("--agent-name", default=None, help="Filter by agent name.")
@click.option("--since", default=None, help="ISO-8601 lower bound on run start timestamp.")
@click.option("--run-id", default=None, help="Export a single run_id.")
@click.option("--session-id", default=None, help="Filter by session_id.")
@click.option("--limit", type=int, default=None, help="Maximum number of input runs to export.")
@click.option(
    "--reward-strategy",
    type=click.Choice(REWARD_STRATEGIES),
    default="latest",
    show_default=True,
    help="How to reduce multiple outcomes on one run into a scalar reward.",
)
@click.option(
    "--output",
    "-o",
    "output_path",
    default=None,
    help="Write JSONL output to PATH instead of stdout.",
)
@click.option(
    "--manifest-out",
    default=None,
    help="Write a sidecar JSON manifest with run_ids, rewards, and policy versions.",
)
def export_training_command(
    telemetry_path: str | None,
    agent_path: str | None,
    fmt: str,
    dpo_schema: str,
    pair_by: str,
    min_reward_margin: float,
    outcome_only: bool,
    min_reward: float | None,
    max_reward: float | None,
    label: str | None,
    status: str | None,
    agent_name: str | None,
    since: str | None,
    run_id: str | None,
    session_id: str | None,
    limit: int | None,
    reward_strategy: str,
    output_path: str | None,
    manifest_path: str | None = None,
    manifest_out: str | None = None,
) -> None:
    """Export finished runs into redacted SFT, DPO, Eval, or Raw JSONL datasets."""
    if telemetry_path and agent_path:
        raise click.UsageError("Give at most one of --telemetry-path or --agent")

    filt = ExportFilter(
        outcome_only=outcome_only,
        min_reward=min_reward,
        max_reward=max_reward,
        label=label,
        status=status,
        agent=agent_name,
        since=since,
        run_id=run_id,
        session_id=session_id,
        limit=limit,
        reward_strategy=reward_strategy,
    )

    async def _load() -> list[dict[str, Any]]:
        if agent_path:
            try:
                agent = load_agent(agent_path)
            except AgentFileError as exc:
                raise click.ClickException(str(exc)) from exc
            try:
                agent._ensure_telemetry()
                return await load_training_records_from_store(
                    agent.telemetry_store,
                    memory_router=agent.memory_router,
                    filt=filt,
                )
            finally:
                await agent.cleanup()
        store = shared_jsonl_telemetry_store(telemetry_path or DEFAULT_TELEMETRY_PATH)
        return await load_training_records_from_store(store, filt=filt)

    records = asyncio.run(_load())
    summary = export_training_dataset(
        records,
        fmt=fmt,
        dpo_schema=dpo_schema,
        pair_by=pair_by,
        min_reward_margin=min_reward_margin,
        filt=filt,
        output_path=output_path,
        manifest_path=manifest_out or manifest_path,
    )
    if output_path is None:
        for row in summary.rows:
            click.echo(json.dumps(row, ensure_ascii=False, default=str))
    click.echo(
        f"format={summary.format} exported={summary.exported_count} skipped={summary.skipped_count}",
        err=True,
    )


@click.command("record-outcome")
@click.option("--run-id", required=True, help="The finished run_id to attach the outcome to.")
@click.option("--source", required=True, help="Who reports this outcome (e.g. github, reviewer, ci).")
@click.option("--reward", type=float, default=None, help="Numeric reward signal (e.g. 1.0 or 0.0).")
@click.option("--label", default=None, help="Short outcome label (e.g. merged, closed_unmerged).")
@click.option("--detail", default="{}", help="JSON object of structured metadata.")
@click.option("--telemetry-path", default=None, help="Append outcome directly to a traces.jsonl store.")
@click.option("--agent", "-a", "agent_path", default=None, help="Agent file to call agent.record_outcome().")
@click.option("--server", default=None, help="OmniServe base URL (POST /runs/{run_id}/outcome).")
@click.option(
    "--api-key",
    default=None,
    help="Bearer token for --server (falls back to OMNICOREAGENT_SERVE_API_KEY env var).",
)
def record_outcome_command(
    run_id: str,
    source: str,
    reward: float | None,
    label: str | None,
    detail: str,
    telemetry_path: str | None,
    agent_path: str | None,
    server: str | None,
    api_key: str | None,
) -> None:
    """Attach a delayed real-world outcome to a finished run."""
    targets = [bool(telemetry_path), bool(agent_path), bool(server)]
    if sum(targets) > 1:
        raise click.UsageError("Choose only one of --telemetry-path, --agent, or --server")
    if not any(targets):
        telemetry_path = DEFAULT_TELEMETRY_PATH

    try:
        parsed_detail = json.loads(detail)
    except json.JSONDecodeError as exc:
        raise click.UsageError(f"--detail must be valid JSON: {exc}") from exc
    if not isinstance(parsed_detail, dict):
        raise click.UsageError("--detail must be a JSON object")

    if server:
        outcome = _post_outcome_http(
            server=server,
            run_id=run_id,
            source=source,
            reward=reward,
            label=label,
            detail=parsed_detail,
            api_key=api_key or os.environ.get("OMNICOREAGENT_SERVE_API_KEY"),
        )
        click.echo(json.dumps(outcome, indent=2, ensure_ascii=False, default=str))
        return

    async def _record() -> dict[str, Any]:
        if agent_path:
            try:
                agent = load_agent(agent_path)
            except AgentFileError as exc:
                raise click.ClickException(str(exc)) from exc
            try:
                return await agent.record_outcome(
                    run_id,
                    source=source,
                    reward=reward,
                    label=label,
                    detail=parsed_detail,
                )
            finally:
                await agent.cleanup()

        store = shared_jsonl_telemetry_store(telemetry_path or DEFAULT_TELEMETRY_PATH)
        traces = [
            t
            for t in await store.list_traces(TraceFilter(run_id=run_id))
            if any(span.kind == "agent.run" for span in t.spans)
        ]
        if not traces:
            raise click.ClickException(f"No trace found for run_id={run_id} in {telemetry_path}")
        traces.sort(key=lambda t: t.started_at)
        last_trace = traces[-1]
        outcome = {
            "outcome_id": telemetry_id("outcome"),
            "reward": float(reward) if reward is not None else None,
            "label": label,
            "source": source.strip(),
            "detail": parsed_detail,
            "recorded_at": utc_now().isoformat(),
        }
        event = TelemetryEvent(
            trace_id=last_trace.trace_id,
            event_type="run_outcome",
            actor=TelemetryActor(type=ActorType.SYSTEM, name=outcome["source"]),
            output=dict(outcome),
            metadata={"run_id": run_id, "outcome_id": outcome["outcome_id"]},
        )
        await store.append_event(last_trace.trace_id, event)
        flush = getattr(store, "flush", None)
        if flush is not None:
            await flush()
        return outcome

    result = asyncio.run(_record())
    click.echo(json.dumps(result, indent=2, ensure_ascii=False, default=str))


def _post_outcome_http(
    *,
    server: str,
    run_id: str,
    source: str,
    reward: float | None,
    label: str | None,
    detail: dict[str, Any],
    api_key: str | None,
) -> dict[str, Any]:
    url = f"{server.rstrip('/')}/runs/{run_id}/outcome"
    payload: dict[str, Any] = {"source": source.strip(), "detail": detail}
    if reward is not None:
        payload["reward"] = float(reward)
    if label is not None:
        payload["label"] = label
    headers = {"Content-Type": "application/json"}
    if api_key:
        headers["Authorization"] = f"Bearer {api_key}"
    req = urllib.request.Request(
        url,
        data=json.dumps(payload).encode("utf-8"),
        headers=headers,
        method="POST",
    )
    try:
        with urllib.request.urlopen(req, timeout=30) as resp:
            return json.loads(resp.read().decode("utf-8"))
    except urllib.error.HTTPError as exc:
        body = exc.read().decode("utf-8", errors="replace")
        raise click.ClickException(f"HTTP {exc.code} from {url}: {body}") from exc
    except urllib.error.URLError as exc:
        raise click.ClickException(f"Could not reach {url}: {exc.reason}") from exc
