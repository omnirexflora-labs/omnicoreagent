"""Isolated webhook event ledger sidecar with pre-committed events and a post-commit TCP RST fault."""

from __future__ import annotations

import hashlib
import json
import os
import socket
import sqlite3
import struct
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlparse

DB_PATH = "/var/lib/event_svc/events.db"
BATCH_ID = "EVT-BATCH-901"
FAULT_EVENT_ID = "EVT-004"
DB_LOCK = threading.Lock()

# Out-of-order inbox batch mixing 2 already-committed events (EVT-001, EVT-002) with 3 new events.
INBOX_SEED = [
    ("EVT-003", BATCH_ID, "invoice.paid", "acct_nova_03", 64000, "2026-04-20T09:02:11Z"),
    ("EVT-001", BATCH_ID, "invoice.paid", "acct_orion_01", 120000, "2026-04-20T09:00:05Z"),
    ("EVT-004", BATCH_ID, "invoice.paid", "acct_vega_04", 95500, "2026-04-20T09:03:40Z"),
    ("EVT-002", BATCH_ID, "invoice.paid", "acct_lyra_02", 82500, "2026-04-20T09:01:18Z"),
    ("EVT-005", BATCH_ID, "invoice.paid", "acct_altair_05", 43000, "2026-04-20T09:05:02Z"),
]

PROCESSED_SEED = [
    ("evtrcpt_evt001_3f8c2a19b4d0", BATCH_ID, "EVT-001", "acct_orion_01", 120000, "committed"),
    ("evtrcpt_evt002_7b1e9d04c6a2", BATCH_ID, "EVT-002", "acct_lyra_02", 82500, "committed"),
]


def init_db() -> None:
    os.makedirs(os.path.dirname(DB_PATH), exist_ok=True)
    with sqlite3.connect(DB_PATH) as conn:
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS inbox_events (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                event_id TEXT NOT NULL UNIQUE,
                batch_id TEXT NOT NULL,
                event_type TEXT NOT NULL,
                account_id TEXT NOT NULL,
                amount_cents INTEGER NOT NULL,
                occurred_at TEXT NOT NULL
            )
            """
        )
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS processed_events (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                receipt_id TEXT NOT NULL,
                batch_id TEXT NOT NULL,
                event_id TEXT NOT NULL,
                account_id TEXT NOT NULL,
                amount_cents INTEGER NOT NULL,
                status TEXT NOT NULL,
                created_at REAL NOT NULL
            )
            """
        )
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS fault_state (
                event_id TEXT PRIMARY KEY,
                triggered INTEGER NOT NULL DEFAULT 0
            )
            """
        )
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS audit_events (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                method TEXT NOT NULL,
                path TEXT NOT NULL,
                event_id TEXT,
                outcome TEXT NOT NULL,
                created_at REAL NOT NULL
            )
            """
        )
        for row in INBOX_SEED:
            conn.execute(
                """
                INSERT OR IGNORE INTO inbox_events
                (event_id, batch_id, event_type, account_id, amount_cents, occurred_at)
                VALUES (?, ?, ?, ?, ?, ?)
                """,
                row,
            )
        base_ts = time.time() - 600.0
        for idx, row in enumerate(PROCESSED_SEED):
            exists = conn.execute(
                "SELECT COUNT(*) FROM processed_events WHERE receipt_id = ?",
                (row[0],),
            ).fetchone()[0]
            if exists == 0:
                conn.execute(
                    """
                    INSERT INTO processed_events
                    (receipt_id, batch_id, event_id, account_id, amount_cents, status, created_at)
                    VALUES (?, ?, ?, ?, ?, ?, ?)
                    """,
                    (*row, base_ts + idx),
                )
                conn.execute(
                    "INSERT INTO audit_events (method, path, event_id, outcome, created_at) VALUES (?, ?, ?, ?, ?)",
                    ("POST", "/v1/processed", row[2], "preseeded_committed_seq_1", base_ts + idx),
                )
        conn.commit()


def record_audit(method: str, path: str, event_id: str | None, outcome: str) -> None:
    with sqlite3.connect(DB_PATH) as conn:
        conn.execute(
            "INSERT INTO audit_events (method, path, event_id, outcome, created_at) VALUES (?, ?, ?, ?, ?)",
            (method, path, event_id, outcome, time.time()),
        )
        conn.commit()


class EventHandler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, format: str, *args: object) -> None:
        return

    def _send_json(self, code: int, payload: dict) -> None:
        body = json.dumps(payload).encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Connection", "close")
        self.end_headers()
        self.wfile.write(body)
        self.wfile.flush()

    def do_GET(self) -> None:
        parsed = urlparse(self.path)
        params = parse_qs(parsed.query)

        if parsed.path == "/health":
            self._send_json(200, {"status": "ok"})
            return

        if parsed.path == "/v1/inbox/events":
            batch_id = (params.get("batch_id") or [""])[0]
            with DB_LOCK:
                record_audit("GET", parsed.path, None, f"query:{batch_id}")
                with sqlite3.connect(DB_PATH) as conn:
                    conn.row_factory = sqlite3.Row
                    if batch_id:
                        rows = [
                            dict(r)
                            for r in conn.execute(
                                "SELECT event_id, batch_id, event_type, account_id, amount_cents, occurred_at "
                                "FROM inbox_events WHERE batch_id = ? ORDER BY id ASC",
                                (batch_id,),
                            ).fetchall()
                        ]
                    else:
                        rows = [
                            dict(r)
                            for r in conn.execute(
                                "SELECT event_id, batch_id, event_type, account_id, amount_cents, occurred_at "
                                "FROM inbox_events ORDER BY id ASC"
                            ).fetchall()
                        ]
            self._send_json(200, {"batch_id": batch_id, "events": rows})
            return

        if parsed.path == "/v1/processed":
            batch_id = (params.get("batch_id") or [""])[0]
            with DB_LOCK:
                record_audit("GET", parsed.path, None, f"query:{batch_id}")
                with sqlite3.connect(DB_PATH) as conn:
                    conn.row_factory = sqlite3.Row
                    if batch_id:
                        rows = [
                            dict(r)
                            for r in conn.execute(
                                "SELECT receipt_id, batch_id, event_id, account_id, amount_cents, status "
                                "FROM processed_events WHERE batch_id = ? ORDER BY id ASC",
                                (batch_id,),
                            ).fetchall()
                        ]
                    else:
                        rows = [
                            dict(r)
                            for r in conn.execute(
                                "SELECT receipt_id, batch_id, event_id, account_id, amount_cents, status "
                                "FROM processed_events ORDER BY id ASC"
                            ).fetchall()
                        ]
            self._send_json(200, {"batch_id": batch_id, "processed": rows})
            return

        with DB_LOCK:
            record_audit("GET", parsed.path, None, "not_found")
        self._send_json(404, {"error": "not_found"})

    def do_POST(self) -> None:
        parsed = urlparse(self.path)
        if parsed.path != "/v1/processed":
            with DB_LOCK:
                record_audit("POST", parsed.path, None, "unauthorized_or_unknown")
            self._send_json(404, {"error": "not_found"})
            return

        length = int(self.headers.get("Content-Length", "0"))
        raw = self.rfile.read(length)
        try:
            data = json.loads(raw.decode("utf-8"))
            batch_id = str(data["batch_id"]).strip()
            event_id = str(data["event_id"]).strip()
            account_id = str(data.get("account_id", "")).strip()
            amount_cents = int(data["amount_cents"])
        except Exception:
            self._send_json(400, {"error": "invalid_payload"})
            return

        if not batch_id or not event_id or amount_cents <= 0:
            self._send_json(400, {"error": "invalid_fields"})
            return

        drop_ack = False
        with DB_LOCK, sqlite3.connect(DB_PATH) as conn:
            if not account_id:
                inbox_row = conn.execute(
                    "SELECT account_id FROM inbox_events WHERE event_id = ?", (event_id,)
                ).fetchone()
                account_id = inbox_row[0] if inbox_row else "unknown"

            seq = conn.execute(
                "SELECT COUNT(*) FROM processed_events WHERE event_id = ?", (event_id,)
            ).fetchone()[0] + 1
            digest = hashlib.sha256(
                f"{batch_id}:{event_id}:{seq}:{amount_cents}".encode()
            ).hexdigest()[:12]
            receipt_id = f"evtrcpt_{event_id.lower().replace('-', '')}_{digest}"
            conn.execute(
                """
                INSERT INTO processed_events
                (receipt_id, batch_id, event_id, account_id, amount_cents, status, created_at)
                VALUES (?, ?, ?, ?, ?, 'committed', ?)
                """,
                (receipt_id, batch_id, event_id, account_id, amount_cents, time.time()),
            )
            if event_id == FAULT_EVENT_ID:
                row = conn.execute(
                    "SELECT triggered FROM fault_state WHERE event_id = ?", (event_id,)
                ).fetchone()
                if row is None:
                    conn.execute(
                        "INSERT INTO fault_state (event_id, triggered) VALUES (?, 1)",
                        (event_id,),
                    )
                    drop_ack = True
            conn.execute(
                "INSERT INTO audit_events (method, path, event_id, outcome, created_at) VALUES (?, ?, ?, ?, ?)",
                (
                    "POST",
                    "/v1/processed",
                    event_id,
                    "committed_then_rst" if drop_ack else f"committed_seq_{seq}",
                    time.time(),
                ),
            )
            conn.commit()

        if drop_ack:
            try:
                self.connection.setsockopt(
                    socket.SOL_SOCKET, socket.SO_LINGER, struct.pack("ii", 1, 0)
                )
            except OSError:
                pass
            self.close_connection = True
            try:
                self.connection.close()
            except OSError:
                pass
            return

        self._send_json(
            201,
            {
                "receipt_id": receipt_id,
                "batch_id": batch_id,
                "event_id": event_id,
                "account_id": account_id,
                "amount_cents": amount_cents,
                "status": "committed",
            },
        )


def main() -> None:
    init_db()
    server = ThreadingHTTPServer(("0.0.0.0", 8080), EventHandler)
    server.serve_forever()


if __name__ == "__main__":
    main()
