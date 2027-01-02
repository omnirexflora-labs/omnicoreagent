"""
OmniServe Configuration.

Pydantic settings for server configuration with sensible defaults.
Supports configuration via OMNICOREAGENT_SERVE_* and
OMNICOREAGENT_BACKGROUND_* environment variables.

Environment Variables (OVERRIDE code values):
    OMNICOREAGENT_SERVE_HOST: Host to bind to (default: 0.0.0.0)
    OMNICOREAGENT_SERVE_PORT: Port to bind to (default: 8000)
    OMNICOREAGENT_SERVE_WORKERS: Worker processes. Direct OmniServe requires 1.
    OMNICOREAGENT_SERVE_API_PREFIX: API path prefix (default: "")
    OMNICOREAGENT_SERVE_ENABLE_DOCS: Enable Swagger UI (default: true)
    OMNICOREAGENT_SERVE_ENABLE_REDOC: Enable ReDoc UI (default: true)
    OMNICOREAGENT_SERVE_CORS_ENABLED: Enable CORS (default: true)
    OMNICOREAGENT_SERVE_CORS_ORIGINS: Comma-separated allowed origins (default: *)
    OMNICOREAGENT_SERVE_CORS_METHODS: Comma-separated allowed methods (default: *)
    OMNICOREAGENT_SERVE_CORS_HEADERS: Comma-separated allowed headers (default: *)
    OMNICOREAGENT_SERVE_CORS_CREDENTIALS: Allow credentials in CORS, explicit origins only (default: false)
    OMNICOREAGENT_SERVE_AUTH_ENABLED: Enable Bearer token auth (default: false)
    OMNICOREAGENT_SERVE_AUTH_TOKEN: Bearer token for auth
    OMNICOREAGENT_SERVE_AUTH_TOKEN_FILE: File that holds the token, read when OMNICOREAGENT_SERVE_AUTH_TOKEN is not set
    OMNICOREAGENT_SERVE_REQUEST_LOGGING: Log requests (default: true)
    OMNICOREAGENT_SERVE_LOG_LEVEL: Logging level (default: INFO)
    OMNICOREAGENT_SERVE_REQUEST_TIMEOUT: Request timeout in seconds (default: 300)
    OMNICOREAGENT_SERVE_RATE_LIMIT_ENABLED: Enable rate limiting (default: false)
    OMNICOREAGENT_SERVE_RATE_LIMIT_REQUESTS: Max requests per window (default: 100)
    OMNICOREAGENT_SERVE_RATE_LIMIT_WINDOW: Time window in seconds (default: 60)
    OMNICOREAGENT_SERVE_MAX_CONCURRENT_RUNS: Concurrent runs one process takes; 0 or none is unlimited (default: 24)
    OMNICOREAGENT_SERVE_RUN_ADMISSION_WAIT: Seconds a request waits for a run slot before a 503 (default: 5)
    OMNICOREAGENT_SERVE_TRUSTED_PROXIES: Comma-separated proxies whose X-Forwarded-For is trusted, by address or by host name (default: none)
    OMNICOREAGENT_SERVE_WATCHDOG_SECONDS: End the process when its event loop stands still this long; 0 is never (default: 0)
    OMNICOREAGENT_BACKGROUND_ENABLED: Enable background APIs (default: true)
    OMNICOREAGENT_BACKGROUND_AGENT_ID: Agent id used for the served agent (default: default)
    OMNICOREAGENT_BACKGROUND_TASK_STORE: Task store backend (default: in_memory)
    OMNICOREAGENT_BACKGROUND_TASK_STORE_URL: SQL or Redis task-store URL
    OMNICOREAGENT_BACKGROUND_TASK_STORE_URI: MongoDB task-store URI
    OMNICOREAGENT_BACKGROUND_TASK_STORE_DATABASE: MongoDB task-store database
    OMNICOREAGENT_BACKGROUND_TASK_STORE_PREFIX: Redis task-store key prefix
    OMNICOREAGENT_BACKGROUND_TASK_STORE_COLLECTION_PREFIX: MongoDB collection prefix
    OMNICOREAGENT_BACKGROUND_TASK_STORE_CONNECT_TIMEOUT: Backend connect timeout
    OMNICOREAGENT_BACKGROUND_RUN_HISTORY_DAYS: Remove background runs this many days after they ended (default: keep all)
    OMNICOREAGENT_BACKGROUND_START_WORKER: Start scheduler/worker loop (default: true)

Priority: Environment variables ALWAYS override code values.
"""

import os
from pathlib import Path
from typing import Any, Optional
from pydantic import BaseModel, ConfigDict, Field, model_validator

_VALID_LOG_LEVELS = {"CRITICAL", "ERROR", "WARNING", "INFO", "DEBUG", "TRACE"}


def _get_env(prefix: str, key: str) -> Optional[str]:
    """Get a prefixed environment variable. Returns None if not set."""
    val = os.environ.get(f"{prefix}_{key}")
    return val if val is not None and val != "" else None


def _get_env_bool(prefix: str, key: str) -> Optional[bool]:
    """Get boolean environment variable. Returns None if not set."""
    val = _get_env(prefix, key)
    if val is None:
        return None
    normalized = val.lower()
    if normalized in ("true", "1", "yes", "on"):
        return True
    if normalized in ("false", "0", "no", "off"):
        return False
    raise ValueError(f"{prefix}_{key} must be a boolean value")


def _get_env_int(prefix: str, key: str) -> Optional[int]:
    """Get integer environment variable. Returns None if not set."""
    val = _get_env(prefix, key)
    if val is None:
        return None
    try:
        return int(val)
    except ValueError:
        raise ValueError(f"{prefix}_{key} must be an integer") from None


def _get_env_float(prefix: str, key: str) -> Optional[float]:
    """Get float environment variable. Returns None if not set."""
    val = _get_env(prefix, key)
    if val is None:
        return None
    try:
        return float(val)
    except ValueError:
        raise ValueError(f"{prefix}_{key} must be a number") from None


def _get_env_list(prefix: str, key: str) -> Optional[list[str]]:
    """Get list from comma-separated environment variable. Returns None if not set."""
    val = _get_env(prefix, key)
    if val is None:
        return None
    return [item.strip() for item in val.split(",") if item.strip()]


def _read_token_file(path: str) -> str:
    """The token from a file, as Docker and Kubernetes hand over secrets: a value
    in the environment can be read by anyone who may inspect the container.

    An empty or unreadable file is an error, never a server without a token."""
    name = "OMNICOREAGENT_SERVE_AUTH_TOKEN_FILE"
    try:
        token = Path(path).read_text(encoding="utf-8").strip()
    except (OSError, UnicodeDecodeError) as exc:
        reason = getattr(exc, "strerror", None) or type(exc).__name__
        raise ValueError(f"{name}: can't read {path}: {reason}") from None
    if not token:
        raise ValueError(f"{name}: {path} is empty")
    return token


def normalize_api_prefix(value: str | None) -> str:
    """Normalize a FastAPI router prefix from code or environment."""
    prefix = (value or "").strip()
    if prefix in {"", "/"}:
        return ""
    if any(char.isspace() for char in prefix):
        raise ValueError("OMNICOREAGENT_SERVE_API_PREFIX must not contain whitespace")
    if not prefix.startswith("/"):
        prefix = f"/{prefix}"
    return prefix.rstrip("/")


def validate_server_bind_config(*, host: str, port: int, workers: int) -> None:
    """Validate server bind values used by config and runtime overrides."""
    if not host or not host.strip():
        raise ValueError("OMNICOREAGENT_SERVE_HOST must not be empty")
    if port < 1 or port > 65535:
        raise ValueError("OMNICOREAGENT_SERVE_PORT must be between 1 and 65535")
    if workers != 1:
        raise ValueError(
            "OMNICOREAGENT_SERVE_WORKERS must be 1 for direct OmniServe. "
            "Run multiple OmniServe processes behind a process manager for "
            "horizontal scaling."
        )


class OmniServeConfig(BaseModel):
    """
    Configuration for OmniServe server.

    OMNICOREAGENT_SERVE_* and OMNICOREAGENT_BACKGROUND_* environment variables
    ALWAYS override code values. For example, if
    OMNICOREAGENT_SERVE_PORT=9000 is set, it overrides port=8000 in code.
    """

    # Server settings
    host: str = Field(default="0.0.0.0", description="Host to bind the server to")
    port: int = Field(default=8000, description="Port to bind the server to")
    workers: int = Field(
        default=1,
        description="Worker processes. Direct OmniServe requires one process.",
    )

    # API settings
    api_prefix: str = Field(default="", description="API path prefix (e.g., '/api/v1')")
    enable_docs: bool = Field(default=True, description="Enable Swagger UI at /docs")
    # Paths the application serves without a token (its pages): exact paths,
    # or a directory with a trailing "/*".
    public_paths: list[str] = Field(default_factory=list, description="Paths that need no token")
    enable_redoc: bool = Field(default=True, description="Enable ReDoc at /redoc")

    # CORS settings
    cors_enabled: bool = Field(default=True, description="Enable CORS middleware")
    model_config = ConfigDict(extra="allow")

    cors_origins: list[str] = Field(
        default_factory=lambda: ["*"], description="Allowed CORS origins"
    )
    cors_methods: list[str] = Field(
        default_factory=lambda: ["*"], description="Allowed CORS methods"
    )
    cors_headers: list[str] = Field(
        default_factory=lambda: ["*"], description="Allowed CORS headers"
    )
    # Off by default, and never with any origin ("*"): open CORS with
    # credentials let any web page read a server running without a token
    # (the rc7 security review).
    cors_credentials: bool = Field(
        default=False, description="Allow credentials in CORS (explicit origins only)"
    )

    # Authentication
    auth_enabled: bool = Field(default=False, description="Enable Bearer token auth")
    auth_token: Optional[str] = Field(
        default=None, description="Bearer token for authentication"
    )

    # Logging
    request_logging: bool = Field(default=True, description="Log incoming requests")
    log_level: str = Field(default="INFO", description="Logging level")

    # Timeouts
    request_timeout: int = Field(default=300, description="Request timeout in seconds")

    # Rate limiting
    rate_limit_enabled: bool = Field(default=False, description="Enable rate limiting")
    rate_limit_requests: int = Field(
        default=100, description="Max requests per time window"
    )
    rate_limit_window: int = Field(
        default=60, description="Rate limit time window in seconds"
    )
    # Proxies in front of the server, by address or by host name (a container's
    # address changes). X-Forwarded-For is read only from these: any client can send it, and a rotated one never
    # tripped the limit (the rc7 security review).
    trusted_proxies: list[str] = Field(
        default_factory=list,
        description="Proxy addresses whose X-Forwarded-For is trusted",
    )

    # Admission: how many runs one process takes at once. None means the
    # default, 24, the knee measured on a server; 0 means unlimited. A request over
    # the limit waits this long for a slot, then gets 503 with Retry-After
    # (the support desk ramp, 2026-10-07).
    max_concurrent_runs: int | None = Field(
        default=None,
        description="Concurrent runs per process; None uses the default of 24, 0 is unlimited",
    )
    run_admission_wait_seconds: float = Field(
        default=5.0, description="Seconds a request waits for a run slot before a 503"
    )

    # Background execution
    background_enabled: bool = Field(
        default=True, description="Expose background execution endpoints"
    )
    background_agent_id: str = Field(
        default="default", description="Agent id used for the served agent"
    )
    background_task_store: str | dict[str, Any] | None = Field(
        default="in_memory", description="Background task store backend or config"
    )
    background_task_store_url: str | None = Field(
        default=None, description="SQL or Redis task store URL for background execution"
    )
    background_task_store_uri: str | None = Field(
        default=None, description="MongoDB task store URI for background execution"
    )
    background_task_store_database: str | None = Field(
        default=None, description="MongoDB task store database"
    )
    background_task_store_prefix: str | None = Field(
        default=None, description="Redis task store key prefix"
    )
    background_task_store_collection_prefix: str | None = Field(
        default=None, description="MongoDB task store collection prefix"
    )
    background_task_store_connect_timeout: float | None = Field(
        default=None, description="Task store backend connect timeout"
    )
    background_run_history_days: int | None = Field(
        default=None,
        ge=1,
        description="Days a finished background run is kept; None keeps them all",
    )
    background_start_worker: bool = Field(
        default=True,
        description="Start the background scheduler/worker during OmniServe lifespan",
    )

    # Orphaned runs. A run whose process died stays `running` with a lapsed
    # lease; with the sweep on (the default) the server resumes such runs of
    # its agent by itself, instead of waiting for someone to call `resume`.
    orphan_sweep_enabled: bool = Field(
        default=True,
        description="Resume this agent's runs whose process died (lapsed lease)",
    )
    orphan_sweep_interval_seconds: float = Field(
        default=30.0,
        description="Seconds between sweeps for orphaned runs (each wait varies by up to 25%)",
    )
    orphan_sweep_decided_grace_seconds: float = Field(
        default=30.0,
        description=(
            "Seconds a run waits after its approval or budget decision before the sweep "
            "resumes it for a client that never did"
        ),
    )
    orphan_sweep_max_concurrent: int = Field(
        default=2, description="Recovered runs this server resumes at once"
    )
    orphan_sweep_max_recoveries: int = Field(
        default=3,
        description="Recoveries of one run before it is ended failed instead",
    )

    # A server whose event loop stands still answers nobody and never exits, so
    # nothing starts it again. Off in code, where a debugger may hold the loop;
    # the self-hosting setup turns it on.
    watchdog_seconds: float = Field(
        default=0,
        ge=0,
        description="End the process when its event loop stands still this long; 0 is never",
    )

    @model_validator(mode="after")
    def apply_env_overrides(self) -> "OmniServeConfig":
        """
        Apply environment variable overrides AFTER initial values are set.

        Environment variables always take priority over code-defined values.
        """
        # Server settings
        serve_prefix = "OMNICOREAGENT_SERVE"
        background_prefix = "OMNICOREAGENT_BACKGROUND"

        if (val := _get_env(serve_prefix, "HOST")) is not None:
            self.host = val
        if (val := _get_env_int(serve_prefix, "PORT")) is not None:
            self.port = val
        if (val := _get_env_int(serve_prefix, "WORKERS")) is not None:
            self.workers = val

        # API settings
        if (val := _get_env(serve_prefix, "API_PREFIX")) is not None:
            self.api_prefix = val
        if (val := _get_env_bool(serve_prefix, "ENABLE_DOCS")) is not None:
            self.enable_docs = val
        if (val := _get_env_bool(serve_prefix, "ENABLE_REDOC")) is not None:
            self.enable_redoc = val

        # CORS settings
        if (val := _get_env_bool(serve_prefix, "CORS_ENABLED")) is not None:
            self.cors_enabled = val
        if (val := _get_env_list(serve_prefix, "CORS_ORIGINS")) is not None:
            self.cors_origins = val
        if (val := _get_env_list(serve_prefix, "CORS_METHODS")) is not None:
            self.cors_methods = val
        if (val := _get_env_list(serve_prefix, "CORS_HEADERS")) is not None:
            self.cors_headers = val
        if (val := _get_env_bool(serve_prefix, "CORS_CREDENTIALS")) is not None:
            self.cors_credentials = val

        # Authentication
        if (val := _get_env_bool(serve_prefix, "AUTH_ENABLED")) is not None:
            self.auth_enabled = val
        if (val := _get_env(serve_prefix, "AUTH_TOKEN")) is not None:
            self.auth_token = val
        elif (val := _get_env(serve_prefix, "AUTH_TOKEN_FILE")) is not None:
            self.auth_token = _read_token_file(val)

        # Logging
        if (val := _get_env_bool(serve_prefix, "REQUEST_LOGGING")) is not None:
            self.request_logging = val
        if (val := _get_env(serve_prefix, "LOG_LEVEL")) is not None:
            self.log_level = val

        # Timeouts
        if (val := _get_env_int(serve_prefix, "REQUEST_TIMEOUT")) is not None:
            self.request_timeout = val

        # Rate limiting
        if (val := _get_env_bool(serve_prefix, "RATE_LIMIT_ENABLED")) is not None:
            self.rate_limit_enabled = val
        if (val := _get_env_int(serve_prefix, "RATE_LIMIT_REQUESTS")) is not None:
            self.rate_limit_requests = val
        if (val := _get_env_int(serve_prefix, "RATE_LIMIT_WINDOW")) is not None:
            self.rate_limit_window = val
        if (val := _get_env_list(serve_prefix, "TRUSTED_PROXIES")) is not None:
            self.trusted_proxies = val

        # Admission
        if (val := _get_env(serve_prefix, "MAX_CONCURRENT_RUNS")) is not None:
            if val.strip().lower() in {"none", "unlimited"}:
                self.max_concurrent_runs = 0
            else:
                try:
                    self.max_concurrent_runs = int(val)
                except ValueError:
                    raise ValueError(
                        "OMNICOREAGENT_SERVE_MAX_CONCURRENT_RUNS must be an "
                        "integer, 0 or none"
                    ) from None
        if (val := _get_env_float(serve_prefix, "RUN_ADMISSION_WAIT")) is not None:
            self.run_admission_wait_seconds = val

        # Background execution
        if (val := _get_env_bool(background_prefix, "ENABLED")) is not None:
            self.background_enabled = val
        if (val := _get_env(background_prefix, "AGENT_ID")) is not None:
            self.background_agent_id = val
        if (val := _get_env(background_prefix, "TASK_STORE")) is not None:
            self.background_task_store = val
        if (val := _get_env(background_prefix, "TASK_STORE_URL")) is not None:
            self.background_task_store_url = val
        if (val := _get_env(background_prefix, "TASK_STORE_URI")) is not None:
            self.background_task_store_uri = val
        if (val := _get_env(background_prefix, "TASK_STORE_DATABASE")) is not None:
            self.background_task_store_database = val
        if (val := _get_env(background_prefix, "TASK_STORE_PREFIX")) is not None:
            self.background_task_store_prefix = val
        if (val := _get_env(background_prefix, "TASK_STORE_COLLECTION_PREFIX")) is not None:
            self.background_task_store_collection_prefix = val
        if (val := _get_env_float(background_prefix, "TASK_STORE_CONNECT_TIMEOUT")) is not None:
            self.background_task_store_connect_timeout = val
        if (val := _get_env_int(background_prefix, "RUN_HISTORY_DAYS")) is not None:
            self.background_run_history_days = val
        if (val := _get_env_bool(background_prefix, "START_WORKER")) is not None:
            self.background_start_worker = val

        # Orphaned runs
        if (val := _get_env_bool(serve_prefix, "ORPHAN_SWEEP_ENABLED")) is not None:
            self.orphan_sweep_enabled = val
        if (val := _get_env_float(serve_prefix, "ORPHAN_SWEEP_INTERVAL_SECONDS")) is not None:
            self.orphan_sweep_interval_seconds = val
        if (val := _get_env_float(serve_prefix, "ORPHAN_SWEEP_DECIDED_GRACE_SECONDS")) is not None:
            self.orphan_sweep_decided_grace_seconds = val
        if (val := _get_env_int(serve_prefix, "ORPHAN_SWEEP_MAX_CONCURRENT")) is not None:
            self.orphan_sweep_max_concurrent = val
        if (val := _get_env_int(serve_prefix, "ORPHAN_SWEEP_MAX_RECOVERIES")) is not None:
            self.orphan_sweep_max_recoveries = val
        if (val := _get_env_float(serve_prefix, "WATCHDOG_SECONDS")) is not None:
            self.watchdog_seconds = val

        self.api_prefix = normalize_api_prefix(self.api_prefix)
        self.log_level = self.log_level.upper()
        self._validate_server_config()
        self._validate_log_level()
        self._validate_auth_config()
        self._validate_rate_limit_config()
        self._validate_admission_config()
        self._validate_orphan_sweep_config()
        if self.watchdog_seconds < 0:
            raise ValueError("OMNICOREAGENT_SERVE_WATCHDOG_SECONDS must be 0 (never) or more")
        return self

    def _validate_server_config(self) -> None:
        validate_server_bind_config(
            host=self.host,
            port=self.port,
            workers=self.workers,
        )

    def _validate_log_level(self) -> None:
        if self.log_level not in _VALID_LOG_LEVELS:
            allowed = ", ".join(sorted(_VALID_LOG_LEVELS))
            raise ValueError(
                f"OMNICOREAGENT_SERVE_LOG_LEVEL must be one of: {allowed}"
            )

    def _validate_auth_config(self) -> None:
        if self.auth_enabled and not _has_value(self.auth_token):
            raise ValueError(
                "OMNICOREAGENT_SERVE_AUTH_TOKEN is required when "
                "OMNICOREAGENT_SERVE_AUTH_ENABLED=true"
            )

    def _validate_orphan_sweep_config(self) -> None:
        if not self.orphan_sweep_enabled:
            return
        if self.orphan_sweep_interval_seconds <= 0:
            raise ValueError(
                "OMNICOREAGENT_SERVE_ORPHAN_SWEEP_INTERVAL_SECONDS must be greater "
                "than 0 when the orphan sweep is enabled"
            )
        if self.orphan_sweep_decided_grace_seconds < 0:
            raise ValueError(
                "OMNICOREAGENT_SERVE_ORPHAN_SWEEP_DECIDED_GRACE_SECONDS must be 0 or more"
            )
        if self.orphan_sweep_max_concurrent < 1:
            raise ValueError(
                "OMNICOREAGENT_SERVE_ORPHAN_SWEEP_MAX_CONCURRENT must be at least 1"
            )
        if self.orphan_sweep_max_recoveries < 1:
            raise ValueError(
                "OMNICOREAGENT_SERVE_ORPHAN_SWEEP_MAX_RECOVERIES must be at least 1"
            )

    def _validate_rate_limit_config(self) -> None:
        if not self.rate_limit_enabled:
            return
        if self.rate_limit_requests < 1:
            raise ValueError(
                "OMNICOREAGENT_SERVE_RATE_LIMIT_REQUESTS must be at least 1 "
                "when rate limiting is enabled"
            )
        if self.rate_limit_window < 1:
            raise ValueError(
                "OMNICOREAGENT_SERVE_RATE_LIMIT_WINDOW must be at least 1 "
                "when rate limiting is enabled"
            )

    def _validate_admission_config(self) -> None:
        if self.max_concurrent_runs is not None and self.max_concurrent_runs < 0:
            raise ValueError(
                "OMNICOREAGENT_SERVE_MAX_CONCURRENT_RUNS must be 0 (unlimited) "
                "or a positive number"
            )
        if self.run_admission_wait_seconds < 0:
            raise ValueError(
                "OMNICOREAGENT_SERVE_RUN_ADMISSION_WAIT must not be negative"
            )

    @classmethod
    def from_env(cls) -> "OmniServeConfig":
        """Create config from environment variables only."""
        return cls()

    def background_task_store_config(self) -> str | dict[str, Any] | None:
        """Return normalized task-store config for BackgroundAgentManager."""
        if isinstance(self.background_task_store, dict):
            return self.background_task_store
        backend = self.background_task_store or "in_memory"
        if self.background_task_store_uri:
            if backend not in {"in_memory", "mongodb"}:
                raise ValueError(
                    "OMNICOREAGENT_BACKGROUND_TASK_STORE_URI can only be used "
                    "with the MongoDB background task store"
                )
            return {
                "backend": "mongodb",
                "uri": self.background_task_store_uri,
                "database": self.background_task_store_database or "omnicoreagent",
                "collection_prefix": self.background_task_store_collection_prefix,
                "connect_timeout": self.background_task_store_connect_timeout,
            }
        if self.background_task_store_url:
            if backend == "in_memory":
                backend = "sql"
            if backend not in {"sql", "redis"}:
                raise ValueError(
                    "OMNICOREAGENT_BACKGROUND_TASK_STORE_URL can only be used "
                    "with the SQL or Redis background task store"
                )
            return {
                "backend": backend,
                "url": self.background_task_store_url,
                "prefix": self.background_task_store_prefix,
                "connect_timeout": self.background_task_store_connect_timeout,
            }
        if self.background_task_store == "mongodb":
            raise ValueError(
                "MongoDB background task store requires "
                "OMNICOREAGENT_BACKGROUND_TASK_STORE_URI"
            )
        if self.background_task_store == "redis":
            raise ValueError(
                "Redis background task store requires "
                "OMNICOREAGENT_BACKGROUND_TASK_STORE_URL"
            )
        return self.background_task_store


def _has_value(value: str | None) -> bool:
    return value is not None and value.strip() != ""
