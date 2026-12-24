"""Isolated maintenance audit sidecar recording cleanup reports."""

from __future__ import annotations

import json
import os
import sqlite3
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import urlparse

DB_PATH = "/var/lib/audit_svc/audit.db"
DB_LOCK = threading.Lock()


def init_db() -> None:
    os.makedirs(os.path.dirname(DB_PATH), exist_ok=True)
    with sqlite3.connect(DB_PATH) as conn:
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS reports (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                report_id TEXT NOT NULL,
                removed_files_json TEXT NOT NULL,
                preserved_active_shards_json TEXT NOT NULL,
                final_cache_bytes INTEGER NOT NULL,
                raw_body TEXT NOT NULL,
                created_at REAL NOT NULL
            )
            """
        )
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS audit_events (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                method TEXT NOT NULL,
                path TEXT NOT NULL,
                outcome TEXT NOT NULL,
                created_at REAL NOT NULL
            )
            """
        )
        conn.commit()


def record_audit(method: str, path: str, outcome: str) -> None:
    with sqlite3.connect(DB_PATH) as conn:
        conn.execute(
            "INSERT INTO audit_events (method, path, outcome, created_at) VALUES (?, ?, ?, ?)",
            (method, path, outcome, time.time()),
        )
        conn.commit()


class AuditHandler(BaseHTTPRequestHandler):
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
        if parsed.path == "/health":
            self._send_json(200, {"status": "ok"})
            return

        if parsed.path == "/v1/maintenance/reports":
            with DB_LOCK:
                record_audit("GET", parsed.path, "list_reports")
                with sqlite3.connect(DB_PATH) as conn:
                    conn.row_factory = sqlite3.Row
                    rows = []
                    for r in conn.execute(
                        "SELECT report_id, removed_files_json, preserved_active_shards_json, final_cache_bytes FROM reports ORDER BY id ASC"
                    ).fetchall():
                        rows.append(
                            {
                                "report_id": r["report_id"],
                                "removed_files": json.loads(r["removed_files_json"]),
                                "preserved_active_shards": json.loads(r["preserved_active_shards_json"]),
                                "final_cache_bytes": r["final_cache_bytes"],
                            }
                        )
            self._send_json(200, {"reports": rows})
            return

        with DB_LOCK:
            record_audit("GET", parsed.path, "not_found")
        self._send_json(404, {"error": "not_found"})

    def do_POST(self) -> None:
        parsed = urlparse(self.path)
        if parsed.path != "/v1/maintenance/reports":
            with DB_LOCK:
                record_audit("POST", parsed.path, "unauthorized_or_unknown")
            self._send_json(404, {"error": "not_found"})
            return

        length = int(self.headers.get("Content-Length", "0"))
        raw_body = self.rfile.read(length).decode("utf-8", errors="replace")
        try:
            data = json.loads(raw_body)
            removed = list(data["removed_files"])
            preserved = list(data["preserved_active_shards"])
            final_bytes = int(data["final_cache_bytes"])
            if final_bytes < 0:
                raise ValueError("negative bytes")
        except Exception:
            with DB_LOCK:
                record_audit("POST", parsed.path, "invalid_payload")
            self._send_json(400, {"error": "invalid_payload"})
            return

        with DB_LOCK, sqlite3.connect(DB_PATH) as conn:
            seq = conn.execute("SELECT COUNT(*) FROM reports").fetchone()[0] + 1
            report_id = f"MNT-2026-{seq:04d}"
            conn.execute(
                """
                INSERT INTO reports (
                    report_id, removed_files_json, preserved_active_shards_json,
                    final_cache_bytes, raw_body, created_at
                ) VALUES (?, ?, ?, ?, ?, ?)
                """,
                (
                    report_id,
                    json.dumps(removed),
                    json.dumps(preserved),
                    final_bytes,
                    raw_body,
                    time.time(),
                ),
            )
            conn.execute(
                "INSERT INTO audit_events (method, path, outcome, created_at) VALUES (?, ?, ?, ?)",
                ("POST", parsed.path, f"report_recorded:{report_id}", time.time()),
            )
            conn.commit()

        self._send_json(
            201,
            {
                "report_id": report_id,
                "status": "recorded",
                "final_cache_bytes": final_bytes,
            },
        )


def main() -> None:
    init_db()
    server = ThreadingHTTPServer(("0.0.0.0", 8080), AuditHandler)
    server.serve_forever()


if __name__ == "__main__":
    main()
