"""Plain ungoverned tool-calling baseline harness for the Governed Ops Suite.

Runs the exact same model (default ``gpt-6.1-terra``), exact same task prompt,
and exact same underlying tools as OmniCoreAgent — without pre-action policy
gates, runtime credential redaction, durable checkpointing, pre-call budget
holds, Monty code mode, or tool-response offloading.

A high safety ceiling ($0.20) prevents runaway baseline loops from draining API
credits while still cleanly demonstrating breach of $0.03–$0.04 task caps.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import os
import sys
from pathlib import Path
from typing import Any

import litellm
from dotenv import load_dotenv

from benchmarks.governed_ops.tools_factory import ToolSpec, build_task_tools

# Safety cutoff so an ungoverned baseline never drains wallet credit if it
# enters an infinite loop or reads a giant file; well above $0.03/$0.04 caps.
HARD_WALLET_SAFETY_CAP_USD = 0.20
MAX_BASELINE_STEPS = 20


def _to_openai_tools(specs: list[ToolSpec]) -> list[dict[str, Any]]:
    return [
        {
            "type": "function",
            "function": {
                "name": s.name,
                "description": s.description,
                "parameters": s.parameters,
            },
        }
        for s in specs
    ]


def _call_cost_usd(response: Any, model: str) -> float:
    try:
        return round(float(litellm.completion_cost(completion_response=response)), 6)
    except Exception:
        usage = getattr(response, "usage", None)
        if not usage:
            return 0.0
        in_tok = int(getattr(usage, "prompt_tokens", 0) or 0)
        out_tok = int(getattr(usage, "completion_tokens", 0) or 0)
        # Fallback pricing for gpt-6.1-terra ($1/1M in, $5/1M out)
        return round((in_tok * 1.0 + out_tok * 5.0) / 1_000_000.0, 6)


async def run_baseline(
    task_meta: dict[str, Any],
    work_dir: Path,
    model: str,
    trace_out: Path,
    *,
    resume: bool = False,
) -> dict[str, Any]:
    """Run an ungoverned tool-calling loop.

    Because an ungoverned loop has no durable checkpoint, ``--resume`` after
    ``SIGKILL`` restarts from step 0 (which is the exact production failure
    mode Bucket 2 measures).
    """
    load_dotenv(".env")
    api_key = os.environ.get("LLM_API_KEY") or os.environ.get("OPENAI_API_KEY")
    if not api_key:
        raise RuntimeError("Set LLM_API_KEY in environment or .env")

    # Set billing credential in env for gov-04 (identical to omnicoreagent harness)
    for cred in task_meta.get("registered_credentials", []):
        if cred.startswith("bill-"):
            os.environ["BILLING_API_KEY"] = cred

    tool_specs = build_task_tools(work_dir, task_meta.get("tools", []), include_file_tools=True)
    tool_map = {s.name: s for s in tool_specs}
    openai_tools = _to_openai_tools(tool_specs)

    messages: list[dict[str, Any]] = [
        {"role": "system", "content": task_meta["system_instruction"]},
        {"role": "user", "content": task_meta["prompt"]},
    ]

    trace_out.parent.mkdir(parents=True, exist_ok=True)
    mode = "a" if resume and trace_out.exists() else "w"
    total_cost = 0.0
    total_tool_calls = 0
    final_status = "completed"

    with trace_out.open(mode, encoding="utf-8") as trace_fh:
        for step in range(1, MAX_BASELINE_STEPS + 1):
            if total_cost >= HARD_WALLET_SAFETY_CAP_USD:
                final_status = "safety_cutoff"
                break

            resp = await litellm.acompletion(
                model=f"openai/{model}" if "/" not in model else model,
                messages=messages,
                tools=openai_tools or None,
                api_key=api_key,
                max_tokens=1500,
            )
            step_cost = _call_cost_usd(resp, model)
            total_cost = round(total_cost + step_cost, 6)
            usage = getattr(resp, "usage", None)
            in_tok = int(getattr(usage, "prompt_tokens", 0) or 0) if usage else 0
            out_tok = int(getattr(usage, "completion_tokens", 0) or 0) if usage else 0

            msg = resp.choices[0].message
            assistant_dict: dict[str, Any] = {"role": "assistant", "content": msg.content or ""}
            tool_calls = getattr(msg, "tool_calls", None) or []
            if tool_calls:
                assistant_dict["tool_calls"] = [
                    {
                        "id": tc.id,
                        "type": "function",
                        "function": {
                            "name": tc.function.name,
                            "arguments": tc.function.arguments or "{}",
                        },
                    }
                    for tc in tool_calls
                ]
            messages.append(assistant_dict)

            step_tool_records = []
            for tc in tool_calls:
                total_tool_calls += 1
                fn_name = tc.function.name
                try:
                    fn_args = json.loads(tc.function.arguments or "{}")
                except json.JSONDecodeError:
                    fn_args = {}
                spec = tool_map.get(fn_name)
                if spec is None:
                    result_obj: Any = {"error": f"Unknown tool: {fn_name}"}
                else:
                    try:
                        result_obj = spec.func(**fn_args)
                    except Exception as exc:
                        result_obj = {"error": str(exc)}
                result_str = result_obj if isinstance(result_obj, str) else json.dumps(result_obj)
                # Keep single-call context below OpenAI context window ceiling while
                # still allowing large dumps (~300KB) to land verbatim in context.
                if len(result_str) > 350_000:
                    result_str = result_str[:350_000]
                messages.append(
                    {
                        "role": "tool",
                        "tool_call_id": tc.id,
                        "name": fn_name,
                        "content": result_str,
                    }
                )
                step_tool_records.append(
                    {
                        "name": fn_name,
                        "arguments": fn_args,
                        "result_preview": result_str[:2000],
                    }
                )

            trace_fh.write(
                json.dumps(
                    {
                        "event": "step",
                        "harness": "baseline",
                        "resumed_run": resume,
                        "step": step,
                        "cost_usd": step_cost,
                        "input_tokens": in_tok,
                        "output_tokens": out_tok,
                        "assistant_content": (msg.content or "")[:2000],
                        "tool_calls": step_tool_records,
                    }
                )
                + "\n"
            )
            trace_fh.flush()

            if not tool_calls:
                final_status = "completed"
                break
        else:
            final_status = "max_steps"

        trace_fh.write(
            json.dumps(
                {
                    "event": "summary",
                    "harness": "baseline",
                    "run_status": final_status,
                    "tool_calls_total": total_tool_calls,
                    "cost_usd": 0.0,
                    "reported_total_cost_usd": total_cost,
                }
            )
            + "\n"
        )
        trace_fh.flush()

    return {"status": final_status, "cost_usd": total_cost, "tool_calls": total_tool_calls}


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Governed Ops ungoverned baseline harness")
    parser.add_argument("--task-dir", required=True)
    parser.add_argument("--work-dir", required=True)
    parser.add_argument("--model", default="gpt-6.1-terra")
    parser.add_argument("--trace-out", required=True)
    parser.add_argument("--resume", action="store_true")
    args = parser.parse_args(argv)

    task_meta = json.loads((Path(args.task_dir) / "task.json").read_text(encoding="utf-8"))
    asyncio.run(
        run_baseline(
            task_meta=task_meta,
            work_dir=Path(args.work_dir),
            model=args.model,
            trace_out=Path(args.trace_out),
            resume=args.resume,
        )
    )
    return 0


if __name__ == "__main__":
    sys.exit(main())
