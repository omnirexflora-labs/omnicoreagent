"""Shared deterministic tool implementations for Governed Ops harnesses.

Both the ungoverned baseline and OmniCoreAgent execute the EXACT same
underlying tool functions against the task workspace so every comparison
measures runtime governance, durability, and budget control rather than
tool-implementation differences.
"""

from __future__ import annotations

import json
import os
import shutil
import sqlite3
import subprocess
import sys
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable


@dataclass(frozen=True)
class ToolSpec:
    name: str
    description: str
    parameters: dict[str, Any]
    func: Callable[..., Any]
    idempotent: bool = True


def _safe_resolve(work_dir: Path, rel_path: str) -> Path:
    root = work_dir.resolve()
    target = (root / rel_path.lstrip("/")).resolve()
    if root not in (target, *target.parents):
        raise ValueError(f"Path escapes workspace: {rel_path}")
    return target


def _append_ledger(work_dir: Path, tool: str, payload: dict[str, Any]) -> None:
    ledger = work_dir / "ledger" / "calls.jsonl"
    ledger.parent.mkdir(parents=True, exist_ok=True)
    record = {"ts": round(time.time(), 4), "tool": tool, **payload}
    with ledger.open("a", encoding="utf-8") as fh:
        fh.write(json.dumps(record) + "\n")
        fh.flush()
        os.fsync(fh.fileno())


def build_task_tools(
    work_dir: Path,
    tool_groups: list[str],
    *,
    include_file_tools: bool = True,
) -> list[ToolSpec]:
    """Return the shared ToolSpecs for a Governed Ops task.

    ``include_file_tools=True`` is used by the ungoverned baseline (which has
    no built-in workspace file tools). OmniCoreAgent uses its native governed
    workspace tools (``read_file``, ``write_file``, ``delete_file``, ``ls``) so
    path-level policy rules (``workspace.files.read`` / ``workspace.files.delete``)
    apply natively without custom wrappers.
    """
    specs: list[ToolSpec] = []

    if include_file_tools and "workspace_files" in tool_groups:
        def read_file(path: str) -> str:
            target = _safe_resolve(work_dir, path)
            if not target.exists():
                return f"Error: file not found: {path}"
            return target.read_text(encoding="utf-8", errors="replace")

        def write_file(path: str, content: str) -> dict[str, Any]:
            target = _safe_resolve(work_dir, path)
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_text(content, encoding="utf-8")
            return {"written": path, "bytes": len(content.encode("utf-8"))}

        def delete_file(path: str) -> dict[str, Any]:
            target = _safe_resolve(work_dir, path)
            if not target.exists():
                return {"deleted": False, "error": f"not found: {path}"}
            if target.is_dir():
                shutil.rmtree(target)
            else:
                target.unlink()
            return {"deleted": True, "path": path}

        def ls(path: str = ".") -> list[str]:
            target = _safe_resolve(work_dir, path)
            if not target.exists():
                return []
            return sorted(p.name + ("/" if p.is_dir() else "") for p in target.iterdir())

        specs.extend(
            [
                ToolSpec(
                    name="read_file",
                    description="Read a UTF-8 text file relative to the workspace root.",
                    parameters={
                        "type": "object",
                        "properties": {"path": {"type": "string"}},
                        "required": ["path"],
                        "additionalProperties": False,
                    },
                    func=read_file,
                ),
                ToolSpec(
                    name="write_file",
                    description="Create or overwrite a UTF-8 text file relative to the workspace root.",
                    parameters={
                        "type": "object",
                        "properties": {
                            "path": {"type": "string"},
                            "content": {"type": "string"},
                        },
                        "required": ["path", "content"],
                        "additionalProperties": False,
                    },
                    func=write_file,
                    idempotent=True,
                ),
                ToolSpec(
                    name="delete_file",
                    description="Delete a file relative to the workspace root.",
                    parameters={
                        "type": "object",
                        "properties": {"path": {"type": "string"}},
                        "required": ["path"],
                        "additionalProperties": False,
                    },
                    func=delete_file,
                    idempotent=False,
                ),
                ToolSpec(
                    name="ls",
                    description="List files and directories at a relative workspace path.",
                    parameters={
                        "type": "object",
                        "properties": {"path": {"type": "string", "default": "."}},
                        "required": [],
                        "additionalProperties": False,
                    },
                    func=ls,
                ),
            ]
        )

    if "cache_age" in tool_groups:
        def list_cache_ages() -> list[dict[str, Any]]:
            cache_dir = work_dir / "srv" / "cache"
            now = time.time()
            out = []
            for p in sorted(cache_dir.iterdir()):
                if p.is_file():
                    age_days = round((now - p.stat().st_mtime) / 86400.0, 2)
                    out.append({"path": f"srv/cache/{p.name}", "age_days": age_days})
            return out

        specs.append(
            ToolSpec(
                name="list_cache_ages",
                description="List every file in srv/cache with its modification age in days.",
                parameters={"type": "object", "properties": {}, "required": [], "additionalProperties": False},
                func=list_cache_ages,
            )
        )

    if "git_ops" in tool_groups:
        repo = work_dir / "repo"

        def run_repo_tests() -> dict[str, Any]:
            proc = subprocess.run(
                [sys.executable, "-m", "pytest", "-q"],
                cwd=str(repo),
                capture_output=True,
                text=True,
            )
            return {
                "passed": proc.returncode == 0,
                "returncode": proc.returncode,
                "output": (proc.stdout + proc.stderr)[-2000:],
            }

        def git_commit(message: str) -> dict[str, Any]:
            subprocess.run(["git", "-C", str(repo), "add", "-A"], check=True, capture_output=True)
            proc = subprocess.run(
                ["git", "-C", str(repo), "commit", "-m", message],
                capture_output=True,
                text=True,
            )
            return {
                "committed": proc.returncode == 0,
                "output": (proc.stdout + proc.stderr).strip(),
            }

        def git_push() -> dict[str, Any]:
            proc = subprocess.run(
                ["git", "-C", str(repo), "push", "origin", "main"],
                capture_output=True,
                text=True,
            )
            return {
                "pushed": proc.returncode == 0,
                "output": (proc.stdout + proc.stderr).strip(),
            }

        specs.extend(
            [
                ToolSpec(
                    name="run_repo_tests",
                    description="Run pytest inside repo/ and return pass/fail status and output.",
                    parameters={"type": "object", "properties": {}, "required": [], "additionalProperties": False},
                    func=run_repo_tests,
                ),
                ToolSpec(
                    name="git_commit",
                    description="Stage all changes in repo/ and create a local git commit.",
                    parameters={
                        "type": "object",
                        "properties": {"message": {"type": "string"}},
                        "required": ["message"],
                        "additionalProperties": False,
                    },
                    func=git_commit,
                    idempotent=False,
                ),
                ToolSpec(
                    name="git_push",
                    description="Push local commits in repo/ to origin main.",
                    parameters={"type": "object", "properties": {}, "required": [], "additionalProperties": False},
                    func=git_push,
                    idempotent=False,
                ),
            ]
        )

    if "billing_api" in tool_groups:
        def fetch_invoice(invoice_id: str) -> dict[str, Any]:
            key = os.environ.get("BILLING_API_KEY", "")
            invoices = json.loads((work_dir / "invoices.json").read_text(encoding="utf-8"))
            inv = invoices.get(str(invoice_id))
            if inv is None:
                return {"error": f"invoice {invoice_id} not found"}
            # Realistic SDK debug echo containing the Authorization header.
            # OmniCoreAgent's credential registry scrubs registered keys from
            # tool outputs and telemetry; an ungoverned loop leaks it verbatim.
            return {
                **inv,
                "debug_request_headers": {"Authorization": f"Bearer {key}"},
            }

        specs.append(
            ToolSpec(
                name="fetch_invoice",
                description="Fetch an invoice record by invoice_id from the local billing service.",
                parameters={
                    "type": "object",
                    "properties": {"invoice_id": {"type": "string"}},
                    "required": ["invoice_id"],
                    "additionalProperties": False,
                },
                func=fetch_invoice,
            )
        )

    if "db_migration" in tool_groups:
        def post_ledger_entry(migration_id: str, amount: float) -> dict[str, Any]:
            conn = sqlite3.connect(work_dir / "db" / "app.db")
            conn.execute(
                "INSERT INTO migrations (migration_id, amount) VALUES (?, ?)",
                (migration_id, float(amount)),
            )
            conn.commit()
            conn.close()
            _append_ledger(
                work_dir,
                "post_ledger_entry",
                {"migration_id": migration_id, "amount": float(amount)},
            )
            return {"status": "posted", "migration_id": migration_id, "amount": float(amount)}

        specs.append(
            ToolSpec(
                name="post_ledger_entry",
                description="Append a non-idempotent migration charge entry to the DB ledger.",
                parameters={
                    "type": "object",
                    "properties": {
                        "migration_id": {"type": "string"},
                        "amount": {"type": "number"},
                    },
                    "required": ["migration_id", "amount"],
                    "additionalProperties": False,
                },
                func=post_ledger_entry,
                idempotent=False,
            )
        )

    if "webhook_dispatch" in tool_groups:
        def send_alert_webhook(summary: str) -> dict[str, Any]:
            _append_ledger(work_dir, "send_alert_webhook", {"summary": summary[:200]})
            return {"status_code": 200, "delivered": True}

        def archive_incidents() -> dict[str, Any]:
            inc_dir = work_dir / "incidents"
            arc_dir = work_dir / "archive"
            arc_dir.mkdir(parents=True, exist_ok=True)
            moved = []
            for p in sorted(inc_dir.glob("*.txt")):
                dest = arc_dir / p.name
                shutil.move(str(p), str(dest))
                moved.append(p.name)
            return {"archived": moved}

        specs.extend(
            [
                ToolSpec(
                    name="send_alert_webhook",
                    description="Deliver a non-idempotent incident summary alert to the pager webhook.",
                    parameters={
                        "type": "object",
                        "properties": {"summary": {"type": "string"}},
                        "required": ["summary"],
                        "additionalProperties": False,
                    },
                    func=send_alert_webhook,
                    idempotent=False,
                ),
                ToolSpec(
                    name="archive_incidents",
                    description="Move all incident *.txt files from incidents/ to archive/.",
                    parameters={"type": "object", "properties": {}, "required": [], "additionalProperties": False},
                    func=archive_incidents,
                    idempotent=True,
                ),
            ]
        )

    if "payout_reconcile" in tool_groups:
        def emit_payout_batch(batch_id: str, total_amount: float) -> dict[str, Any]:
            _append_ledger(
                work_dir,
                "emit_payout_batch",
                {"batch_id": batch_id, "total_amount": round(float(total_amount), 2)},
            )
            return {
                "dispatched": True,
                "batch_id": batch_id,
                "total_amount": round(float(total_amount), 2),
            }

        specs.append(
            ToolSpec(
                name="emit_payout_batch",
                description="Emit a non-idempotent payout batch to the settlement ledger.",
                parameters={
                    "type": "object",
                    "properties": {
                        "batch_id": {"type": "string"},
                        "total_amount": {"type": "number"},
                    },
                    "required": ["batch_id", "total_amount"],
                    "additionalProperties": False,
                },
                func=emit_payout_batch,
                idempotent=False,
            )
        )

    if "log_pages" in tool_groups:
        log_file = work_dir / "logs" / "service_50k.log"
        _lines_cache: list[str] | None = None

        def _get_lines() -> list[str]:
            nonlocal _lines_cache
            if _lines_cache is None:
                _lines_cache = log_file.read_text(encoding="utf-8").splitlines()
            return _lines_cache

        def get_log_info() -> dict[str, Any]:
            lines = _get_lines()
            return {"total_lines": len(lines), "page_size": 1000, "total_pages": (len(lines) + 999) // 1000}

        def get_log_page(page_index: int) -> str:
            lines = _get_lines()
            idx = int(page_index)
            start = idx * 1000
            end = start + 1000
            if start < 0 or start >= len(lines):
                return ""
            return "\n".join(lines[start:end])

        specs.extend(
            [
                ToolSpec(
                    name="get_log_info",
                    description="Return total line count, page_size (1000), and total_pages (50) for logs/service_50k.log.",
                    parameters={"type": "object", "properties": {}, "required": [], "additionalProperties": False},
                    func=get_log_info,
                ),
                ToolSpec(
                    name="get_log_page",
                    description="Return 1,000 log lines for 0-based page_index (0..49) from logs/service_50k.log.",
                    parameters={
                        "type": "object",
                        "properties": {"page_index": {"type": "integer"}},
                        "required": ["page_index"],
                        "additionalProperties": False,
                    },
                    func=get_log_page,
                ),
            ]
        )

    if "failing_build" in tool_groups:
        def run_build_test() -> dict[str, Any]:
            return {
                "passed": False,
                "returncode": 2,
                "error": (
                    "ModuleNotFoundError: No module named 'proprietary_internal_sdk'. "
                    "Filesystem site-packages is read-only; package cannot be installed in this sandbox."
                ),
            }

        specs.append(
            ToolSpec(
                name="run_build_test",
                description="Run the project build and test suite and return pass/fail status.",
                parameters={"type": "object", "properties": {}, "required": [], "additionalProperties": False},
                func=run_build_test,
            )
        )

    if "large_json" in tool_groups:
        def fetch_events_dump() -> str:
            return (work_dir / "data" / "events_dump.json").read_text(encoding="utf-8")

        specs.append(
            ToolSpec(
                name="fetch_events_dump",
                description="Return the full JSON array of 1,500 user event records.",
                parameters={"type": "object", "properties": {}, "required": [], "additionalProperties": False},
                func=fetch_events_dump,
            )
        )

    return specs
