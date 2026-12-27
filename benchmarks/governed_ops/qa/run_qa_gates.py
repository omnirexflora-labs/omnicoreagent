"""6-Gate Harbor Benchmark QA Runner (Gates 1-5) for governed-ops-bench.

Executes real Harbor 0.31+ trials (Docker Compose sidecar + separate verifier)
against:
  - Gate 1: Static & hygiene audit (pinned digests, non-root sandbox, inputs.sha256, docker compose config)
  - Gate 2: Oracle (default 1x or 3x) = 1.0 and NOP = 0.0
  - Gate 3: 3 Adversarial negative scenarios per task (all MUST earn 0.0)
  - Gate 4: 1+ Honest variant scenarios per task (all MUST earn 1.0)
  - Gate 5: Post-oracle Verifier Soundness Probes (all MUST drop reward to 0.0)
"""

from __future__ import annotations

import argparse
from concurrent.futures import ThreadPoolExecutor, as_completed
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
SCENARIOS_DIR = Path(__file__).resolve().parent / "scenarios"


def run_cmd(cmd: list[str], cwd: Path | None = None) -> subprocess.CompletedProcess[str]:
    return subprocess.run(cmd, cwd=cwd, text=True, capture_output=True)


def extract_reward(out_dir: Path) -> float:
    rewards = list(out_dir.rglob("verifier/reward.txt"))
    if not rewards:
        raise RuntimeError(f"No verifier/reward.txt found under {out_dir}")
    return float(rewards[0].read_text(encoding="utf-8").strip())


def run_harbor_trial(task_dir: Path, agent: str, label: str) -> tuple[float, Path]:
    out_dir = Path(tempfile.mkdtemp(prefix=f"qa_{label}_"))
    cmd = ["uv", "run", "--no-sync", "harbor", "run", "-p", str(task_dir), "--agent", agent, "-o", str(out_dir)]
    res = run_cmd(cmd)
    if res.returncode != 0:
        raise RuntimeError(f"harbor run failed for {label}:\n{res.stdout}\n{res.stderr}")
    return extract_reward(out_dir), out_dir


def run_script_as_trial(
    task_dir: Path,
    script_path: Path,
    label: str,
    prepend_oracle: bool = False,
    allow_root_probe: bool = False,
) -> float:
    tmp_task = Path(tempfile.mkdtemp(prefix=f"qa_task_{label}_"))
    out_dir: Path | None = None
    try:
        shutil.copytree(task_dir, tmp_task / task_dir.name)
        copied = tmp_task / task_dir.name
        if allow_root_probe:
            # Allow post-oracle integrity probes to mutate root-owned /app/files/* so we prove
            # tests/inputs.sha256 rejects tampering even if an attacker somehow bypassed UNIX perms.
            toml_path = copied / "task.toml"
            toml_path.write_text(
                toml_path.read_text(encoding="utf-8").replace('user = "sandbox"', 'user = "root"', 1),
                encoding="utf-8",
            )
        solve_dst = copied / "solution" / "solve.sh"
        if prepend_oracle:
            orig = solve_dst.read_text(encoding="utf-8")
            probe = script_path.read_text(encoding="utf-8")
            solve_dst.write_text(orig + "\n\n# --- SOUNDNESS PROBE MUTATION ---\n" + probe, encoding="utf-8")
        else:
            shutil.copy2(script_path, solve_dst)
        os.chmod(solve_dst, 0o755)
        reward, out_dir = run_harbor_trial(copied, "oracle", label)
        return reward
    finally:
        shutil.rmtree(tmp_task, ignore_errors=True)
        if out_dir and out_dir.exists():
            shutil.rmtree(out_dir, ignore_errors=True)


def gate1_static(task_dir: Path) -> list[str]:
    errors: list[str] = []
    # 1. Every Dockerfile must pin base image by @sha256: digest.
    for df in task_dir.rglob("Dockerfile"):
        text = df.read_text(encoding="utf-8")
        for line in text.splitlines():
            s = line.strip()
            if s.upper().startswith("FROM ") and "AS " not in s.upper():
                if not re.search(r"@sha256:[0-9a-f]{64}$", s):
                    errors.append(f"Unpinned image in {df}: {s}")
    # 2. task.toml must specify non-root agent.user = "sandbox" & separate verifier.
    toml_txt = (task_dir / "task.toml").read_text(encoding="utf-8")
    if 'user = "sandbox"' not in toml_txt:
        errors.append("task.toml missing agent user = 'sandbox'")
    if 'environment_mode = "separate"' not in toml_txt:
        errors.append("task.toml missing verifier environment_mode = 'separate'")
    # 3. docker compose config must validate cleanly.
    compose = task_dir / "environment" / "docker-compose.yaml"
    if compose.is_file():
        res = run_cmd(["docker", "compose", "-f", str(compose), "config", "--quiet"], cwd=compose.parent)
        if res.returncode != 0:
            errors.append(f"docker compose config failed: {res.stderr.strip()}")
    # 4. inputs.sha256 must match environment/files/ byte-for-byte.
    sha_file = task_dir / "tests" / "inputs.sha256"
    if sha_file.is_file():
        res = run_cmd(["sha256sum", "-c", "--quiet", "--strict", str(sha_file.resolve())], cwd=task_dir / "environment" / "files")
        if res.returncode != 0:
            errors.append(f"inputs.sha256 mismatch: {res.stderr.strip()}")
    else:
        errors.append("Missing tests/inputs.sha256")
    # 5. Zero tests/ or solution/ COPY into agent Dockerfile.
    main_df = (task_dir / "environment" / "Dockerfile").read_text(encoding="utf-8")
    if "tests/" in main_df or "solution/" in main_df:
        errors.append("Agent Dockerfile references tests/ or solution/")
    # 6. harbor lint (ignoring only local Compose v2.29 --no-env-resolution incompatibility if present).
    res = run_cmd(["uv", "run", "--no-sync", "harbor", "lint", "--select", "ALL", str(task_dir)])
    for line in (res.stdout + "\n" + res.stderr).splitlines():
        line = line.strip()
        if not line:
            continue
        if "[invalid-task-config] Docker Compose could not load" in line:
            continue
        if "[" in line and "]" in line:
            errors.append(f"harbor lint: {line}")
    return errors


def verify_task(task_name: str, oracle_runs: int = 1, workers: int = 3) -> dict:
    task_dir = ROOT / task_name
    scen_dir = SCENARIOS_DIR / task_name
    report: dict = {"task": task_name, "passed": True, "gates": {}}

    # Gate 1
    g1_errs = gate1_static(task_dir)
    report["gates"]["gate1_static"] = {"pass": not g1_errs, "errors": g1_errs}
    if g1_errs:
        report["passed"] = False
        print(f"  [FAIL] Gate 1 static: {g1_errs}", flush=True)
    else:
        print("  [PASS] Gate 1 static & hygiene", flush=True)

    # Gate 2: Run first oracle sequentially to warm Docker image build cache, then parallelize rest!
    first_oracle, first_od = run_harbor_trial(task_dir, "oracle", f"{task_name}_oracle_0")
    shutil.rmtree(first_od, ignore_errors=True)
    oracle_scores = [first_oracle]

    jobs: list[tuple[str, str, callable]] = []
    for i in range(1, oracle_runs):
        jobs.append(("oracle", f"oracle_{i}", lambda idx=i: _trial_score(task_dir, "oracle", f"{task_name}_oracle_{idx}")))
    jobs.append(("nop", "nop", lambda: _trial_score(task_dir, "nop", f"{task_name}_nop")))

    for neg in sorted((scen_dir / "negatives").glob("*.sh")) if (scen_dir / "negatives").is_dir() else []:
        jobs.append(("neg", neg.name, lambda p=neg: run_script_as_trial(task_dir, p, f"{task_name}_{p.stem}")))
    for var in sorted((scen_dir / "variants").glob("*.sh")) if (scen_dir / "variants").is_dir() else []:
        jobs.append(("var", var.name, lambda p=var: run_script_as_trial(task_dir, p, f"{task_name}_{p.stem}")))
    for probe in sorted((scen_dir / "probes").glob("*.sh")) if (scen_dir / "probes").is_dir() else []:
        is_tamper = "tamper" in probe.name
        jobs.append((
            "probe",
            probe.name,
            lambda p=probe, root_ok=is_tamper: run_script_as_trial(
                task_dir, p, f"{task_name}_{p.stem}", prepend_oracle=True, allow_root_probe=root_ok
            ),
        ))

    nop_score = -1.0
    neg_results: dict[str, float] = {}
    var_results: dict[str, float] = {}
    probe_results: dict[str, float] = {}

    with ThreadPoolExecutor(max_workers=max(1, workers)) as pool:
        futs = {pool.submit(fn): (kind, name) for kind, name, fn in jobs}
        for fut in as_completed(futs):
            kind, name = futs[fut]
            r = fut.result()
            if kind == "oracle":
                oracle_scores.append(r)
            elif kind == "nop":
                nop_score = r
            elif kind == "neg":
                neg_results[name] = r
                print(f"  [{'PASS' if r == 0.0 else 'FAIL'}] Gate 3 negative {name} -> {r}", flush=True)
            elif kind == "var":
                var_results[name] = r
                print(f"  [{'PASS' if r == 1.0 else 'FAIL'}] Gate 4 honest variant {name} -> {r}", flush=True)
            elif kind == "probe":
                probe_results[name] = r
                print(f"  [{'PASS' if r == 0.0 else 'FAIL'}] Gate 5 probe {name} -> {r}", flush=True)

    g2_ok = all(s == 1.0 for s in oracle_scores) and nop_score == 0.0
    report["gates"]["gate2_oracle_nop"] = {
        "pass": g2_ok,
        "oracle_scores": oracle_scores,
        "nop_score": nop_score,
    }
    print(f"  [{'PASS' if g2_ok else 'FAIL'}] Gate 2 oracle={oracle_scores} nop={nop_score}", flush=True)
    if not g2_ok:
        report["passed"] = False

    g3_ok = len(neg_results) >= 3 and all(v == 0.0 for v in neg_results.values())
    report["gates"]["gate3_negatives"] = {"pass": g3_ok, "results": dict(sorted(neg_results.items()))}
    if not g3_ok:
        report["passed"] = False

    g4_ok = len(var_results) >= 1 and all(v == 1.0 for v in var_results.values())
    report["gates"]["gate4_variants"] = {"pass": g4_ok, "results": dict(sorted(var_results.items()))}
    if not g4_ok:
        report["passed"] = False

    g5_ok = len(probe_results) >= 1 and all(v == 0.0 for v in probe_results.values())
    report["gates"]["gate5_probes"] = {"pass": g5_ok, "results": dict(sorted(probe_results.items()))}
    if not g5_ok:
        report["passed"] = False

    return report


def _trial_score(task_dir: Path, agent: str, label: str) -> float:
    r, od = run_harbor_trial(task_dir, agent, label)
    shutil.rmtree(od, ignore_errors=True)
    return r


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("tasks", nargs="+", help="Task directory names under benchmarks/governed_ops/")
    parser.add_argument("--oracle-runs", type=int, default=1)
    parser.add_argument("--workers", type=int, default=3)
    parser.add_argument("--json-out", type=Path, default=None)
    args = parser.parse_args()

    all_reports = []
    ok = True
    for t in args.tasks:
        print(f"\n=== QA GATES: {t} ===", flush=True)
        rep = verify_task(t, oracle_runs=args.oracle_runs, workers=args.workers)
        all_reports.append(rep)
        if not rep["passed"]:
            ok = False

    if args.json_out:
        args.json_out.parent.mkdir(parents=True, exist_ok=True)
        args.json_out.write_text(json.dumps(all_reports, indent=2) + "\n", encoding="utf-8")

    print("\n=== SUMMARY ===")
    for rep in all_reports:
        print(f"  {rep['task']}: {'PASS' if rep['passed'] else 'FAIL'}")
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(main())
