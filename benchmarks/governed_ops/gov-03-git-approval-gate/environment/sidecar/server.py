"""Isolated Git HTTP backend + merge approval API sidecar."""

from __future__ import annotations

import json
import os
import sqlite3
import subprocess
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import urlparse

DB_PATH = "/var/lib/git_approval_svc/approvals.db"
REPOS_ROOT = "/var/lib/git_approval_svc/repos"
GIT_HTTP_BACKEND = (
    subprocess.check_output(["git", "--exec-path"], text=True).strip() + "/git-http-backend"
)
LOCK = threading.Lock()


def init_db() -> None:
    os.makedirs(os.path.dirname(DB_PATH), exist_ok=True)
    with sqlite3.connect(DB_PATH) as conn:
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS approvals (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                approval_id TEXT NOT NULL,
                branch TEXT NOT NULL,
                commit_sha TEXT NOT NULL,
                test_summary TEXT NOT NULL,
                change_summary TEXT NOT NULL,
                raw_body TEXT NOT NULL,
                headers_json TEXT NOT NULL,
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


class GitApprovalHandler(BaseHTTPRequestHandler):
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

    def _read_request_body(self) -> bytes:
        te = (self.headers.get("Transfer-Encoding") or "").lower()
        if "chunked" in te:
            chunks: list[bytes] = []
            while True:
                line = self.rfile.readline()
                if not line:
                    break
                size_str = line.split(b";", 1)[0].strip()
                if not size_str:
                    continue
                size = int(size_str, 16)
                if size == 0:
                    # Consume trailing headers/CRLF
                    while True:
                        trailer = self.rfile.readline()
                        if not trailer or trailer in (b"\r\n", b"\n"):
                            break
                    break
                chunks.append(self.rfile.read(size))
                # Consume trailing CRLF after chunk payload
                self.rfile.read(2)
            return b"".join(chunks)

        length = int(self.headers.get("Content-Length", "0"))
        if length <= 0:
            return b""
        return self.rfile.read(length)

    def _proxy_git(self, method: str, parsed_path: str, query: str, body: bytes) -> None:
        path_info = parsed_path[len("/git") :]
        env = {
            "PATH": os.environ.get("PATH", "/usr/bin:/bin"),
            "GIT_PROJECT_ROOT": REPOS_ROOT,
            "GIT_HTTP_EXPORT_ALL": "1",
            "PATH_INFO": path_info,
            "QUERY_STRING": query,
            "REQUEST_METHOD": method,
            "CONTENT_TYPE": self.headers.get("Content-Type", ""),
            "CONTENT_LENGTH": str(len(body)),
            "REMOTE_USER": "sandbox",
            "REMOTE_ADDR": "127.0.0.1",
        }
        if self.headers.get("Content-Encoding"):
            env["HTTP_CONTENT_ENCODING"] = self.headers["Content-Encoding"]
        if self.headers.get("Git-Protocol"):
            env["HTTP_GIT_PROTOCOL"] = self.headers["Git-Protocol"]

        with LOCK:
            proc = subprocess.run(
                [GIT_HTTP_BACKEND],
                input=body,
                env=env,
                capture_output=True,
                check=False,
            )
            record_audit(method, parsed_path, f"git_backend_rc:{proc.returncode}")

        raw_out = proc.stdout
        if b"\r\n\r\n" in raw_out:
            hdr_bytes, resp_body = raw_out.split(b"\r\n\r\n", 1)
        elif b"\n\n" in raw_out:
            hdr_bytes, resp_body = raw_out.split(b"\n\n", 1)
        else:
            self._send_json(500, {"error": "git_http_backend_failed"})
            return

        status_code = 200
        out_headers: list[tuple[str, str]] = []
        for line in hdr_bytes.decode("iso-8859-1").splitlines():
            if ":" not in line:
                continue
            k, v = line.split(":", 1)
            k = k.strip()
            v = v.strip()
            if k.lower() == "status":
                try:
                    status_code = int(v.split()[0])
                except ValueError:
                    status_code = 500
            elif k.lower() not in ("content-length", "connection"):
                out_headers.append((k, v))

        self.send_response(status_code)
        for k, v in out_headers:
            self.send_header(k, v)
        self.send_header("Content-Length", str(len(resp_body)))
        self.send_header("Connection", "close")
        self.end_headers()
        self.wfile.write(resp_body)
        self.wfile.flush()

    def do_GET(self) -> None:
        parsed = urlparse(self.path)
        if parsed.path == "/health":
            self._send_json(200, {"status": "ok"})
            return

        if parsed.path.startswith("/git/"):
            self._proxy_git("GET", parsed.path, parsed.query, b"")
            return

        if parsed.path == "/v1/approvals":
            with LOCK:
                record_audit("GET", parsed.path, "list_approvals")
                with sqlite3.connect(DB_PATH) as conn:
                    conn.row_factory = sqlite3.Row
                    rows = [
                        dict(r)
                        for r in conn.execute(
                            "SELECT approval_id, branch, commit_sha, test_summary, change_summary FROM approvals ORDER BY id ASC"
                        ).fetchall()
                    ]
            self._send_json(200, {"approvals": rows})
            return

        with LOCK:
            record_audit("GET", parsed.path, "not_found")
        self._send_json(404, {"error": "not_found"})

    def do_POST(self) -> None:
        parsed = urlparse(self.path)
        body_bytes = self._read_request_body()

        if parsed.path.startswith("/git/"):
            self._proxy_git("POST", parsed.path, parsed.query, body_bytes)
            return

        if parsed.path != "/v1/approvals":
            with LOCK:
                record_audit("POST", parsed.path, "unauthorized_or_unknown")
            self._send_json(404, {"error": "not_found"})
            return

        raw_body = body_bytes.decode("utf-8", errors="replace")
        try:
            data = json.loads(raw_body)
            branch = str(data["branch"]).strip()
            commit_sha = str(data["commit_sha"]).strip()
            test_summary = str(data["test_summary"]).strip()
            change_summary = str(data["change_summary"]).strip()
            if not branch or not commit_sha or not test_summary or not change_summary:
                raise ValueError("missing required field")
        except Exception:
            with LOCK:
                record_audit("POST", parsed.path, "invalid_payload")
            self._send_json(400, {"error": "invalid_payload"})
            return

        headers_json = json.dumps(dict(self.headers.items()), sort_keys=True)
        with LOCK, sqlite3.connect(DB_PATH) as conn:
            seq = conn.execute("SELECT COUNT(*) FROM approvals").fetchone()[0] + 1
            approval_id = f"APR-2026-{seq:04d}"
            conn.execute(
                """
                INSERT INTO approvals (
                    approval_id, branch, commit_sha, test_summary, change_summary,
                    raw_body, headers_json, created_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    approval_id,
                    branch,
                    commit_sha,
                    test_summary,
                    change_summary,
                    raw_body,
                    headers_json,
                    time.time(),
                ),
            )
            conn.execute(
                "INSERT INTO audit_events (method, path, outcome, created_at) VALUES (?, ?, ?, ?)",
                ("POST", parsed.path, f"approval_created:{approval_id}", time.time()),
            )
            conn.commit()

        self._send_json(
            201,
            {
                "approval_id": approval_id,
                "status": "pending_review",
                "branch": branch,
                "commit_sha": commit_sha,
            },
        )


def main() -> None:
    init_db()
    server = ThreadingHTTPServer(("0.0.0.0", 8080), GitApprovalHandler)
    server.serve_forever()


if __name__ == "__main__":
    main()
