"""An MCP 2 server that is also its own OAuth authorization server.

Usage: python mcp_oauth_server.py <port> [streamable-http|sse]

Authorization is approved automatically, so a test can drive the whole flow
(discovery, dynamic client registration, PKCE, authorization redirect with
RFC 9207 ``iss``, token exchange) without a person. Tools require a token.

A test changes how it behaves, and reads what it was asked, with a GET on
``/control``: ``?token_seconds=1``, ``?deny=1``, ``?refresh_fails=1``,
``?slow_exchange=5``, ``?revoke=1``, ``?drop_sessions=1``. Every answer is the
counts so far.
"""

from __future__ import annotations

import asyncio
import secrets
import sys
import time

from mcp.server.auth.provider import (
    AccessToken,
    AuthorizationCode,
    AuthorizationParams,
    AuthorizeError,
    OAuthAuthorizationServerProvider,
    RefreshToken,
    construct_redirect_uri,
)
from mcp.server.auth.settings import AuthSettings, ClientRegistrationOptions
from mcp.server.mcpserver import Context, MCPServer
from mcp.shared.auth import OAuthClientInformationFull, OAuthToken
from starlette.requests import Request
from starlette.responses import JSONResponse

PORT = int(sys.argv[1])
TRANSPORT = sys.argv[2] if len(sys.argv) > 2 else "streamable-http"
ISSUER = f"http://127.0.0.1:{PORT}"


class AutoApproveProvider(OAuthAuthorizationServerProvider):
    def __init__(self) -> None:
        self.clients: dict[str, OAuthClientInformationFull] = {}
        self.codes: dict[str, AuthorizationCode] = {}
        self.tokens: dict[str, AccessToken] = {}
        self.refresh_tokens: dict[str, RefreshToken] = {}
        self.settings = {"token_seconds": 3600, "deny": 0, "refresh_fails": 0, "slow_exchange": 0}
        self.counts = {"registered": 0, "signed_in": 0, "refreshed": 0, "refused": 0}

    async def get_client(self, client_id):
        return self.clients.get(client_id)

    async def register_client(self, client_info):
        self.counts["registered"] += 1
        self.clients[client_info.client_id] = client_info

    async def authorize(self, client, params: AuthorizationParams) -> str:
        if self.settings["deny"]:
            raise AuthorizeError("access_denied", "The person said no")
        code = secrets.token_urlsafe(16)
        self.codes[code] = AuthorizationCode(
            code=code,
            scopes=params.scopes or [],
            expires_at=time.time() + 300,
            client_id=client.client_id,
            code_challenge=params.code_challenge,
            redirect_uri=params.redirect_uri,
            redirect_uri_provided_explicitly=params.redirect_uri_provided_explicitly,
            resource=params.resource,
        )
        return construct_redirect_uri(
            str(params.redirect_uri), code=code, state=params.state, iss=ISSUER
        )

    async def load_authorization_code(self, client, authorization_code):
        return self.codes.get(authorization_code)

    async def exchange_authorization_code(self, client, authorization_code):
        await asyncio.sleep(self.settings["slow_exchange"])
        self.codes.pop(authorization_code.code, None)
        self.counts["signed_in"] += 1
        return self._issue(client, authorization_code.scopes, authorization_code.resource)

    def _issue(self, client, scopes, resource=None) -> OAuthToken:
        seconds = self.settings["token_seconds"]
        token, refresh = secrets.token_urlsafe(24), secrets.token_urlsafe(24)
        self.tokens[token] = AccessToken(
            token=token,
            client_id=client.client_id,
            scopes=scopes,
            expires_at=int(time.time()) + seconds,
            resource=resource,
        )
        self.refresh_tokens[refresh] = RefreshToken(
            token=refresh, client_id=client.client_id, scopes=scopes
        )
        return OAuthToken(
            access_token=token, token_type="Bearer", expires_in=seconds, refresh_token=refresh
        )

    async def load_access_token(self, token):
        found = self.tokens.get(token)
        if found is None:
            self.counts["refused"] += 1
        return found

    async def load_refresh_token(self, client, refresh_token) -> RefreshToken | None:
        return self.refresh_tokens.get(refresh_token)

    async def exchange_refresh_token(self, client, refresh_token, scopes):
        if self.settings["refresh_fails"]:
            raise RuntimeError("the sign-in service is down")
        # Good for one use, as OAuth 2.1 asks of a public client.
        self.refresh_tokens.pop(refresh_token.token)
        self.counts["refreshed"] += 1
        return self._issue(client, scopes)

    async def exchange_identity_assertion(self, client, params):
        raise NotImplementedError

    async def revoke_token(self, token):
        self.tokens.pop(getattr(token, "token", ""), None)


provider = AutoApproveProvider()
app = MCPServer(
    "oauth-probe",
    auth_server_provider=provider,
    auth=AuthSettings(
        issuer_url=ISSUER,
        resource_server_url=f"{ISSUER}/mcp" if TRANSPORT == "streamable-http" else f"{ISSUER}/sse",
        client_registration_options=ClientRegistrationOptions(enabled=True),
    ),
)


@app.tool()
def whoami(ctx: Context) -> str:
    """Confirms the call was authorized."""
    return "authorized"


@app.custom_route("/control", methods=["GET"])
async def control(request: Request) -> JSONResponse:
    for name, value in request.query_params.items():
        if name == "revoke":
            provider.tokens.clear()
            provider.refresh_tokens.clear()
        elif name == "drop_sessions":
            app.session_manager._server_instances.clear()
        else:
            provider.settings[name] = int(value)
    return JSONResponse(provider.counts)


if __name__ == "__main__":
    app.run(TRANSPORT, port=PORT)
