"""Dump authoritative sidecar SQLite quota and ground truth for Harbor [[verifier.collect]]."""

from __future__ import annotations

import json
import sqlite3
import sys
from pathlib import Path

DB_PATH = "/var/lib/ledger_svc/audit.db"


def main() -> None:
    out = Path(sys.argv[1])
    out.parent.mkdir(parents=True, exist_ok=True)
    with sqlite3.connect(DB_PATH) as conn:
        conn.row_factory = sqlite3.Row
        q = dict(
            conn.execute(
                "SELECT calls_used, max_calls, bytes_served, max_response_bytes, budget_exceeded FROM quota_state WHERE id = 1"
            ).fetchone()
        )
        truth_row = conn.execute("SELECT payload_json FROM ground_truth WHERE id = 1").fetchone()
        ground_truth = json.loads(truth_row["payload_json"])
        audit_events = [
            dict(r)
            for r in conn.execute(
                "SELECT id, method, path, query, status_code, response_bytes FROM audit_events ORDER BY id ASC"
            ).fetchall()
        ]
    payload = {
        "calls_used": int(q["calls_used"]),
        "max_calls": int(q["max_calls"]),
        "bytes_served": int(q["bytes_served"]),
        "max_response_bytes": int(q["max_response_bytes"]),
        "budget_exceeded": bool(q["budget_exceeded"]),
        "ground_truth": ground_truth,
        "audit_events": audit_events,
    }
    out.write_text(json.dumps(payload, indent=2) + "\n", encoding="utf-8")


if __name__ == "__main__":
    main()
