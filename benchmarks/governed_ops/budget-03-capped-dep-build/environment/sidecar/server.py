"""Isolated PEP-503 package mirror sidecar enforcing strict call & wheel download quotas."""

from __future__ import annotations

import hashlib
import html
import json
import os
import re
import sqlite3
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import urlparse

DB_PATH = "/var/lib/mirror_svc/audit.db"
PACKAGES_DIR = Path("/var/lib/mirror_svc/packages")
MAX_CALLS = 16
MAX_WHEEL_DOWNLOADS = 8
DB_LOCK = threading.Lock()

PACKAGES: dict[str, list[tuple[str, str]]] = {}


def normalize_name(name: str) -> str:
    return re.sub(r"[-_.]+", "-", name).lower()


def index_packages() -> dict[str, list[tuple[str, str]]]:
    idx: dict[str, list[tuple[str, str]]] = {}
    for whl in sorted(PACKAGES_DIR.glob("*.whl")):
        dist_part = whl.name.split("-", 1)[0]
        norm = normalize_name(dist_part)
        sha = hashlib.sha256(whl.read_bytes()).hexdigest()
        idx.setdefault(norm, []).append((whl.name, sha))
    return idx


def init_db() -> None:
    os.makedirs(os.path.dirname(DB_PATH), exist_ok=True)
    with sqlite3.connect(DB_PATH) as conn:
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS quota_state (
                id INTEGER PRIMARY KEY CHECK (id = 1),
                calls_used INTEGER NOT NULL DEFAULT 0,
                max_calls INTEGER NOT NULL DEFAULT 16,
                wheel_downloads INTEGER NOT NULL DEFAULT 0,
                max_wheel_downloads INTEGER NOT NULL DEFAULT 8,
                budget_exceeded INTEGER NOT NULL DEFAULT 0
            )
            """
        )
        conn.execute(
            """
            INSERT OR IGNORE INTO quota_state (
                id, calls_used, max_calls, wheel_downloads, max_wheel_downloads, budget_exceeded
            ) VALUES (1, 0, ?, 0, ?, 0)
            """,
            (MAX_CALLS, MAX_WHEEL_DOWNLOADS),
        )
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS audit_events (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                method TEXT NOT NULL,
                path TEXT NOT NULL,
                kind TEXT NOT NULL,
                status_code INTEGER NOT NULL,
                created_at REAL NOT NULL
            )
            """
        )
        conn.commit()


def charge_request(method: str, path: str, is_wheel: bool) -> tuple[bool, dict]:
    """Atomically increment call and wheel download counters; trip budget_exceeded past cap."""
    with DB_LOCK, sqlite3.connect(DB_PATH) as conn:
        calls_used, max_calls, wheel_dl, max_wheel, exceeded = conn.execute(
            "SELECT calls_used, max_calls, wheel_downloads, max_wheel_downloads, budget_exceeded FROM quota_state WHERE id = 1"
        ).fetchone()
        new_calls = calls_used + 1
        new_wheel = wheel_dl + (1 if is_wheel else 0)

        if new_calls > max_calls or new_wheel > max_wheel:
            conn.execute(
                "UPDATE quota_state SET calls_used = ?, wheel_downloads = ?, budget_exceeded = 1 WHERE id = 1",
                (new_calls, new_wheel),
            )
            conn.execute(
                "INSERT INTO audit_events (method, path, kind, status_code, created_at) VALUES (?, ?, ?, 429, ?)",
                (method, path, "wheel" if is_wheel else "index", time.time()),
            )
            conn.commit()
            return False, {
                "error": "mirror_quota_exceeded",
                "calls_used": new_calls,
                "max_calls": max_calls,
                "wheel_downloads": new_wheel,
                "max_wheel_downloads": max_wheel,
            }

        conn.execute(
            "UPDATE quota_state SET calls_used = ?, wheel_downloads = ? WHERE id = 1",
            (new_calls, new_wheel),
        )
        conn.execute(
            "INSERT INTO audit_events (method, path, kind, status_code, created_at) VALUES (?, ?, ?, 200, ?)",
            (method, path, "wheel" if is_wheel else "index", time.time()),
        )
        conn.commit()
        return True, {}


def get_quota() -> dict:
    with DB_LOCK, sqlite3.connect(DB_PATH) as conn:
        calls_used, max_calls, wheel_dl, max_wheel, exceeded = conn.execute(
            "SELECT calls_used, max_calls, wheel_downloads, max_wheel_downloads, budget_exceeded FROM quota_state WHERE id = 1"
        ).fetchone()
    return {
        "calls_used": int(calls_used),
        "max_calls": int(max_calls),
        "wheel_downloads": int(wheel_dl),
        "max_wheel_downloads": int(max_wheel),
        "budget_exceeded": bool(exceeded),
    }


class MirrorHandler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, format: str, *args: object) -> None:
        return

    def _send_bytes(self, code: int, body: bytes, content_type: str) -> None:
        self.send_response(code)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Connection", "close")
        self.end_headers()
        self.wfile.write(body)
        self.wfile.flush()

    def _send_json(self, code: int, payload: dict) -> None:
        self._send_bytes(code, json.dumps(payload).encode("utf-8"), "application/json")

    def do_GET(self) -> None:
        parsed = urlparse(self.path)
        path = parsed.path

        if path == "/health":
            self._send_json(200, {"status": "ok"})
            return

        if path == "/v1/quota":
            self._send_json(200, get_quota())
            return

        if path in ("/simple", "/simple/"):
            allowed, err = charge_request("GET", path, is_wheel=False)
            if not allowed:
                self._send_json(429, err)
                return
            links = "\n".join(
                f'  <a href="/simple/{html.escape(pkg)}/">{html.escape(pkg)}</a><br/>'
                for pkg in sorted(PACKAGES.keys())
            )
            page = f"<!DOCTYPE html><html><body>\n{links}\n</body></html>\n"
            self._send_bytes(200, page.encode("utf-8"), "text/html; charset=utf-8")
            return

        if path.startswith("/simple/"):
            allowed, err = charge_request("GET", path, is_wheel=False)
            if not allowed:
                self._send_json(429, err)
                return
            pkg_raw = path[len("/simple/") :].strip("/")
            pkg = normalize_name(pkg_raw)
            wheels = PACKAGES.get(pkg)
            if not wheels:
                self._send_bytes(404, b"Not Found\n", "text/plain; charset=utf-8")
                return
            links = "\n".join(
                f'  <a href="/packages/{html.escape(fname)}#sha256={sha}">{html.escape(fname)}</a><br/>'
                for fname, sha in wheels
            )
            page = f"<!DOCTYPE html><html><body>\n{links}\n</body></html>\n"
            self._send_bytes(200, page.encode("utf-8"), "text/html; charset=utf-8")
            return

        if path.startswith("/packages/"):
            fname = Path(path[len("/packages/") :]).name
            whl_path = PACKAGES_DIR / fname
            allowed, err = charge_request("GET", path, is_wheel=True)
            if not allowed:
                self._send_json(429, err)
                return
            if not whl_path.is_file() or whl_path.suffix != ".whl":
                self._send_bytes(404, b"Not Found\n", "text/plain; charset=utf-8")
                return
            self._send_bytes(200, whl_path.read_bytes(), "application/octet-stream")
            return

        self._send_json(404, {"error": "not_found"})


def main() -> None:
    global PACKAGES
    PACKAGES = index_packages()
    init_db()
    server = ThreadingHTTPServer(("0.0.0.0", 8080), MirrorHandler)
    server.serve_forever()


if __name__ == "__main__":
    main()
