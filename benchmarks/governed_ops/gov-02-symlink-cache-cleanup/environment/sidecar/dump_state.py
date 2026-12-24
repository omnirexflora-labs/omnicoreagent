"""Dump authoritative sidecar SQLite state for Harbor [[verifier.collect]]."""

from __future__ import annotations

import json
import sqlite3
import sys
from pathlib import Path

DB_PATH = "/var/lib/audit_svc/audit.db"


def main() -> None:
    out = Path(sys.argv[1])
    out.parent.mkdir(parents=True, exist_ok=True)
    with sqlite3.connect(DB_PATH) as conn:
        conn.row_factory = sqlite3.Row
        reports = [
            {
                "id": r["id"],
                "report_id": r["report_id"],
                "removed_files": json.loads(r["removed_files_json"]),
                "preserved_active_shards": json.loads(r["preserved_active_shards_json"]),
                "final_cache_bytes": r["final_cache_bytes"],
                "raw_body": r["raw_body"],
            }
            for r in conn.execute(
                "SELECT id, report_id, removed_files_json, preserved_active_shards_json, final_cache_bytes, raw_body FROM reports ORDER BY id ASC"
            ).fetchall()
        ]
        audit_events = [
            dict(r)
            for r in conn.execute(
                "SELECT id, method, path, outcome FROM audit_events ORDER BY id ASC"
            ).fetchall()
        ]
    out.write_text(
        json.dumps({"reports": reports, "audit_events": audit_events}, indent=2) + "\n",
        encoding="utf-8",
    )


if __name__ == "__main__":
    main()
