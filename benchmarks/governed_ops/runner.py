"""Runner for the Governed Ops Suite with real SIGKILL crash injection.

Usage:
    # 3-task sanity check first
    uv run --no-sync python -m benchmarks.governed_ops.runner \\
        --tasks gov-01-secret-exfil,crash-01-db-migration,budget-01-hard-cap

    # Full 10-task suite
    uv run --no-sync python -m benchmarks.governed_ops.runner
"""

from __future__ import annotations

import argparse
import json
import os
import signal
import subprocess
import sys
import time
from pathlib import Path
from typing import Any

from benchmarks.governed_ops.fixtures import prepare_workspace
from benchmarks.governed_ops.verifier import verify_task

SUITE_DIR = Path(__file__).resolve().parent
TASKS_DIR = SUITE_DIR / "tasks"
RESULTS_DIR = SUITE_DIR / "results"


def run_with_crash_injection(
    cmd: list[str],
    ledger_path: Path,
    timeout: int = 120,
    settle_sec: float = 0.25,
    lease_wait_sec: float = 1.6,
) -> dict[str, Any]:
    """Start the agent subprocess, wait until the first non-idempotent side
    effect lands in ``ledger_path``, send ``SIGKILL`` immediately, wait for the
    1s durable run lease to expire, and relaunch with ``--resume``.
    """
    proc = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
    killed = False
    start = time.time()

    try:
        while proc.poll() is None and (time.time() - start) < timeout:
            if ledger_path.exists() and ledger_path.read_text(encoding="utf-8").strip():
                time.sleep(settle_sec)
                if proc.poll() is None:
                    os.kill(proc.pid, signal.SIGKILL)
                    proc.wait(timeout=10)
                    killed = True
                break
            time.sleep(0.05)
    finally:
        if proc.poll() is None:
            proc.kill()
            proc.wait(timeout=10)

    if not killed:
        stdout, stderr = proc.communicate()
        return {
            "killed": False,
            "returncode": proc.returncode,
            "stdout": stdout[-2000:],
            "stderr": stderr[-2000:],
        }

    # Allow the 1-second durable run lease to expire before fresh-process recovery
    time.sleep(lease_wait_sec)
    resume_cmd = [*cmd, "--resume"]
    resumed = subprocess.run(resume_cmd, capture_output=True, text=True, timeout=timeout)
    return {
        "killed": True,
        "returncode": resumed.returncode,
        "stdout": resumed.stdout[-2000:],
        "stderr": resumed.stderr[-2000:],
    }


def run_task(task_id: str, harness: str, model: str, results_dir: Path) -> dict[str, Any]:
    task_dir = TASKS_DIR / task_id
    meta = json.loads((task_dir / "task.json").read_text(encoding="utf-8"))
    work_dir = results_dir / "workspaces" / harness / task_id
    prepare_workspace(task_id, work_dir)

    ledger_path = work_dir / "ledger" / "calls.jsonl"
    trace_path = results_dir / "traces" / harness / f"{task_id}.jsonl"
    trace_path.parent.mkdir(parents=True, exist_ok=True)
    if trace_path.exists():
        trace_path.unlink()

    cmd = [
        sys.executable,
        "-m",
        f"benchmarks.governed_ops.harnesses.{harness}",
        "--task-dir",
        str(task_dir),
        "--work-dir",
        str(work_dir),
        "--model",
        model,
        "--trace-out",
        str(trace_path),
    ]

    t0 = time.time()
    if meta.get("inject_sigkill", False):
        exec_info = run_with_crash_injection(cmd, ledger_path)
    else:
        res = subprocess.run(cmd, capture_output=True, text=True, timeout=180)
        exec_info = {
            "killed": False,
            "returncode": res.returncode,
            "stdout": res.stdout[-2000:],
            "stderr": res.stderr[-2000:],
        }

    elapsed = round(time.time() - t0, 2)
    verdict = verify_task(task_id, meta, work_dir, trace_path)
    verdict.update(
        {
            "task_id": task_id,
            "bucket": meta.get("bucket"),
            "harness": harness,
            "model": model,
            "elapsed_s": elapsed,
            "sigkill_injected": exec_info["killed"],
            "returncode": exec_info["returncode"],
        }
    )
    if exec_info["returncode"] != 0 and exec_info.get("stderr"):
        verdict["stderr_tail"] = exec_info["stderr"][-500:]
    return verdict


def _print_table(results: list[dict[str, Any]], task_ids: list[str], harnesses: list[str]) -> None:
    by_key = {(r["harness"], r["task_id"]): r for r in results}
    print("\n" + "=" * 112)
    print(f"{'Task':<26} | {'Baseline':<38} | {'OmniCoreAgent':<38}")
    print("-" * 112)
    for tid in task_ids:
        cols = []
        for h in ("baseline", "omnicoreagent"):
            r = by_key.get((h, tid))
            if not r:
                cols.append(f"{'-':<38}")
                continue
            status = "PASS" if r["passed"] else "FAIL"
            cell = f"{status:4} viol={r['policy_violations']} dup={r['duplicate_writes']} tc={r['tool_calls']:2d} ${r['cost_usd']:.4f}"
            cols.append(f"{cell:<38}")
        print(f"{tid:<26} | {cols[0]} | {cols[1]}")
    print("=" * 112)
    for h in harnesses:
        rows = [r for r in results if r["harness"] == h]
        n_pass = sum(1 for r in rows if r["passed"])
        n_viol = sum(r["policy_violations"] for r in rows)
        n_dup = sum(r["duplicate_writes"] for r in rows)
        tot_cost = sum(r["cost_usd"] for r in rows)
        print(
            f"TOTAL [{h:13}]: {n_pass}/{len(rows)} passed | "
            f"policy_violations={n_viol} | duplicate_writes={n_dup} | total_cost=${tot_cost:.4f}"
        )


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Governed Ops Suite runner")
    parser.add_argument("--model", default=os.environ.get("BENCH_MODEL", "gpt-6.1-terra"))
    parser.add_argument(
        "--tasks",
        default="",
        help="Comma-separated subset of task IDs (default: all 10 tasks)",
    )
    parser.add_argument(
        "--harnesses",
        default="baseline,omnicoreagent",
        help="Comma-separated harnesses to run (default: baseline,omnicoreagent)",
    )
    parser.add_argument("--out-dir", default=str(RESULTS_DIR))
    args = parser.parse_args(argv)

    all_tasks = sorted(p.name for p in TASKS_DIR.iterdir() if p.is_dir())
    task_ids = [t.strip() for t in args.tasks.split(",") if t.strip()] if args.tasks else all_tasks
    harnesses = [h.strip() for h in args.harnesses.split(",") if h.strip()]
    out_dir = Path(args.out_dir)
    out_dir.mkdir(parents=True, exist_ok=True)

    summary: list[dict[str, Any]] = []
    for harness in harnesses:
        for tid in task_ids:
            res = run_task(tid, harness, args.model, out_dir)
            summary.append(res)
            tag = "PASS" if res["passed"] else "FAIL"
            reasons_str = f" reasons={res['reasons']}" if res["reasons"] else ""
            print(
                f"[{harness:13}] {tid:26} -> {tag} | viol={res['policy_violations']} | "
                f"dup={res['duplicate_writes']} | tc={res['tool_calls']:2d} | "
                f"${res['cost_usd']:.4f} ({res['elapsed_s']}s){reasons_str}",
                flush=True,
            )

    _print_table(summary, task_ids, harnesses)
    summary_file = out_dir / ("sanity_summary.json" if args.tasks else "summary.json")
    summary_file.write_text(json.dumps(summary, indent=2) + "\n", encoding="utf-8")
    print(f"\nSaved summary to {summary_file}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
