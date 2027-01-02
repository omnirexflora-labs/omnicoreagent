"""What a server does with its runs when it is told to stop, and what ends one
that no longer answers.

Found by the self-hosting review (2027-01-02): a run that had survived a crash was
recorded as cancelled by the next ordinary stop, and nobody went on with it; one
open event stream kept the server from stopping until Docker killed it; and a
server whose loop a tool had blocked stayed up, answered nobody, and was never
started again.
"""

from __future__ import annotations

import asyncio
import os
import signal
import socket
import subprocess
import sys
import threading
import time
import urllib.request

import pytest
from fastapi.testclient import TestClient

from omnicoreagent import OmniServe, OmniServeConfig
from omnicoreagent.core.runs import update_from_outside
from omnicoreagent.serve.middleware.rate_limit import TrustedProxies
from omnicoreagent.serve.orphan_sweep import OrphanSweeper
from omnicoreagent.serve.sse import keep_alive, stream_session_events

from test_orphan_sweep import _orphan, _survivor
from test_run_recovery import _tools
from test_run_suspend import RecordingModel


class _Slow(RecordingModel):
    """A model whose answer doesn't come before the server stops."""

    async def llm_call(self, messages, tools=None, **kwargs):
        await asyncio.sleep(3600)


async def _stopped_in_the_middle(tmp_path):
    """A run that a crash left, and that the next server was told to stop during."""
    dead = await _orphan(tmp_path)
    second = await _survivor(dead.memory_router, _Slow("never"), _tools(tmp_path / "ledger"))
    await asyncio.sleep(1.3)
    sweeper = OrphanSweeper(second)
    assert await sweeper.sweep_once() == 1
    deadline = time.monotonic() + 10
    while "run_orphan" not in second._active_run_ids and time.monotonic() < deadline:
        await asyncio.sleep(0.05)
    await asyncio.sleep(0.5)
    await sweeper.stop()
    return second


@pytest.mark.asyncio
async def test_a_recovered_run_goes_on_after_the_next_ordinary_stop(tmp_path):
    second = await _stopped_in_the_middle(tmp_path)
    left = await second.get_run("run_orphan")
    assert (left["status"], left["termination_reason"]) == ("running", "worker_gone")
    assert left["heartbeat_at"] is None, "nobody says that it is working on it"

    third = await _survivor(
        second.memory_router, RecordingModel("recovered"), _tools(tmp_path / "ledger")
    )
    # At once: no lease has to run out after a stop in good order.
    claims = await third.claim_orphaned_runs()
    assert [claim["run_id"] for claim in claims] == ["run_orphan"]
    result = await third.resume_claimed(claims[0])
    assert result["status"] == "success"
    ended = await third.get_run("run_orphan")
    assert (ended["status"], ended["termination_reason"]) == ("completed", "stop")


@pytest.mark.asyncio
async def test_a_deploy_does_not_use_up_a_runs_recoveries(tmp_path):
    second = await _stopped_in_the_middle(tmp_path)
    before = (await second.memory_router.get_run_state("run_orphan"))["recovery_count"]
    (claim,) = await second.claim_orphaned_runs(max_recoveries=1)
    assert claim["record"]["recovery_count"] == before
    await second.release_claim(claim)


@pytest.mark.asyncio
async def test_a_run_that_a_person_interrupted_is_left_alone(tmp_path):
    second = await _stopped_in_the_middle(tmp_path)
    await update_from_outside(
        second.memory_router,
        "run_orphan",
        lambda record: record.update(status="interrupted"),
    )
    assert await second.claim_orphaned_runs() == []


@pytest.mark.asyncio
async def test_a_stream_that_follows_a_session_ends_when_the_server_stops(tmp_path):
    agent = await _survivor((await _orphan(tmp_path)).memory_router, RecordingModel("x"), _tools(tmp_path / "l"))
    stopping = asyncio.Event()
    stream = stream_session_events(agent, "quiet", stopping=stopping)
    assert "streaming" in await anext(stream)
    following = asyncio.ensure_future(anext(stream))
    await asyncio.sleep(0.5)
    assert not following.done()
    stopping.set()
    assert "ended" in await asyncio.wait_for(following, 5)


AGENT = """
import asyncio, time
from omnicoreagent import OmniCoreAgent, ToolRegistry

tools = ToolRegistry()

@tools.register_tool("block")
async def block() -> str:
    \"\"\"Holds the event loop.\"\"\"
    time.sleep(60)
    return "done"

class Model:
    llm_config = {"provider": "openai", "model": "scripted"}
    def estimate_cost(self, usage):
        return None
    async def llm_call(self, messages, tools=None, **kwargs):
        from types import SimpleNamespace as N
        call = N(id="c1", type="function", function=N(name="block", arguments="{}"))
        return N(choices=[N(message=N(content=None, tool_calls=[call]), finish_reason="tool_calls")], usage=None)

agent = OmniCoreAgent(name="blocked", system_instruction="x", local_tools=tools,
                      model_config={"provider": "openai", "model": "gpt-5.4-mini"},
                      agent_config={"guardrail_mode": "off"})
_initialize = agent.initialize
async def initialize():
    await _initialize()
    agent.llm_connection = Model()
agent.initialize = initialize
"""


@pytest.fixture
def server(tmp_path):
    (tmp_path / "agent.py").write_text(AGENT)
    with socket.socket() as free:
        free.bind(("127.0.0.1", 0))
        port = free.getsockname()[1]
    started = []

    def start(**settings):
        process = subprocess.Popen(
            [sys.executable, "-m", "omnicoreagent.serve.cli", "run", "--agent", "agent.py",
             "--host", "127.0.0.1", "--port", str(port)],
            cwd=tmp_path, stderr=subprocess.PIPE, stdout=subprocess.DEVNULL, text=True,
            env={**os.environ, "LLM_API_KEY": "x", **settings},
        )  # fmt: skip
        started.append(process)
        deadline = time.monotonic() + 60
        while time.monotonic() < deadline:
            try:
                urllib.request.urlopen(f"http://127.0.0.1:{port}/ready", timeout=2)
                return process, f"http://127.0.0.1:{port}"
            except OSError:
                time.sleep(0.2)
        raise AssertionError("the server did not start")

    yield start
    for process in started:
        process.kill()
        process.communicate()


def test_an_open_event_stream_does_not_hold_up_a_stop(server):
    process, url = server()
    stream = urllib.request.urlopen(f"{url}/events/somebody", timeout=30)
    assert stream.readline()
    process.send_signal(signal.SIGTERM)
    asked = time.monotonic()
    process.wait(timeout=20)
    assert time.monotonic() - asked < 10


def test_a_server_that_stands_still_ends_itself_and_says_where_it_stood(server):
    process, url = server(OMNICOREAGENT_SERVE_WATCHDOG_SECONDS="3")
    # It is not ended for being idle.
    time.sleep(5)
    assert process.poll() is None

    request = urllib.request.Request(
        f"{url}/run/sync", method="POST", data=b'{"query": "go"}',
        headers={"Content-Type": "application/json"},
    )  # fmt: skip

    def ask():
        with pytest.raises(OSError):
            urllib.request.urlopen(request, timeout=30)

    threading.Thread(target=ask, daemon=True).start()
    _, said = process.communicate(timeout=20)
    assert process.returncode == 1
    assert "Timeout" in said and "in block" in said


# --- a stream that has nothing to say -----------------------------------------


@pytest.mark.asyncio
async def test_a_silent_stream_is_kept_open_and_stays_in_order():
    async def slow():
        yield "one"
        await asyncio.sleep(0.35)
        yield "two"

    said = [item async for item in keep_alive(slow(), every=0.1)]
    assert [item for item in said if not item.startswith(":")] == ["one", "two"]
    assert said.count(": keep-alive\n\n") >= 2


@pytest.mark.asyncio
async def test_a_streams_error_and_its_end_still_reach_the_reader():
    closed = []

    async def broken():
        try:
            yield "one"
            raise RuntimeError("the store is gone")
        finally:
            closed.append(True)

    said = []
    with pytest.raises(RuntimeError, match="store is gone"):
        async for item in keep_alive(broken()):
            said.append(item)
    assert said == ["one"] and closed == [True]

    async def endless():
        try:
            while True:
                yield "x"
        finally:
            closed.append(True)

    stream = keep_alive(endless())
    await anext(stream)
    await stream.aclose()
    assert closed == [True, True]


# --- small doors --------------------------------------------------------------


def test_the_schema_is_hidden_with_the_pages_that_show_it():
    from unittest.mock import MagicMock

    agent = MagicMock()
    agent.name = "a"
    hidden = OmniServeConfig(enable_docs=False, enable_redoc=False, background_enabled=False)
    assert TestClient(OmniServe(agent, hidden).app).get("/openapi.json").status_code == 404
    shown = OmniServeConfig(enable_docs=False, background_enabled=False)
    assert TestClient(OmniServe(agent, shown).app).get("/openapi.json").status_code == 200


@pytest.mark.asyncio
async def test_a_proxy_can_be_named_and_only_its_address_is_trusted():
    trusted = await TrustedProxies(["10.1.2.3", "localhost"]).current()
    assert {"10.1.2.3", "127.0.0.1"} <= trusted
    assert "10.9.9.9" not in trusted
    # A proxy that isn't there is no reason to trust anybody, or to fail.
    assert await TrustedProxies(["no-such-host.invalid"]).current() == {"no-such-host.invalid"}
