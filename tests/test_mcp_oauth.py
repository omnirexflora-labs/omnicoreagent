"""MCP OAuth against a real MCP 2 server that is its own authorization server.

Only the browser is replaced: a function visits the authorization URL and
follows the redirect to OmniCoreAgent's callback, as a person approving the
request would. Discovery, dynamic registration, PKCE, token exchange, and the
authenticated tool call are all real. The SDK validates the RFC 9207 ``iss``
when the callback supplies one, so a redirect from another issuer fails.
"""

from __future__ import annotations

import asyncio
import json
import socket
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.request
from pathlib import Path
from urllib.parse import parse_qs, urlparse

import pytest

from omnicoreagent import OmniCoreAgent
from omnicoreagent.core.tools.mcp_tool_handler import MCPToolHandler
from omnicoreagent.core.tools.tool_executor import ToolExecutor
from omnicoreagent.mcp_clients_connection import oauth
from omnicoreagent.mcp_clients_connection.client import MCPClient

SERVER = str(Path(__file__).parent / "fixtures" / "mcp_oauth_server.py")


def _free_port() -> int:
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


@pytest.fixture(scope="module")
def oauth_server():
    yield from _serve("streamable-http")


@pytest.fixture(scope="module", params=["streamable-http", "sse"])
def any_oauth_server(request):
    yield from _serve(request.param)


def _serve(transport: str, port: int | None = None):
    port = port or _free_port()
    process = subprocess.Popen(
        [sys.executable, SERVER, str(port), transport],
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
    try:
        deadline = time.monotonic() + 60
        while time.monotonic() < deadline:
            try:
                socket.create_connection(("127.0.0.1", port), timeout=0.2).close()
                break
            except OSError:
                time.sleep(0.1)
        path = "/mcp" if transport == "streamable-http" else "/sse"
        kind = "streamable_http" if transport == "streamable-http" else "sse"
        yield f"http://127.0.0.1:{port}", path, kind
    finally:
        process.terminate()
        process.wait(timeout=10)


@pytest.fixture
def approving_browser(monkeypatch):
    """Stands in for the person: visits the URL and follows the redirect."""
    visited: list[str] = []

    def open_url(url: str) -> bool:
        visited.append(url)

        def visit():
            # The authorization server redirects to OmniCoreAgent's callback.
            urllib.request.urlopen(url, timeout=10).read()

        threading.Thread(target=visit, daemon=True).start()
        return True

    monkeypatch.setattr(oauth.webbrowser, "open", open_url)
    return visited


@pytest.mark.asyncio
async def test_oauth_flow_authorizes_and_the_tool_call_succeeds(any_oauth_server, approving_browser):
    base, path, transport = any_oauth_server
    client = MCPClient(
        servers=[
            {
                "name": "secure",
                "transport_type": transport,
                "url": f"{base}{path}",
                "auth": {"method": "oauth"},
            }
        ]
    )

    gaps: list[float] = []

    async def heartbeat():
        last = time.monotonic()
        while True:
            await asyncio.sleep(0.05)
            now = time.monotonic()
            gaps.append(now - last)
            last = now

    beat = asyncio.create_task(heartbeat())
    started = time.monotonic()
    try:
        await asyncio.wait_for(client.connect_to_servers(), 60)
    finally:
        connect_seconds = time.monotonic() - started
        beat.cancel()
    try:
        assert client.state.failures == {}
        assert [tool.name for tool in client.available_tools["secure"]] == ["whoami"]
        handler = MCPToolHandler(sessions=client.sessions, server_name="secure")
        result = await ToolExecutor(handler).execute("whoami", {})
    finally:
        await client.cleanup()

    assert result["data"] == "authorized"
    assert len(approving_browser) == 1
    # Waiting for the person must not block the event loop. A connect too
    # quick for the heartbeat to beat (CI's was) blocked nothing that long;
    # a longer one must have let it beat, with no gap over half a second.
    if connect_seconds > 0.5:
        assert gaps and max(gaps) < 0.5, (connect_seconds, gaps[-5:])



@pytest.mark.asyncio
async def test_a_redirect_from_another_issuer_is_rejected(
    oauth_server, approving_browser, monkeypatch
):
    real = oauth.AuthorizationCodeResult

    def from_attacker(code, state=None, iss=None):
        # A mix-up attack: the redirect claims a different authorization server.
        return real(code=code, state=state, iss="https://attacker.example")

    monkeypatch.setattr(oauth, "AuthorizationCodeResult", from_attacker)
    base, path, transport = oauth_server
    client = MCPClient(
        servers=[
            {
                "name": "secure",
                "transport_type": transport,
                "url": f"{base}{path}",
                "auth": {"method": "oauth"},
            }
        ]
    )
    try:
        await asyncio.wait_for(client.connect_to_servers(), 60)
        assert "secure" not in client.sessions
        failure = client.state.failures["secure"]
    finally:
        await client.cleanup()

    # The recorded reason is the real cause, not a task-group wrapper.
    assert "TaskGroup" not in failure["error"]
    assert "attacker.example" in failure["error"] or "issuer" in failure["error"].lower()

def test_the_provider_keeps_the_configured_server_url():
    provider = oauth.build_oauth_provider(server_url="https://api.example.com/v1/tools/mcp")
    assert provider.context.server_url == "https://api.example.com/v1/tools/mcp"


def test_the_redirect_uses_a_configured_or_free_loopback_port():
    configured = oauth.build_oauth_provider(
        server_url="https://example.com/mcp", callback_port=45123
    )
    free = oauth.build_oauth_provider(server_url="https://example.com/mcp")

    [configured_uri] = configured.context.client_metadata.redirect_uris
    [free_uri] = free.context.client_metadata.redirect_uris
    assert str(configured_uri) == "http://127.0.0.1:45123/callback"
    assert urlparse(str(free_uri)).hostname == "127.0.0.1"
    assert urlparse(str(free_uri)).port not in {3000, 3001, 3002}


@pytest.mark.asyncio
async def test_the_callback_returns_code_state_and_issuer():
    port = _free_port()
    callback = oauth.OAuthCallbackServer(port=port)
    await callback.start()
    try:
        url = f"http://127.0.0.1:{port}/callback?code=abc&state=xyz&iss=https%3A%2F%2Fauth.example.com"
        await asyncio.to_thread(lambda: urllib.request.urlopen(url, timeout=5).read())
        result = await callback.wait(timeout=5)
    finally:
        callback.stop()

    assert (result.code, result.state, result.iss) == ("abc", "xyz", "https://auth.example.com")


@pytest.mark.asyncio
async def test_an_authorization_error_is_reported():
    port = _free_port()
    callback = oauth.OAuthCallbackServer(port=port)
    await callback.start()
    try:
        url = f"http://127.0.0.1:{port}/callback?error=access_denied"

        def visit():
            try:
                urllib.request.urlopen(url, timeout=5).read()
            except Exception:
                pass

        await asyncio.to_thread(visit)
        with pytest.raises(oauth.OAuthCallbackError, match="access_denied"):
            await callback.wait(timeout=5)
    finally:
        callback.stop()


# --- How long a person has, and how long a sign-in is kept ---


@pytest.fixture
def server():
    """A server of its own, since these tests change how it behaves."""
    yield from _serve("streamable-http")


def _control(base: str, query: str = "") -> dict:
    with urllib.request.urlopen(f"{base}/control?{query}", timeout=10) as answer:
        return json.load(answer)


class _Person:
    """Whoever sits at the browser: takes ``seconds``, or never comes back."""

    def __init__(self) -> None:
        self.seconds: float | None = 0
        self.asked: list[str] = []

    def open(self, url: str) -> bool:
        self.asked.append(url)
        if self.seconds is not None:
            threading.Thread(target=self._visit, args=(url, self.seconds), daemon=True).start()
        return True

    @staticmethod
    def _visit(url: str, seconds: float) -> None:
        time.sleep(seconds)
        try:
            urllib.request.urlopen(url, timeout=10).read()
        except urllib.error.HTTPError:
            pass  # the callback's own page for a sign-in that was declined


@pytest.fixture
def person(monkeypatch):
    person = _Person()
    monkeypatch.setattr(oauth.webbrowser, "open", person.open)
    return person


def _config(base: str, name: str = "secure", path: str = "/mcp", kind: str = "streamable_http", **extra):
    auth = {"method": "oauth", **extra.pop("auth", {})}
    return {"name": name, "transport_type": kind, "url": f"{base}{path}", "auth": auth, **extra}


async def _connected(*servers: dict) -> MCPClient:
    client = MCPClient(servers=list(servers))
    await asyncio.wait_for(client.connect_to_servers(), 60)
    assert client.state.failures == {}
    return client


async def _whoami(client: MCPClient, name: str = "secure") -> str:
    handler = MCPToolHandler(sessions=client.sessions, server_name=name)
    result = await asyncio.wait_for(ToolExecutor(handler).execute("whoami", {}), 60)
    return result["data"] if result["status"] == "success" else result["message"]


@pytest.mark.asyncio
async def test_a_person_may_take_longer_than_the_connect_timeout(any_oauth_server, person):
    base, path, kind = any_oauth_server
    person.seconds = 3
    client = await _connected(_config(base, path=path, kind=kind, connect_timeout=2))
    try:
        assert await _whoami(client) == "authorized"
    finally:
        await client.cleanup()
    assert len(person.asked) == 1


@pytest.mark.asyncio
async def test_a_person_who_never_signs_in_is_given_up_on_at_the_callback_timeout(server, person):
    person.seconds = None
    client = MCPClient(
        servers=[_config(server[0], connect_timeout=2, auth={"callback_timeout": 3})]
    )
    started = time.monotonic()
    await asyncio.wait_for(client.connect_to_servers(), 60)
    elapsed = time.monotonic() - started

    assert client.sessions == {}
    assert "No authorization redirect within 3s" in client.state.failures["secure"]["error"]
    assert 3 <= elapsed < 10


@pytest.mark.asyncio
async def test_a_browser_that_never_comes_back_is_given_up_on_too(server, monkeypatch):
    # A text browser holds webbrowser.open() until the person closes it.
    released = threading.Event()
    monkeypatch.setattr(oauth.webbrowser, "open", lambda url: released.wait(30))
    client = MCPClient(
        servers=[_config(server[0], connect_timeout=2, auth={"callback_timeout": 1})]
    )
    started = time.monotonic()
    try:
        await asyncio.wait_for(client.connect_to_servers(), 20)
        elapsed = time.monotonic() - started
    finally:
        released.set()

    assert "No authorization redirect within 1s" in client.state.failures["secure"]["error"]
    assert elapsed < 10


@pytest.mark.asyncio
async def test_a_server_that_is_down_still_fails_at_the_connect_timeout(person):
    async def silent(reader, writer):
        await asyncio.sleep(30)

    listener = await asyncio.start_server(silent, "127.0.0.1", 0)
    port = listener.sockets[0].getsockname()[1]
    client = MCPClient(servers=[_config(f"http://127.0.0.1:{port}", connect_timeout=1)])
    started = time.monotonic()
    try:
        await asyncio.wait_for(client.connect_to_servers(), 20)
        elapsed = time.monotonic() - started
    finally:
        listener.close()

    assert "timed out after 1s" in client.state.failures["secure"]["error"]
    assert elapsed < 5
    assert person.asked == []


@pytest.mark.asyncio
async def test_the_connect_timeout_goes_on_once_the_person_has_signed_in(server, person):
    # The person is done; the server then takes its time over the token.
    _control(server[0], "slow_exchange=6")
    person.seconds = 1
    client = MCPClient(servers=[_config(server[0], connect_timeout=2)])
    started = time.monotonic()
    await asyncio.wait_for(client.connect_to_servers(), 15)

    assert "timed out after 2s" in client.state.failures["secure"]["error"]
    assert time.monotonic() - started < 10


@pytest.mark.asyncio
async def test_a_declined_sign_in_fails_at_once_and_is_asked_again_next_time(server, person):
    base = server[0]
    _control(base, "deny=1")
    client = MCPClient(servers=[_config(base)])
    await asyncio.wait_for(client.connect_to_servers(), 15)
    assert "access_denied" in client.state.failures["secure"]["error"]

    _control(base, "deny=0")
    await asyncio.wait_for(client.connect_to_servers(), 15)
    try:
        assert client.state.failures == {}
        assert await _whoami(client) == "authorized"
    finally:
        await client.cleanup()
    assert len(person.asked) == 2


@pytest.mark.asyncio
async def test_a_reconnect_does_not_ask_the_person_again(any_oauth_server, person):
    base, path, kind = any_oauth_server
    before = _control(base)
    client = await _connected(_config(base, path=path, kind=kind))
    try:
        for _ in range(3):
            await client.reconnect("secure")
        assert await _whoami(client) == "authorized"
    finally:
        await client.cleanup()

    after = _control(base)
    assert len(person.asked) == 1
    assert after["signed_in"] - before["signed_in"] == 1
    assert after["registered"] - before["registered"] == 1


@pytest.mark.asyncio
async def test_a_dropped_session_is_reconnected_in_a_tool_call_without_a_sign_in(server, person):
    client = await _connected(_config(server[0]))
    try:
        _control(server[0], "drop_sessions=1")
        assert await _whoami(client) == "authorized"
        assert client.sessions["secure"]["reconnects"] == 1
    finally:
        await client.cleanup()
    assert len(person.asked) == 1


@pytest.mark.asyncio
async def test_an_expired_token_is_refreshed_without_the_person(server, person):
    base = server[0]
    _control(base, "token_seconds=1")
    client = await _connected(_config(base))
    try:
        for refreshes in (1, 2):
            await asyncio.sleep(2.1)
            await client.reconnect("secure")
            assert _control(base)["refreshed"] >= refreshes
    finally:
        await client.cleanup()
    assert len(person.asked) == 1
    assert _control(base)["signed_in"] == 1


@pytest.mark.asyncio
async def test_a_sign_in_service_that_is_down_for_a_moment_costs_no_sign_in(server, person):
    base = server[0]
    _control(base, "token_seconds=1")
    client = await _connected(_config(base))
    try:
        await asyncio.sleep(2.1)
        _control(base, "refresh_fails=1&token_seconds=3600")
        with pytest.raises(Exception, match="500"):
            await asyncio.wait_for(client.reconnect("secure"), 20)
        assert client.server_status()[0]["status"] == "disconnected"

        _control(base, "refresh_fails=0")
        await client.reconnect("secure")
        assert await _whoami(client) == "authorized"
    finally:
        await client.cleanup()
    assert len(person.asked) == 1


@pytest.mark.asyncio
async def test_a_saved_sign_in_the_server_rejects_is_asked_for_once(server, person):
    base = server[0]
    client = await _connected(_config(base))
    try:
        _control(base, "revoke=1")
        # A second reconnect at the same moment, as two tool calls in one step
        # make, waits for the first instead of asking too.
        await asyncio.gather(client.reconnect("secure"), client.reconnect("secure"))
        assert await _whoami(client) == "authorized"
        assert len(person.asked) == 2
        # The new one is kept in place of the old.
        await client.reconnect("secure")
    finally:
        await client.cleanup()
    assert len(person.asked) == 2


@pytest.mark.asyncio
async def test_a_restarted_server_that_forgot_its_clients_can_be_signed_in_to_again(person):
    first = _serve("streamable-http")
    base, *_ = next(first)
    client = await _connected(_config(base))
    first.close()
    second = _serve("streamable-http", port=urlparse(base).port)
    try:
        # While it is away, the sign-in is kept rather than asked for again.
        with pytest.raises(Exception):
            await asyncio.wait_for(client.reconnect("secure"), 40)
        assert len(person.asked) == 1

        next(second)
        await client.reconnect("secure")
        assert await _whoami(client) == "authorized"
    finally:
        await client.cleanup()
        second.close()
    assert len(person.asked) == 2


@pytest.mark.asyncio
async def test_a_person_who_declines_the_second_time_is_asked_again_later(server, person):
    base = server[0]
    client = await _connected(_config(base))
    try:
        _control(base, "revoke=1&deny=1")
        with pytest.raises(oauth.OAuthCallbackError, match="access_denied"):
            await client.reconnect("secure")
        _control(base, "deny=0")
        await client.reconnect("secure")
        assert await _whoami(client) == "authorized"
    finally:
        await client.cleanup()
    assert len(person.asked) == 3


@pytest.mark.asyncio
async def test_a_new_sign_in_does_not_need_the_port_of_the_first(server, person):
    client = await _connected(_config(server[0]))
    redirect = parse_qs(urlparse(person.asked[0]).query)["redirect_uri"][0]
    with socket.socket() as taken:
        taken.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        taken.bind(("127.0.0.1", urlparse(redirect).port))
        taken.listen()
        try:
            _control(server[0], "revoke=1")
            await client.reconnect("secure")
            assert await _whoami(client) == "authorized"
        finally:
            await client.cleanup()


@pytest.mark.asyncio
async def test_a_sign_in_cut_off_halfway_leaves_its_port_free(server, person):
    port = _free_port()
    client = await _connected(_config(server[0], auth={"callback_port": port}))
    try:
        _control(server[0], "revoke=1")
        person.seconds = None
        # A tool call that ran out of time takes the sign-in with it.
        with pytest.raises(asyncio.TimeoutError):
            await asyncio.wait_for(client.reconnect("secure"), 4)
        assert len(person.asked) == 2
        person.seconds = 0
        await client.reconnect("secure")
        assert await _whoami(client) == "authorized"
    finally:
        await client.cleanup()


@pytest.mark.asyncio
async def test_two_servers_never_share_a_sign_in(server, person):
    other = _serve("streamable-http")
    bases = {"one": server[0], "two": next(other)[0]}
    client = await _connected(*(_config(base, name=name) for name, base in bases.items()))
    try:
        for name, base in bases.items():
            await client.reconnect(name)
            assert await _whoami(client, name) == "authorized"
            counts = _control(base)
            # Each saw only tokens it had issued itself.
            assert (counts["signed_in"], counts["refused"]) == (1, 0)
    finally:
        await client.cleanup()
        other.close()
    assert len(person.asked) == 2


@pytest.mark.asyncio
async def test_a_name_used_for_another_address_does_not_bring_its_sign_in(server, person):
    other = _serve("streamable-http")
    elsewhere = next(other)[0]
    spare = _config(server[0], name="spare")
    client = await _connected(_config(server[0]), spare)
    try:
        await client.remove_server("secure")
        await client.add_servers([_config(elsewhere)])
        assert await _whoami(client) == "authorized"
        counts = _control(elsewhere)
        assert (counts["signed_in"], counts["refused"]) == (1, 0)
    finally:
        await client.cleanup()
        other.close()


@pytest.mark.asyncio
async def test_two_agents_never_pick_up_each_others_sign_in(server, person):
    # One agent for each user, in one process, on the same server.
    ada = await _connected(_config(server[0]))
    ben = await _connected(_config(server[0]))
    try:
        assert len(person.asked) == 2
        await ada.reconnect("secure")
        await ben.reconnect("secure")
        assert await _whoami(ada) == await _whoami(ben) == "authorized"
    finally:
        await ada.cleanup()
        await ben.cleanup()
    assert len(person.asked) == 2
    assert _control(server[0])["signed_in"] == 2


@pytest.mark.asyncio
async def test_two_runs_that_connect_at_once_ask_once(server, person):
    person.seconds = 1
    client = MCPClient(servers=[_config(server[0])])
    try:
        await asyncio.gather(client.connect_to_servers(), client.connect_to_servers())
        assert await _whoami(client) == "authorized"
    finally:
        await client.cleanup()
    assert len(person.asked) == 1


def _agent(base: str) -> OmniCoreAgent:
    return OmniCoreAgent(
        name="reader",
        system_instruction="Read.",
        model_config={"provider": "openai", "model": "gpt-5.4-mini"},
        mcp_tools=[_config(base)],
    )


@pytest.mark.asyncio
async def test_closing_the_servers_keeps_the_sign_in_and_cleanup_ends_it(
    server, person, monkeypatch
):
    monkeypatch.setenv("LLM_API_KEY", "test")
    agent = _agent(server[0])
    try:
        # A sub-agent's servers are closed after each task it is given, and
        # connected again for the next.
        for _ in range(2):
            await agent.connect_mcp_servers()
            assert agent.mcp_client.server_status()[0]["status"] == "connected"
            await agent.cleanup_mcp_servers()
        assert len(person.asked) == 1

        # The next person to use this agent signs in as themselves.
        await agent.cleanup()
        await agent.connect_mcp_servers()
        assert len(person.asked) == 2
    finally:
        await agent.cleanup()
