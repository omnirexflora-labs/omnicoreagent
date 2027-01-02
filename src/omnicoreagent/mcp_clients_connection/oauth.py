"""Interactive OAuth for MCP servers (authorization code with PKCE).

The MCP SDK's ``OAuthClientProvider`` runs the protocol: discovery, dynamic
client registration, PKCE, the RFC 9207 issuer check, and token exchange.
This module supplies the two interactive parts: opening the authorization
URL in a browser and receiving the redirect on a loopback callback server.
``SignIn`` keeps what came of it, so a new connection does not ask again.
"""

from __future__ import annotations

import asyncio
import socket
import threading
import webbrowser
from collections.abc import AsyncGenerator, Callable
from contextlib import AbstractContextManager, nullcontext
from http.server import BaseHTTPRequestHandler, HTTPServer
from typing import TYPE_CHECKING, Any
from urllib.parse import parse_qs, urlparse

import anyio
import httpx2
from mcp.client.auth import AuthorizationCodeResult, OAuthClientProvider, TokenStorage
from mcp.shared.auth import OAuthClientInformationFull, OAuthClientMetadata, OAuthToken

from omnicoreagent.core.logging import logger

if TYPE_CHECKING:
    from omnicoreagent.mcp_clients_connection.connection import ServerConnection

DEFAULT_CALLBACK_TIMEOUT_SECONDS = 300.0
_LOOPBACK = "127.0.0.1"

_SUCCESS_PAGE = b"""<html><body><h1>Authorization successful</h1>
<p>You can close this window and return to your application.</p></body></html>"""
_FAILURE_PAGE = b"""<html><body><h1>Authorization failed</h1>
<p>You can close this window and return to your application.</p></body></html>"""


class OAuthCallbackError(Exception):
    """The authorization server redirected with an error, or no redirect came."""


class OAuthRefreshError(Exception):
    """The authorization server could not be asked to refresh a token."""


def _no_redirect(timeout: float) -> OAuthCallbackError:
    return OAuthCallbackError(f"No authorization redirect within {timeout:g}s")


class InMemoryTokenStorage(TokenStorage):
    """OAuth tokens and client registration of one ``SignIn``."""

    def __init__(self):
        self._tokens: OAuthToken | None = None
        self._client_info: OAuthClientInformationFull | None = None

    async def get_tokens(self) -> OAuthToken | None:
        return self._tokens

    async def set_tokens(self, tokens: OAuthToken) -> None:
        self._tokens = tokens

    async def get_client_info(self) -> OAuthClientInformationFull | None:
        return self._client_info

    async def set_client_info(self, client_info: OAuthClientInformationFull) -> None:
        self._client_info = client_info


class OAuthCallbackServer:
    """Loopback HTTP server that receives one authorization redirect.

    The HTTP server runs in a thread; the redirect is handed to the event loop
    through a future, so waiting never blocks the loop.
    """

    def __init__(self, port: int) -> None:
        self.port = port
        self._server: HTTPServer | None = None
        self._thread: threading.Thread | None = None
        self._result: asyncio.Future[AuthorizationCodeResult] | None = None

    async def start(self) -> None:
        loop = asyncio.get_running_loop()
        self._result = loop.create_future()
        result = self._result

        def deliver(outcome: AuthorizationCodeResult | BaseException) -> None:
            if result.done():
                return
            if isinstance(outcome, BaseException):
                result.set_exception(outcome)
            else:
                result.set_result(outcome)

        class Handler(BaseHTTPRequestHandler):
            def do_GET(self):  # noqa: N802 - http.server API
                params = parse_qs(urlparse(self.path).query)
                first = {key: values[0] for key, values in params.items()}
                if "code" in first:
                    outcome: Any = AuthorizationCodeResult(
                        code=first["code"], state=first.get("state"), iss=first.get("iss")
                    )
                    self._reply(200, _SUCCESS_PAGE)
                elif "error" in first:
                    description = first.get("error_description")
                    outcome = OAuthCallbackError(
                        f"Authorization failed: {first['error']}"
                        + (f" ({description})" if description else "")
                    )
                    self._reply(400, _FAILURE_PAGE)
                else:
                    self._reply(404, b"")
                    return
                loop.call_soon_threadsafe(deliver, outcome)

            def _reply(self, status: int, body: bytes) -> None:
                self.send_response(status)
                self.send_header("Content-Type", "text/html")
                self.end_headers()
                self.wfile.write(body)

            def log_message(self, format, *args):
                pass

        self._server = HTTPServer((_LOOPBACK, self.port), Handler)
        self._thread = threading.Thread(target=self._server.serve_forever, daemon=True)
        self._thread.start()
        logger.info(f"OAuth callback listening on http://{_LOOPBACK}:{self.port}/callback")

    async def wait(self, timeout: float) -> AuthorizationCodeResult:
        assert self._result is not None, "start() first"
        try:
            return await asyncio.wait_for(asyncio.shield(self._result), timeout)
        except asyncio.TimeoutError:
            raise _no_redirect(timeout) from None

    def stop(self) -> None:
        if self._server is not None:
            self._server.shutdown()
            self._server.server_close()
            self._server = None
        if self._thread is not None:
            self._thread.join(timeout=1)
            self._thread = None


def is_oauth_enabled(server: dict) -> bool:
    auth_config = server.get("auth", None)
    return bool(auth_config and auth_config.get("method") == "oauth")


def _free_port() -> int:
    with socket.socket() as sock:
        sock.bind((_LOOPBACK, 0))
        return sock.getsockname()[1]


def build_oauth_provider(
    *,
    server_url: str,
    callback_port: int | None = None,
    callback_timeout: float = DEFAULT_CALLBACK_TIMEOUT_SECONDS,
    waiting_for_a_person: Callable[[], AbstractContextManager[None]] = nullcontext,
) -> OAuthClientProvider:
    """An httpx2 auth handler that logs in through the browser when needed.

    The callback server starts only when a login is actually required, and
    stops once the redirect arrives. ``waiting_for_a_person`` is entered for
    as long as the login takes, at most ``callback_timeout`` seconds.
    """
    port = callback_port or _free_port()
    authorization_url = ""

    async def redirect_handler(url: str) -> None:
        # The SDK awaits the callback next. The whole login happens there, so
        # whatever cuts it off also stops the callback server.
        nonlocal authorization_url
        authorization_url = url

    async def callback_handler() -> AuthorizationCodeResult:
        callback = OAuthCallbackServer(port=port)
        await callback.start()
        try:
            with waiting_for_a_person():
                async with asyncio.timeout(callback_timeout):
                    logger.info(f"Opening browser for MCP authorization: {authorization_url}")
                    # Launching a browser can block; keep it off the event loop.
                    await asyncio.to_thread(webbrowser.open, authorization_url)
                    return await callback.wait(timeout=callback_timeout)
        except TimeoutError:
            # The browser itself never came back.
            raise _no_redirect(callback_timeout) from None
        finally:
            # shutdown() waits for the server thread's poll; keep it off the loop.
            # Shielded: cut off here, a cancelled login left its port taken
            # for the one that followed it.
            with anyio.CancelScope(shield=True):
                await asyncio.to_thread(callback.stop)

    client_metadata = OAuthClientMetadata.model_validate(
        {
            "client_name": "omnicoreagent",
            "redirect_uris": [f"http://{_LOOPBACK}:{port}/callback"],
            "grant_types": ["authorization_code", "refresh_token"],
            "response_types": ["code"],
            "token_endpoint_auth_method": "client_secret_post",
        }
    )
    return OAuthClientProvider(
        server_url=server_url,
        client_metadata=client_metadata,
        storage=InMemoryTokenStorage(),
        redirect_handler=redirect_handler,
        callback_handler=callback_handler,
    )


def _asks_for_a_sign_in(response: httpx2.Response) -> bool:
    """A 401, or a 403 that wants more scope: what the SDK answers with a login."""
    return response.status_code == 401 or (
        response.status_code == 403
        and "insufficient_scope" in response.headers.get("www-authenticate", "")
    )


def _is_down(response: httpx2.Response) -> bool:
    return response.status_code == 429 or response.status_code >= 500


class SignIn(httpx2.Auth):
    """One agent's sign-in to one server, used by each connection in turn.

    It keeps the SDK's provider rather than only the tokens: the provider also
    knows when the token expires and where to refresh it, and without those an
    expired token can only be replaced by asking the person again.

    ``MCPClient`` holds it, never the module, so two agents in one process
    can't pick up each other's.
    """

    def __init__(self, *, server_url: str, callback_port: int | None, callback_timeout: float):
        self._provider = build_oauth_provider(
            server_url=server_url,
            callback_port=callback_port,
            callback_timeout=callback_timeout,
            waiting_for_a_person=self._waiting_for_a_person,
        )
        self._connection: ServerConnection | None = None
        # A connection has worked with it.
        self.kept = False
        # Kept, and the server no longer takes it.
        self.rejected = False

    def use_for(self, connection: ServerConnection) -> None:
        self._connection = connection
        self.rejected = False

    def _waiting_for_a_person(self) -> AbstractContextManager[None]:
        return self._connection.waiting_for_a_person() if self._connection else nullcontext()

    def _may_ask(self) -> bool:
        """Whether a person may be asked to sign in on this connection.

        Not to say goodbye to a server on closing. And not while opening one
        with a kept sign-in: a server that no longer takes the token may not
        know the client registration either, and the port in it may be taken,
        so the client starts a new sign-in instead.
        """
        connection = self._connection
        return connection is None or not (
            connection.closing or (self.kept and connection.opening)
        )

    async def async_auth_flow(
        self, request: httpx2.Request
    ) -> AsyncGenerator[httpx2.Request, httpx2.Response]:
        flow = self._provider.async_auth_flow(request)
        try:
            outgoing = await anext(flow)
            while True:
                response = yield outgoing
                if not self._may_ask():
                    if outgoing is request and _asks_for_a_sign_in(response):
                        self.rejected = True
                        return
                    if outgoing is not request and _is_down(response):
                        # The SDK takes any failed refresh for a no and drops
                        # the tokens. A service that is down has not said no.
                        raise OAuthRefreshError(
                            f"Refreshing the sign-in failed with HTTP {response.status_code}; "
                            "it is kept, and tried again on the next connection"
                        )
                outgoing = await flow.asend(response)
        except StopAsyncIteration:
            return
        finally:
            await flow.aclose()
