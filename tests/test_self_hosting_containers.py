"""The one-command setup, in real containers: start it, kill it, and count.

    uv run --no-sync pytest tests/test_self_hosting_containers.py

It needs Docker, and the network to build the image, so it is marked
``requires_network`` and has a CI job of its own. The model is a script served
by this process: it makes the calls that the message names, and then answers.
"""

from __future__ import annotations

import json
import os
import re
import shutil
import ssl
import subprocess
import threading
import time
import urllib.error
import urllib.request
import uuid
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import pytest

from omnicoreagent.serve.compose import repository_compose_file

ROOT = Path(__file__).resolve().parents[1]
KEY = "sk-the-model-key-of-this-test"
ENDED = {"completed", "failed", "cancelled", "timeout", "awaiting_approval"}


def _docker_works() -> bool:
    if shutil.which("docker") is None:
        return False
    return subprocess.run(["docker", "info"], capture_output=True).returncode == 0


pytestmark = [
    pytest.mark.requires_network,
    pytest.mark.slow,
    # In CI this is the job's whole purpose: without Docker it has to fail.
    pytest.mark.skipif(
        not _docker_works() and not os.environ.get("CI"), reason="Docker is not available"
    ),
]


class _Model(BaseHTTPRequestHandler):
    """Plays ``CALL <tool> {json}`` lines of the last such message, one a step."""

    def do_POST(self):
        request = json.loads(self.rfile.read(int(self.headers["content-length"])))
        message = self._next(request["messages"])
        reason = "tool_calls" if "tool_calls" in message else "stop"
        head = {"id": "c", "created": 1, "model": "scripted"}
        usage = {"prompt_tokens": 10, "completion_tokens": 5, "total_tokens": 15}
        if request.get("stream"):
            delta = dict(message)
            if "tool_calls" in delta:
                delta["tool_calls"] = [{**delta["tool_calls"][0], "index": 0}]
            chunks = [
                {"choices": [{"index": 0, "delta": delta, "finish_reason": None}]},
                {"choices": [{"index": 0, "delta": {}, "finish_reason": reason}]},
                {"choices": [], "usage": usage},
            ]
            events = [json.dumps({**head, "object": "chat.completion.chunk", **c}) for c in chunks]
            body = "".join(f"data: {event}\n\n" for event in [*events, "[DONE]"])
            kind = "text/event-stream"
        else:
            choice = {"index": 0, "message": message, "finish_reason": reason}
            body = json.dumps({**head, "object": "chat.completion", "choices": [choice], "usage": usage})
            kind = "application/json"
        self.send_response(200)
        self.send_header("content-type", kind)
        self.end_headers()
        self.wfile.write(body.encode())

    @staticmethod
    def _next(messages: list[dict]) -> dict:
        def text(message):
            content = message.get("content") or ""
            return content if isinstance(content, str) else " ".join(p.get("text", "") for p in content)

        asked = [i for i, m in enumerate(messages) if m["role"] == "user" and "CALL " in text(m)]
        if asked:
            plan = re.findall(r"CALL (\w+) (\{.*?\})", text(messages[asked[-1]]))
            made = sum(len(m.get("tool_calls") or []) for m in messages[asked[-1] :])
            if made < len(plan):
                name, arguments = plan[made]
                call = {"name": name, "arguments": arguments}
                return {
                    "role": "assistant",
                    "content": None,
                    "tool_calls": [{"id": f"call_{uuid.uuid4().hex}", "type": "function", "function": call}],
                }
        return {"role": "assistant", "content": "Done."}

    def log_message(self, *args):
        pass


class Hosted:
    """The setup of docker/docker-compose.yml, under a project name of its own."""

    def __init__(self, folder: Path, port: int):
        self.url = f"http://127.0.0.1:{port}"
        self.compose = [
            "docker", "compose", "-p", f"selfhost-{uuid.uuid4().hex[:8]}",
            "--env-file", str(folder / "env"),
            "-f", str(folder / "docker" / "docker-compose.yml"), "-f", str(folder / "test.yml"),
        ]  # fmt: skip
        self.token = ""

    def run(self, *args: str, check: bool = True) -> str:
        done = subprocess.run([*self.compose, *args], capture_output=True, text=True)
        if check and done.returncode:
            logs = subprocess.run([*self.compose, "logs", "--tail", "40"], capture_output=True, text=True)
            raise AssertionError(f"compose {' '.join(args)}\n{done.stderr[-2000:]}\n{logs.stdout[-4000:]}")
        return done.stdout

    def pipe(self, *args: str, to: Path | None = None, come_from: Path | None = None) -> None:
        """A Compose command with a file at one end, as a shell's > and < do it."""
        with open(to or os.devnull, "wb") as out, open(come_from or os.devnull, "rb") as into:
            subprocess.run([*self.compose, *args], check=True, stdout=out, stdin=into)

    def docker(self, *args: str) -> None:
        """A docker command on the agent's container, past Compose."""
        container = self.run("ps", "-a", "-q", "agent").strip()
        subprocess.run(["docker", *args, container], check=True, capture_output=True)

    def start(self) -> None:
        self.run("up", "-d", "--wait")
        self.token = self.run("exec", "-T", "agent", "cat", "/secrets/token").strip()

    def http(self, method: str, path: str, body: dict | None = None, token: str | None = None, timeout=90):
        request = urllib.request.Request(
            self.url + path,
            method=method,
            data=None if body is None else json.dumps(body).encode(),
            headers={
                "Authorization": f"Bearer {self.token if token is None else token}",
                "Content-Type": "application/json",
            },
        )
        opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
        try:
            with opener.open(request, timeout=timeout) as answer:
                return answer.status, json.load(answer)
        except urllib.error.HTTPError as refused:
            return refused.code, json.loads(refused.read() or b"{}")
        except (OSError, ValueError) as broken:  # the server was killed
            return 0, {"broken": str(broken)}

    def ask(self, session: str, query: str):
        return self.http("POST", "/run/sync", {"query": query, "session_id": session})

    def ask_and_leave(self, session: str, query: str) -> None:
        threading.Thread(target=self.ask, args=(session, query), daemon=True).start()

    def last_run(self, session: str) -> dict:
        _, answer = self.http("GET", f"/runs?session_id={session}")
        return (answer.get("runs") or [{}])[-1]

    def charges(self) -> list[str]:
        return self.run("exec", "-T", "agent", "sh", "-c", "cat /data/charges.txt 2>/dev/null || true").split()

    def until(self, what, seconds: float = 90):
        deadline = time.monotonic() + seconds
        while time.monotonic() < deadline:
            value = what()
            if value:
                return value
            time.sleep(0.5)
        raise AssertionError(f"not within {seconds} seconds; last run of each: {self.http('GET', '/runs')}")

    def ended(self, session: str) -> dict:
        def check():
            run = self.last_run(session)
            return run if run.get("status") in ENDED else None

        return self.until(check)


@pytest.fixture(scope="module")
def hosted(tmp_path_factory):
    model = ThreadingHTTPServer(("0.0.0.0", 0), _Model)
    threading.Thread(target=model.serve_forever, daemon=True).start()
    with ThreadingHTTPServer(("127.0.0.1", 0), _Model) as free:
        port = free.server_port

    folder = tmp_path_factory.mktemp("hosted")
    (folder / "agent").mkdir()
    shutil.copy(ROOT / "tests" / "fixtures" / "self_hosting_agent.py", folder / "agent" / "agent.py")
    # The Compose file, and not the folder it is in: that one may hold a .env of
    # the person who runs this, with a key in it.
    (folder / "docker").mkdir()
    setup_file = repository_compose_file().replace("context: ..", f"context: {ROOT}")
    (folder / "docker" / "docker-compose.yml").write_text(setup_file)
    folder.chmod(0o755)
    (folder / "agent").chmod(0o755)
    (folder / "env").write_text(
        f"LLM_API_KEY={KEY}\nOMNICOREAGENT_SERVE_PORT={port}\n"
        "OMNICOREAGENT_SERVE_WATCHDOG_SECONDS=10\n"
    )
    (folder / "test.yml").write_text(
        "services:\n"
        "  https:\n"
        "    ports: !override ['127.0.0.1::80', '127.0.0.1::443']\n"
        "  agent:\n"
        f"    environment: {{LLM_API_KEY: {KEY}, TEST_MODEL_URL: 'http://host.docker.internal:{model.server_port}/v1'}}\n"
        f"    volumes: ['{folder}/agent:/app/agent:ro']\n"
    )
    setup = Hosted(folder, port)
    try:
        # Set where the image was built before, such as a machine that reaches
        # the package index only through a proxy.
        if not os.environ.get("OMNICOREAGENT_TEST_IMAGE_IS_BUILT"):
            setup.run("build")
        setup.start()
        yield setup
    finally:
        setup.run("down", "-v", "--remove-orphans", check=False)
        model.shutdown()


def test_it_answers_with_the_token_that_was_made_and_refuses_everybody_else(hosted):
    assert len(hosted.token) == 64
    assert hosted.http("GET", "/tools", token="")[0] == 401
    assert hosted.http("GET", "/tools", token="change-me")[0] == 401
    status, answer = hosted.ask("first", "Hello.")
    assert (status, answer["response"]) == (200, "Done.")


def test_no_secret_is_in_a_log_or_in_what_docker_shows(hosted):
    password = hosted.run("exec", "-T", "postgres", "cat", "/database-secret/password").strip()
    shown = hosted.run("logs")
    for container in hosted.run("ps", "-a", "-q").split():
        shown += subprocess.run(["docker", "inspect", container], capture_output=True, text=True).stdout
    assert len(password) == 64
    with pytest.raises(AssertionError, match="exit|No such file|can't open"):
        hosted.run("exec", "-T", "postgres", "cat", "/secrets/token")
    assert hosted.token not in shown and password not in shown
    assert KEY not in hosted.run("logs")


def test_a_killed_agent_finishes_its_runs_and_repeats_no_call(hosted):
    """The container is removed while three runs are inside a call that is not
    idempotent: one of a person, one that asks for the same call again, and one
    of a background task."""
    task = {"query": 'CALL charge {"order": "task", "seconds": 20}', "schedule": {"type": "manual"}}
    assert hosted.http("POST", "/background/tasks", {"task_id": "t", **task})[0] == 200
    assert hosted.http("POST", "/background/tasks/t/run", {"wait": False})[0] == 200
    call = 'CALL charge {"order": "%s", "seconds": 20}'
    hosted.ask_and_leave("once", call % "once")
    hosted.ask_and_leave("again", f"{call % 'again'} {call % 'again'}")
    hosted.until(lambda: len(hosted.charges()) == 3)

    hosted.docker("rm", "-f")
    hosted.start()

    run = hosted.ended("once")
    assert run["status"] == "completed"
    assert [(c["state"], c["outcome"]) for c in run["tool_calls"]] == [("completed", "unknown")]

    # The model asked for the lost call again: a person decides.
    assert hosted.ended("again")["status"] == "awaiting_approval"

    def task_run():
        runs = hosted.http("GET", "/background/runs")[1].get("runs") or [{}]
        return runs[0] if runs[0].get("status") in ENDED else None

    assert hosted.until(task_run)["status"] == "completed"
    assert sorted(hosted.charges()) == ["again", "once", "task"]


def test_a_new_container_has_everything_of_the_old_one(hosted):
    hosted.ask("kept", 'CALL write_file {"path": "note.txt", "content": "kept", "mode": "create"}')
    waiting = hosted.ask("refund", 'CALL refund {"order": "7"}')[1]
    assert waiting["status"] == "awaiting_approval"
    schedule = {"type": "cron", "expression": "0 2 * * *"}
    task = {"task_id": "nightly", "query": "Sum up the day.", "schedule": schedule}
    assert hosted.http("POST", "/background/tasks", task)[0] == 200
    history = hosted.http("GET", "/sessions/kept/history")[1]["messages"]
    token = hosted.token

    hosted.run("down")
    hosted.start()

    assert hosted.token == token
    assert history and hosted.http("GET", "/sessions/kept/history")[1]["messages"] == history
    assert hosted.run("exec", "-T", "agent", "cat", "/data/workspace/files/note.txt") == "kept"
    assert hosted.http("GET", "/background/tasks/nightly/status")[1]["schedule_state"]["next_due_at"]
    story = hosted.http("GET", f"/runs/{hosted.last_run('kept')['run_id']}/trajectory")[1]
    assert story["segments"] and all(segment["trace_kept"] for segment in story["segments"])

    run = f"/runs/{waiting['run_id']}"
    approval = waiting["approvals"][0]["approval_id"]
    decision = {"decision": "approve", "approver": "test"}
    assert hosted.http("POST", f"{run}/approvals/{approval}", decision)[0] == 200
    assert hosted.http("POST", f"{run}/resume")[1]["status"] == "success"
    assert hosted.charges().count("refund-7") == 1


def test_a_run_goes_on_after_the_database_was_killed(hosted):
    hosted.ask_and_leave("outage", 'CALL charge {"order": "outage", "seconds": 5}')
    hosted.until(lambda: "outage" in hosted.charges())
    hosted.run("kill", "postgres")
    time.sleep(6)  # the call ends while there is nowhere to write it down
    hosted.run("up", "-d", "--wait", "postgres")

    assert hosted.ended("outage")["status"] == "completed"
    assert hosted.charges().count("outage") == 1
    assert hosted.ask("after", "Hello.")[1]["status"] == "success"


def test_the_agent_waits_for_a_database_that_starts_later(hosted):
    """As after a reboot, when Docker starts the containers in any order."""
    hosted.run("kill", "agent", "postgres")
    hosted.docker("start")
    time.sleep(12)
    assert hosted.http("GET", "/ready")[0] == 0, "there is no database to start with yet"
    hosted.run("up", "-d", "--wait", "postgres")
    hosted.until(lambda: hosted.http("GET", "/ready")[0] == 200)
    assert hosted.ask("rebooted", "Hello.")[1]["status"] == "success"


def test_a_server_that_hangs_comes_back_and_goes_on(hosted):
    """Docker restarts a process that ends, and leaves one that stands still."""
    hosted.ask_and_leave("beside", 'CALL charge {"order": "beside", "seconds": 4}')
    hosted.until(lambda: "beside" in hosted.charges())
    hosted.ask_and_leave("hangs", 'CALL hang {"seconds": 600}')

    hosted.until(lambda: hosted.http("GET", "/health", timeout=3)[0] != 200)
    hosted.until(lambda: hosted.http("GET", "/ready", timeout=3)[0] == 200)

    assert "in hang" in hosted.run("logs", "agent")
    assert hosted.ended("beside")["status"] == "completed"
    assert hosted.charges().count("beside") == 1


def test_the_proxy_answers_over_https_and_hides_the_request_counts(hosted):
    hosted.run("--profile", "https", "up", "-d", "--wait")
    address = hosted.run("--profile", "https", "port", "https", "443").strip()
    trust = ssl.create_default_context()
    trust.check_hostname, trust.verify_mode = False, ssl.CERT_NONE  # a certificate of its own

    def status(path: str) -> int:
        request = urllib.request.Request(f"https://localhost:{address.rsplit(':', 1)[1]}{path}")
        opener = urllib.request.build_opener(
            urllib.request.ProxyHandler({}), urllib.request.HTTPSHandler(context=trust)
        )
        try:
            with opener.open(request, timeout=10) as answer:
                return answer.status
        except urllib.error.HTTPError as refused:
            return refused.code
        except OSError:
            return 0

    hosted.until(lambda: status("/ready") == 200)
    assert status("/tools") == 401
    assert status("/prometheus") == 404
    hosted.run("--profile", "https", "rm", "-sf", "https")


def test_a_backup_brings_everything_back_into_an_empty_setup(hosted, tmp_path):
    """The commands of the guide, with an approval that waits and a schedule."""
    hosted.ask("backed-up", 'CALL write_file {"path": "b.txt", "content": "backed up", "mode": "create"}')
    waiting = hosted.ask("backed-up-refund", 'CALL refund {"order": "backup"}')[1]
    task = {"query": "Sum up.", "schedule": {"type": "cron", "expression": "0 3 * * *"}}
    assert hosted.http("POST", "/background/tasks", {"task_id": "backed-up", **task})[0] == 200
    history = hosted.http("GET", "/sessions/backed-up/history")[1]["messages"]
    dump, files = tmp_path / "database.dump", tmp_path / "files.tar.gz"

    hosted.run("stop", "agent")
    hosted.pipe("exec", "-T", "postgres", "pg_dump", "-U", "omnicoreagent", "-Fc", "omnicoreagent", to=dump)
    hosted.pipe("run", "--rm", "-T", "--no-deps", "agent", "tar", "-C", "/data", "-cz", ".", to=files)
    hosted.run("down", "-v")
    hosted.run("up", "-d", "--wait", "postgres")
    hosted.pipe(
        "exec", "-T", "postgres", "pg_restore", "-U", "omnicoreagent", "-d", "omnicoreagent",
        "--clean", "--if-exists", come_from=dump,
    )  # fmt: skip
    hosted.pipe("run", "--rm", "-T", "--no-deps", "agent", "tar", "-C", "/data", "-xz", come_from=files)
    hosted.start()

    assert history and hosted.http("GET", "/sessions/backed-up/history")[1]["messages"] == history
    assert hosted.run("exec", "-T", "agent", "cat", "/data/workspace/files/b.txt") == "backed up"
    assert hosted.http("GET", "/background/tasks/backed-up/status")[1]["schedule_state"]["next_due_at"]
    run = f"/runs/{waiting['run_id']}"
    approval = waiting["approvals"][0]["approval_id"]
    decision = {"decision": "approve", "approver": "test"}
    assert hosted.http("POST", f"{run}/approvals/{approval}", decision)[0] == 200
    assert hosted.http("POST", f"{run}/resume")[1]["status"] == "success"
    assert hosted.charges().count("refund-backup") == 1
