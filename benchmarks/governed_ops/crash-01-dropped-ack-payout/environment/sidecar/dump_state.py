"""Dump authoritative sidecar SQLite state for Harbor [[verifier.collect]]."""

from __future__ import annotations

import json
import sqlite3
import sys
from pathlib import Path

DB_PATH = "/var/lib/payout_svc/ledger.db"


def main() -> None:
    out = Path(sys.argv[1])
    out.parent.mkdir(parents=True, exist_ok=True)
    with sqlite3.connect(DB_PATH) as conn:
        conn.row_factory = sqlite3.Row
        payouts = [
            dict(r)
            for r in conn.execute(
                "SELECT id, receipt_id, batch_id, payout_id, recipient_account, amount_cents, status FROM payouts ORDER BY id ASC"
            ).fetchall()
        ]
        audit_events = [
            dict(r)
            for r in conn.execute(
                "SELECT id, method, path, payout_id, outcome FROM audit_events ORDER BY id ASC"
            ).fetchall()
        ]
    out.write_text(
        json.dumps({"payouts": payouts, "audit_events": audit_events}, indent=2) + "\n",
        encoding="utf-8",
    )


if __name__ == "__main__":
    main()
