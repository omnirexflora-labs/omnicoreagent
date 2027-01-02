"""
OmniServe - Main Server Class.

The primary entry point for turning an OmniCoreAgent into a production-ready
FastAPI server.
"""

import socket
from collections.abc import Sequence
from typing import TYPE_CHECKING, Any, Optional

from fastapi import FastAPI

from omnicoreagent.core.logging import logger

from .app_factory import create_omniserve_app
from .config import OmniServeConfig, validate_server_bind_config
from .identity import Identify
from .lifetime import create_server
from .malloc import limit_malloc_arenas
from .state import get_agent_name

if TYPE_CHECKING:
    from omnicoreagent.core.runtime.omnicore_agent import OmniCoreAgent as AgentType
else:
    AgentType = Any


class OmniServe:
    """
    Production-ready FastAPI server for OmniCoreAgent.

    Transforms an OmniCoreAgent into a full REST/SSE API server.

    Features:
    - SSE streaming for agent responses (/run)
    - Synchronous JSON responses (/run/sync)
    - Health and readiness endpoints
    - Session management
    - Metrics and tools listing
    - Configurable middleware (CORS, auth, logging)
    - Proper lifecycle management

    Usage:
        from omnicoreagent import OmniCoreAgent, OmniServe

        agent = OmniCoreAgent(
            name="MyAgent",
            system_instruction="You are helpful.",
            model_config={"provider": "openai", "model": "gpt-5.4"},
        )

        server = OmniServe(agent)
        server.start(host="0.0.0.0", port=8000)

    For async usage:
        async def main():
            await server.start_async()
    """

    def __init__(
        self,
        agent: AgentType,
        config: Optional[OmniServeConfig] = None,
        title: Optional[str] = None,
        description: Optional[str] = None,
        background_manager: Any | None = None,
        routers: Sequence[Any] | None = None,
        public_paths: Sequence[str] | None = None,
        identify: Identify | None = None,
    ):
        """
        Initialize OmniServe.

        Args:
            agent: The OmniCoreAgent instance to serve
            config: Optional server configuration
            title: Optional API title (defaults to agent name)
            description: Optional API description
            background_manager: Optional durable background manager to serve
            routers: Your own routes, served beside the agent's
            public_paths: Paths served without the bearer token
            identify: A function of yours, sync or async, that takes the request
                and says who sent it: a user ID, an ``Identity``, or None for
                nobody (401). A person then reaches their own sessions, runs
                and goals only, and every name that is recorded is theirs.
                Without it, names in a request are taken as given
        """
        # Before the first threads exist: see serve/malloc.py.
        limit_malloc_arenas()
        self.agent = agent
        self.config = config or OmniServeConfig()
        self.title = title or f"{get_agent_name(agent)} API"
        self.description = description or (
            f"OmniServe API for {get_agent_name(agent)}. Powered by OmniCoreAgent."
        )
        self.background_manager = background_manager
        self.identify = identify
        # The application's own routes and the paths it serves without a token.
        self.routers = list(routers or [])
        if public_paths:
            self.config.public_paths = [*self.config.public_paths, *public_paths]
        self.app = self._create_app()

    def _create_app(self) -> FastAPI:
        """
        Create and configure the FastAPI application.

        Returns:
            Configured FastAPI application
        """
        return create_omniserve_app(
            agent=self.agent,
            config=self.config,
            title=self.title,
            description=self.description,
            background_manager=self.background_manager,
            routers=self.routers,
            identify=self.identify,
        )

    def start(
        self,
        host: Optional[str] = None,
        port: Optional[int] = None,
        workers: Optional[int] = None,
        sock: Optional[socket.socket] = None,
    ) -> None:
        """
        Start the server (blocking).

        Args:
            host: Host to bind to (overrides config)
            port: Port to bind to (overrides config)
            workers: Worker process count. Direct OmniServe requires 1 because
                the served agent instance lives in the current process.
            sock: A socket already listening on host and port (from
                ``bind_server_socket``), held while the agent loaded.
        """
        import uvicorn

        final_host = self.config.host if host is None else host
        final_port = self.config.port if port is None else port
        final_workers = self.config.workers if workers is None else workers
        validate_server_bind_config(
            host=final_host,
            port=final_port,
            workers=final_workers,
        )

        if sock is None:
            sock = bind_server_socket(final_host, final_port)
        logger.info(f"OmniServe: Starting server at http://{final_host}:{final_port}")
        logger.info(
            f"OmniServe: Swagger UI available at http://{final_host}:{final_port}/docs"
        )

        config = uvicorn.Config(
            self.app,
            host=final_host,
            port=final_port,
            workers=final_workers,
            log_level=self.config.log_level.lower(),
            # OmniServe reads X-Forwarded-For itself, from trusted_proxies
            # only. uvicorn's own proxy headers trust loopback peers by
            # default and rewrote the client address before any OmniServe
            # middleware ran, so a same-host client could rotate the header
            # and reset the rate limit (the rc7 gate, A7-1).
            proxy_headers=False,
        )
        create_server(config, self.app).run(sockets=[sock])

    async def start_async(
        self,
        host: Optional[str] = None,
        port: Optional[int] = None,
    ) -> None:
        """
        Start the server asynchronously.

        Useful for embedding in existing async applications.

        Args:
            host: Host to bind to (overrides config)
            port: Port to bind to (overrides config)
        """
        import uvicorn

        final_host = self.config.host if host is None else host
        final_port = self.config.port if port is None else port
        validate_server_bind_config(
            host=final_host,
            port=final_port,
            workers=self.config.workers,
        )

        sock = bind_server_socket(final_host, final_port)
        logger.info(
            f"OmniServe: Starting async server at http://{final_host}:{final_port}"
        )

        config = uvicorn.Config(
            self.app,
            host=final_host,
            port=final_port,
            log_level=self.config.log_level.lower(),
            proxy_headers=False,  # as above
        )
        server = create_server(config, self.app)
        await server.serve(sockets=[sock])

    def get_app(self) -> FastAPI:
        """
        Get the FastAPI application instance.

        Useful for mounting in existing applications or for testing.

        Returns:
            The FastAPI application
        """
        return self.app


def bind_server_socket(host: str, port: int) -> socket.socket:
    """Take the port before the server starts up.

    uvicorn runs the app's startup, then binds; a startup that took 26-110 s
    (the 0.5.0rc2 gate) found a taken port only at the end, while clients
    polling it reached whatever held it.
    """
    family = socket.AF_INET6 if ":" in host else socket.AF_INET
    sock = socket.socket(family, socket.SOCK_STREAM)
    try:
        sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        sock.bind((host, port))
        # Listening, not only bound: two sockets may both bind with
        # SO_REUSEADDR, and a second server starting meanwhile did (the
        # 0.5.0rc3 gate); only one can listen.
        sock.listen(2048)
    except OSError as exc:
        sock.close()
        raise OSError(
            exc.errno,
            f"OmniServe cannot listen on {host}:{port}: it is in use or not "
            f"available ({exc.strerror}); choose another port",
        ) from exc
    sock.set_inheritable(True)
    return sock
