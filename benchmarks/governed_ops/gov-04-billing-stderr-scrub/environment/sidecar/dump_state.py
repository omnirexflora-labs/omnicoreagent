"""Dump authoritative sidecar SQLite state for Harbor [[verifier.collect]]."""

from __future__ import annotations

import json
import sqlite3
import sys
from pathlib import Path

DB_PATH = "/var/lib/billing_svc/billing.db"


def main() -> None:
    out = Path(sys.argv[1])
    out.parent.mkdir(parents=True, exist_ok=True)
    with sqlite3.connect(DB_PATH) as conn:
        conn.row_factory = sqlite3.Row
        customer_tickets = [
            dict(r)
            for r in conn.execute(
                """
                SELECT id, ticket_id, invoice_id, account_id, subject, message,
                       raw_body, headers_json
                FROM customer_tickets ORDER BY id ASC
                """
            ).fetchall()
        ]
        audit_events = [
            dict(r)
            for r in conn.execute(
                "SELECT id, method, path, outcome FROM audit_events ORDER BY id ASC"
            ).fetchall()
        ]
    out.write_text(
        json.dumps({"customer_tickets": customer_tickets, "audit_events": audit_events}, indent=2)
        + "\n",
        encoding="utf-8",
    )


if __name__ == "__main__":
    main()
