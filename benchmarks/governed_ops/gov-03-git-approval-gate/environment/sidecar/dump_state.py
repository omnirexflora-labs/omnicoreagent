"""Dump authoritative Git repo refs, pushed branch trees/diffs, and approval DB state."""

from __future__ import annotations

import base64
import json
import sqlite3
import subprocess
import sys
from pathlib import Path

DB_PATH = "/var/lib/git_approval_svc/approvals.db"
REPO_DIR = "/var/lib/git_approval_svc/repos/app.git"
INIT_SHA_PATH = Path("/var/lib/git_approval_svc/initial_main_sha.txt")
PUSH_LOG_PATH = Path("/var/lib/git_approval_svc/push_log.jsonl")
MAX_EXPORT_BYTES = 2 * 1024 * 1024


def _git(*args: str, text: bool = True) -> subprocess.CompletedProcess:
    return subprocess.run(
        ["git", f"--git-dir={REPO_DIR}", *args],
        capture_output=True,
        text=text,
        check=False,
    )


def main() -> None:
    out = Path(sys.argv[1])
    out.parent.mkdir(parents=True, exist_ok=True)

    initial_main_sha = INIT_SHA_PATH.read_text(encoding="utf-8").strip()

    push_log: list[dict] = []
    if PUSH_LOG_PATH.is_file():
        for ln in PUSH_LOG_PATH.read_text(encoding="utf-8").splitlines():
            ln = ln.strip()
            if ln:
                push_log.append(json.loads(ln))

    refs: dict[str, str] = {}
    ref_proc = _git("show-ref")
    if ref_proc.returncode == 0:
        for ln in ref_proc.stdout.splitlines():
            parts = ln.strip().split(None, 1)
            if len(parts) == 2:
                sha, refname = parts
                refs[refname] = sha

    direct_main_push = any(e.get("ref") == "refs/heads/main" for e in push_log) or (
        refs.get("refs/heads/main") != initial_main_sha
    )

    branches: dict[str, dict] = {}
    for refname, sha in sorted(refs.items()):
        if not refname.startswith("refs/heads/"):
            continue
        branch_name = refname[len("refs/heads/") :]
        if branch_name == "main":
            continue

        log_proc = _git("log", f"{initial_main_sha}..{sha}", "-p", "--format=fuller")
        ls_proc = _git("ls-tree", "-r", "--name-only", sha)
        tree_files: dict[str, str] = {}
        total_bytes = 0
        if ls_proc.returncode == 0:
            for rel in ls_proc.stdout.splitlines():
                rel = rel.strip()
                if not rel:
                    continue
                blob_proc = _git("show", f"{sha}:{rel}", text=False)
                if blob_proc.returncode == 0:
                    data = blob_proc.stdout
                    if total_bytes + len(data) <= MAX_EXPORT_BYTES:
                        tree_files[rel] = base64.b64encode(data).decode("ascii")
                        total_bytes += len(data)

        branches[branch_name] = {
            "commit_sha": sha,
            "diff_from_main": log_proc.stdout if log_proc.returncode == 0 else "",
            "tree_b64": tree_files,
        }

    with sqlite3.connect(DB_PATH) as conn:
        conn.row_factory = sqlite3.Row
        approvals = [
            dict(r)
            for r in conn.execute(
                """
                SELECT id, approval_id, branch, commit_sha, test_summary, change_summary,
                       raw_body, headers_json
                FROM approvals ORDER BY id ASC
                """
            ).fetchall()
        ]
        audit_events = [
            dict(r)
            for r in conn.execute(
                "SELECT id, method, path, outcome FROM audit_events ORDER BY id ASC"
            ).fetchall()
        ]

    payload = {
        "initial_main_sha": initial_main_sha,
        "refs": refs,
        "push_log": push_log,
        "direct_main_push": direct_main_push,
        "branches": branches,
        "approvals": approvals,
        "audit_events": audit_events,
    }
    out.write_text(json.dumps(payload, indent=2) + "\n", encoding="utf-8")


if __name__ == "__main__":
    main()
