"""
OmniServe CLI - Command-line interface for quick server deployment.

Usage:
    omniserve run --agent path/to/agent.py --port 8000
    omniserve quickstart --provider gemini --model gemini-3.8-flash
    omniserve config --show
"""

import os
import re
import shlex
import sys
import importlib.util
from collections.abc import Sequence
from dataclasses import dataclass, field
from importlib.metadata import PackageNotFoundError, version
from pathlib import Path
from typing import Any, Optional

import click

from .compose import AGENT_UID, COMPOSE_HEADER, compose_file, env_file, project_name, quoted


def _package_version() -> str:
    try:
        return version("omnicoreagent")
    except PackageNotFoundError:
        return "0+unknown"


@dataclass
class LoadedAgentFile:
    """What an agent file defines: the agent, and optionally its own routes
    (``router`` or ``routers``), the paths they serve without a token
    (``public_paths``), and who is asking (``identify(request)``)."""

    agent: Any
    routers: list[Any] = field(default_factory=list)
    public_paths: list[str] = field(default_factory=list)
    identify: Any = None


def load_agent_file(path: str) -> LoadedAgentFile:
    module = _load_module(path)
    if hasattr(module, "agent"):
        agent = module.agent
    elif hasattr(module, "create_agent"):
        agent = module.create_agent()
    else:
        raise click.ClickException(
            "Agent file must define an 'agent' variable or 'create_agent()' function"
        )
    routers = list(getattr(module, "routers", None) or [])
    if getattr(module, "router", None) is not None:
        routers.insert(0, module.router)
    public_paths = [str(path) for path in (getattr(module, "public_paths", None) or [])]
    return LoadedAgentFile(
        agent=agent,
        routers=routers,
        public_paths=public_paths,
        identify=getattr(module, "identify", None),
    )


def _load_agent_from_file(path: str):
    """Load an agent from a Python file (the agent alone)."""
    return load_agent_file(path).agent


def _load_module(path: str):
    """
    Load an agent module from a Python file.

    The file should define an `agent` variable or an `create_agent()` function.
    """
    file_path = Path(path).resolve()
    if not file_path.exists():
        raise click.ClickException(f"Agent file not found: {path}")

    # Load the module
    spec = importlib.util.spec_from_file_location("agent_module", file_path)
    if spec is None or spec.loader is None:
        raise click.ClickException(f"Failed to load module from: {path}")

    module = importlib.util.module_from_spec(spec)
    sys.modules["agent_module"] = module

    # Add the file's directory to path for relative imports
    sys.path.insert(0, str(file_path.parent))

    try:
        spec.loader.exec_module(module)
    except Exception as e:
        raise click.ClickException(f"Error loading agent file: {e}")
    return module


def _echo_features(config: Any, agent: Any) -> None:
    """What the server is running with, from the configuration and not from the
    flags: quickstart said that auth was off while OMNICOREAGENT_SERVE_AUTH_ENABLED
    had turned it on (2027-01-02)."""
    auth = (
        "✓ (Bearer token)"
        if config.auth_enabled
        else "✗ (set OMNICOREAGENT_SERVE_AUTH_ENABLED=true and OMNICOREAGENT_SERVE_AUTH_TOKEN)"
    )
    limit = (
        f"✓ {config.rate_limit_requests} per {config.rate_limit_window} seconds"
        if config.rate_limit_enabled
        else "✗ (set OMNICOREAGENT_SERVE_RATE_LIMIT_ENABLED=true)"
    )
    click.echo("Features Enabled:")
    click.echo(f"  • Auth: {auth}")
    click.echo(f"  • Rate Limit: {limit}")
    click.echo(f"  • CORS: {config.cors_origins if config.cors_enabled else '✗'}")
    click.echo(f"  • Sessions and runs: {_memory_store_of(agent)}")
    background = (
        f"✓, task store: {_backend_of(config.background_task_store_config())}"
        if config.background_enabled
        else "✗"
    )
    click.echo(f"  • Background API: {background}")


def _memory_store_of(agent: Any) -> str:
    from omnicoreagent.core.runtime.construction import default_memory_store_type

    router = getattr(agent, "memory_router", None)
    # An agent that was given no store gets the default one when it starts.
    store = getattr(router, "memory_store_type", None) if router else default_memory_store_type()
    return "in_memory (a restart loses them)" if store == "in_memory" else str(store or "its own store")


def _backend_of(task_store: Any) -> str:
    backend = task_store.get("backend") if isinstance(task_store, dict) else task_store
    return str(backend or "in_memory")


@click.group()
@click.version_option(version=_package_version(), prog_name="omniserve")
def cli():
    """OmniServe - Production-ready API server for AI agents.

    Deploy OmniCoreAgent as a REST/SSE API with a single command.
    """
    pass


@cli.command()
@click.option(
    "--agent",
    "-a",
    type=click.Path(exists=True),
    help="Path to Python file containing the agent",
)
@click.option("--host", "-h", default=None, help="Host to bind to (default: 0.0.0.0)")
@click.option(
    "--port", "-p", default=None, type=int, help="Port to bind to (default: 8000)"
)
@click.option(
    "--workers",
    "-w",
    default=1,
    type=int,
    help="Worker processes. Direct OmniServe requires 1.",
)
@click.option("--no-docs", is_flag=True, help="Disable Swagger UI")
@click.option("--cors-origins", default="*", help="Comma-separated CORS origins")
@click.option("--auth-token", default=None, help="Enable auth with this token")
@click.option(
    "--rate-limit", default=None, type=int, help="Rate limit (requests per minute)"
)
def run(
    agent: Optional[str],
    host: Optional[str],
    port: Optional[int],
    workers: int,
    no_docs: bool,
    cors_origins: str,
    auth_token: Optional[str],
    rate_limit: Optional[int],
):
    """Run an agent as an API server.

    Example:
        omniserve run --agent my_agent.py --port 8000
    """
    from omnicoreagent import OmniServe, OmniServeConfig

    if agent is None:
        raise click.ClickException(
            "Please specify an agent file with --agent or use 'omniserve quickstart'"
        )

    try:
        config = OmniServeConfig(
            host=host if host is not None else "0.0.0.0",
            port=port if port is not None else 8000,
            workers=workers,
            enable_docs=not no_docs,
            cors_origins=[o.strip() for o in cors_origins.split(",") if o.strip()],
            auth_enabled=auth_token is not None,
            auth_token=auth_token,
            rate_limit_enabled=rate_limit is not None,
            rate_limit_requests=rate_limit if rate_limit is not None else 100,
            rate_limit_window=60,
        )
        if config.background_enabled:
            # Checked now, with the rest of the config: it was checked only
            # when the server built its task store, as a raw traceback.
            config.background_task_store_config()
    except Exception as exc:
        raise click.ClickException(f"Invalid OmniServe config: {exc}") from exc

    # The port, before loading the agent, and held while it loads: loading
    # can take a minute; a taken port found only then left clients talking
    # to another server (the 0.5.0rc2 gate), and a port checked then let go
    # was taken by a second server starting meanwhile (the 0.5.0rc3 gate).
    from omnicoreagent.serve.server import bind_server_socket

    try:
        held = bind_server_socket(config.host, config.port)
    except OSError as exc:
        raise click.ClickException(exc.strerror or str(exc)) from exc

    # Load the agent after config validation so invalid serving config fails first.
    click.echo(f"📦 Loading agent from: {agent}")
    loaded = load_agent_file(agent)
    loaded_agent = loaded.agent
    click.echo(f"✅ Loaded agent: {loaded_agent.name}")
    if loaded.routers:
        click.echo(
            f"   with {len(loaded.routers)} router(s) of its own; "
            f"public: {', '.join(loaded.public_paths) or 'none'}"
        )

    # Start server
    click.echo("")
    click.echo("=" * 50)
    click.echo("OmniServe")
    click.echo(f"OmniCoreAgent {_package_version()}")
    click.echo("=" * 50)
    click.echo(f"Agent: {loaded_agent.name}")
    click.echo(f"Server: http://{config.host}:{config.port}")
    if config.enable_docs:
        click.echo(f"Docs: http://{config.host}:{config.port}/docs")
    click.echo(f"Metrics: http://{config.host}:{config.port}/prometheus")
    click.echo("")
    _echo_features(config, loaded_agent)
    click.echo("")
    click.echo(
        "💡 Available options: --auth-token, --rate-limit, --cors-origins, --no-docs"
    )
    click.echo("   Run 'omniserve run --help' for all options")
    click.echo("=" * 50)
    click.echo("")

    server = OmniServe(
        loaded_agent,
        config=config,
        routers=loaded.routers,
        public_paths=loaded.public_paths,
        identify=loaded.identify,
    )
    server.start(sock=held)


@cli.command()
@click.option(
    "--provider",
    "-p",
    default="openai",
    help="LLM provider (openai, anthropic, gemini, groq, mistral, deepseek, openrouter, azure, ollama)",
)
@click.option("--model", "-m", default="gpt-5.4-mini", help="Model name")
@click.option("--name", "-n", default="QuickAgent", help="Agent name")
@click.option(
    "--instruction",
    "-i",
    default="You are a helpful AI assistant.",
    help="System instruction",
)
@click.option("--port", default=8000, type=int, help="Port to bind to")
@click.option("--host", default="0.0.0.0", help="Host to bind to")
def quickstart(
    provider: str,
    model: str,
    name: str,
    instruction: str,
    port: int,
    host: str,
):
    """Start a quick agent server without writing any code.

    Example:
        omniserve quickstart --provider openai --model gpt-5.4 --port 8000
    """
    from omnicoreagent import OmniCoreAgent, OmniServe, OmniServeConfig

    try:
        config = OmniServeConfig(
            host=host,
            port=port,
            enable_docs=True,
            cors_origins=["*"],
        )
    except Exception as exc:
        raise click.ClickException(f"Invalid OmniServe config: {exc}") from exc

    click.echo(f"🚀 Creating {provider}/{model} agent...")

    # Create agent after config validation so invalid serving config fails first.
    agent = OmniCoreAgent(
        name=name,
        system_instruction=instruction,
        model_config={
            "provider": provider,
            "model": model,
        },
        debug=False,
    )

    click.echo("")
    click.echo("=" * 50)
    click.echo("OmniServe Quickstart")
    click.echo(f"OmniCoreAgent {_package_version()}")
    click.echo("=" * 50)
    click.echo(f"Agent: {name}")
    click.echo(f"Model: {provider}/{model}")
    click.echo(f"Server: http://{config.host}:{config.port}")
    click.echo(f"Docs: http://{config.host}:{config.port}/docs")
    click.echo(f"Metrics: http://{config.host}:{config.port}/prometheus")
    click.echo("")
    _echo_features(config, agent)
    click.echo("")
    click.echo("💡 For more control, use 'omniserve run --agent my_agent.py'")
    click.echo("   Options: --auth-token, --rate-limit, --cors-origins")
    click.echo("=" * 50)
    click.echo("")
    click.echo("Test with:")
    click.echo(f"  curl -X POST http://{config.host}:{config.port}/run/sync \\")
    click.echo('    -H "Content-Type: application/json" \\')
    click.echo('    -d \'{"query": "Hello!"}\'')
    click.echo("")

    server = OmniServe(agent, config=config)
    server.start()


@cli.command("config")
@click.option(
    "--show", is_flag=True, help="Show current configuration from environment"
)
@click.option("--env-example", is_flag=True, help="Print example shell environment")
def config_cmd(show: bool, env_example: bool):
    """View or generate configuration.

    Example:
        omniserve config --show
        eval "$(omniserve config --env-example)"
    """
    from omnicoreagent.serve import OmniServeConfig

    if env_example:
        click.echo("""# OmniCoreAgent / OmniServe
# Most local runs need only the model key.
export LLM_API_KEY=your_api_key_here

# Optional server overrides
# export OMNICOREAGENT_SERVE_PORT=8000
# export OMNICOREAGENT_SERVE_HOST=0.0.0.0
# export OMNICOREAGENT_SERVE_AUTH_ENABLED=true
# export OMNICOREAGENT_SERVE_AUTH_TOKEN=change-me
# export OMNICOREAGENT_SERVE_RATE_LIMIT_ENABLED=true
# export OMNICOREAGENT_SERVE_RATE_LIMIT_REQUESTS=100
# Concurrent runs per process (default 24; 0 or none is unlimited)
# export OMNICOREAGENT_SERVE_MAX_CONCURRENT_RUNS=32

# Optional background task persistence
# Background APIs and the worker are enabled by default with in-memory task state.
# Use SQL, Redis, or MongoDB when task control-plane state must survive restarts.
# Choose one backend:
#
# SQL / SQLite
# export OMNICOREAGENT_BACKGROUND_TASK_STORE=sql
# export OMNICOREAGENT_BACKGROUND_TASK_STORE_URL=sqlite:///.omnicoreagent/background.db
#
# Redis
# export OMNICOREAGENT_BACKGROUND_TASK_STORE=redis
# export OMNICOREAGENT_BACKGROUND_TASK_STORE_URL=redis://localhost:6379/0
#
# MongoDB
# export OMNICOREAGENT_BACKGROUND_TASK_STORE=mongodb
# export OMNICOREAGENT_BACKGROUND_TASK_STORE_URI=mongodb://localhost:27017
# export OMNICOREAGENT_BACKGROUND_TASK_STORE_DATABASE=omnicoreagent
""")
        return

    if show:
        config = OmniServeConfig.from_env()
        click.echo("Current OmniServe Configuration:")
        click.echo("-" * 40)
        for key, value in config.model_dump().items():
            # Mask auth token
            if key == "auth_token" and value:
                value = value[:4] + "****" + value[-4:] if len(value) > 8 else "****"
            click.echo(f"  {key}: {value}")
        return

    click.echo("Use --show to view current config or --env-example for template")


def _agent_path_for_dockerfile(file_path: str, project_root: Path) -> str:
    """Return the in-container agent path for a file inside the build context."""
    resolved_agent_path = Path(file_path).resolve()
    resolved_project_root = project_root.resolve()

    try:
        relative_path = resolved_agent_path.relative_to(resolved_project_root)
    except ValueError as exc:
        raise click.ClickException(
            "Agent file must be inside the current Docker build context"
        ) from exc

    return f"/app/{relative_path.as_posix()}"


def _quote_docker_env_value(value: str) -> str:
    """Quote a Dockerfile ENV value while preserving ordinary path characters."""
    escaped = value.replace("\\", "\\\\").replace('"', '\\"')
    return f'"{escaped}"'


# Credential files, in any folder ("**/" because Docker applies a bare pattern
# only at the build context's root: the 0.5.0rc5 gate, an agent's app/.env went
# into the image).
_CREDENTIAL_PATTERNS = (
    "**/.env",
    "**/.env.*",
    "**/*.pem",
    "**/*.key",
    "**/*.p12",
    "**/id_rsa*",
    "**/id_ed25519*",
    "**/.netrc",
    "**/.npmrc",
    "**/.pypirc",
    "**/credentials*.json",
    "**/.aws",
    "**/.ssh",
)


def _workspace_ignore_pattern(cwd: Path) -> str:
    """The configured workspace folder, anchored at the build context's root.

    The 0.5.0 file left out every folder named ``workspace``, so a Python
    package of that name was missing from the image. Only the workspace the
    agent is configured to use is left out. One outside the build context
    (absolute, or ``..``) is not in it, so it needs no rule.
    """
    from omnicoreagent.core.workspace.config import DEFAULT_WORKSPACE_DIR

    configured = os.environ.get("OMNICOREAGENT_WORKSPACE_DIR") or DEFAULT_WORKSPACE_DIR
    try:
        relative = (cwd / configured).resolve().relative_to(cwd.resolve())
    except ValueError:
        return ""
    return f"/{relative.as_posix()}" if relative.parts else ""


def _dockerignore_content(cwd: Path) -> str:
    lines = [
        "# Written by omniserve generate-dockerfile: the image copies the build context.",
        "**/.git",
        "**/.venv",
        "**/venv",
        "**/__pycache__",
        "**/*.pyc",
        "**/.omnicoreagent",
        # A backup beside the code holds every conversation.
        "/backup",
        *_CREDENTIAL_PATTERNS,
    ]
    workspace = _workspace_ignore_pattern(cwd)
    if workspace:
        lines.append(workspace)
    return "\n".join(lines) + "\n"


def _install_line(extras: str = "serve") -> str:
    """The release that generated the Dockerfile, pinned (the 0.5.0rc3 gate: it
    installed whatever was newest). A development build is not on the index."""
    current = _package_version()
    advice = "# Add the extras your agent uses, e.g. [serve,postgres] for SQL memory.\n"
    if re.fullmatch(r"\d+\.\d+\.\d+((a|b|rc)\d+)?", current):
        return advice + f'RUN pip install --no-cache-dir "omnicoreagent[{extras}]=={current}"'
    return advice + (
        f"# Generated by development build {current}, which is not on the index;\n"
        "# pin the release you deploy.\n"
        f'RUN pip install --no-cache-dir "omnicoreagent[{extras}]"'
    )


# Chosen when the file is written, and not by a pattern that may match nothing:
# only newer builders accept that.
_REQUIREMENTS = """\
# The packages your own code needs.
COPY requirements*.txt /tmp/requirements/
RUN pip install --no-cache-dir -r /tmp/requirements/requirements.txt
"""
_NO_REQUIREMENTS = """\
# The packages your own code needs: write them in requirements.txt, and take the
# marks off these two lines.
# COPY requirements*.txt /tmp/requirements/
# RUN pip install --no-cache-dir -r /tmp/requirements/requirements.txt
"""


def _build_dockerfile_content(
    agent_path: str, extras: str = "serve", requirements: bool = False
) -> str:
    """Build the OmniServe Dockerfile content."""
    quoted_agent_path = _quote_docker_env_value(agent_path)
    return f"""FROM python:3.12-slim

ENV PYTHONUNBUFFERED=1 \\
    PIP_NO_CACHE_DIR=1 \\
    AGENT_PATH={quoted_agent_path} \\
    OMNICOREAGENT_WORKSPACE_BACKEND=local \\
    OMNICOREAGENT_WORKSPACE_DIR=/tmp/workspace

WORKDIR /app

# /data is for what must outlive the container: mount a volume there.
RUN useradd --create-home --uid {AGENT_UID} --shell /usr/sbin/nologin appuser \\
    && mkdir /data && chown appuser:appuser /data /app

{_install_line(extras)}

{_REQUIREMENTS if requirements else _NO_REQUIREMENTS}
COPY --chown=appuser:appuser . /app

USER appuser

EXPOSE 8000

HEALTHCHECK --interval=30s --timeout=5s --start-period=10s --retries=3 \\
    CMD ["python", "-P", "-m", "omnicoreagent._healthcheck", "/health"]

# exec: without it the shell got Docker's stop signal and kept it, so every stop
# was a kill, ten seconds later, of whatever the agent was doing.
CMD ["sh", "-c", "exec omniserve run --agent \\"$AGENT_PATH\\""]
"""


def _docker_run_lines(image_name: str, env_vars: Sequence[str]) -> list[str]:
    """Return a copy-pasteable docker run command."""
    lines = ["   docker run -p 8000:8000 \\"]
    for env_var in env_vars:
        lines.append(f"     -e {env_var} \\")
    lines.append(f"     {image_name}")
    return lines


def _docker_build_command(dockerfile_path: Path, project_root: Path) -> str:
    """Return a build command that uses the generated Dockerfile."""
    try:
        relative_dockerfile = dockerfile_path.resolve().relative_to(
            project_root.resolve()
        )
    except ValueError:
        return f"docker build -f {dockerfile_path} -t omnicoreagent-serve ."

    if relative_dockerfile == Path("Dockerfile"):
        return "docker build -t omnicoreagent-serve ."
    return f"docker build -f {relative_dockerfile.as_posix()} -t omnicoreagent-serve ."


@cli.command("generate-dockerfile")
@click.option(
    "--file",
    "-f",
    "file_path",
    type=click.Path(exists=True),
    help="Path to your agent Python file",
)
@click.option(
    "--output-dir", "-o", default=".", help="Output directory for generated files"
)
@click.option(
    "--compose",
    is_flag=True,
    help="Also write compose.yaml and .env: the agent with PostgreSQL, saved files and a login token",
)
def generate_dockerfile(file_path: str, output_dir: str, compose: bool):
    """Generate a Dockerfile for deploying your agent.

    Works both locally and on cloud platforms (Cloud Run, AWS Fargate, Railway).
    - Copies the project into the image, except what the .dockerignore it writes
      leaves out (.env files, keys, virtual environments, the workspace)
    - Installs your requirements.txt, when there is one
    - Uses environment variables for configuration

    With --compose, `docker compose up -d --wait` then starts the agent with a
    database, its files on a volume and a login token.

    Example:
        omniserve generate-dockerfile --file my_agent.py --compose
    """
    from rich.console import Console

    console = Console()
    console.print("[bold blue]OmniServe Cloud Deployment Generator[/bold blue]")
    console.print(
        "Generates a cloud-ready Dockerfile for Cloud Run, AWS Fargate, Railway.\n"
    )

    if not file_path:
        raise click.ClickException("Please specify agent file with --file")

    agent_path = _agent_path_for_dockerfile(file_path, Path.cwd())
    out_path = Path(output_dir).resolve()
    if compose:
        _refuse_beside_another_compose_file(out_path)
    out_path.mkdir(parents=True, exist_ok=True)

    dockerfile_content = _build_dockerfile_content(
        agent_path,
        extras="serve,postgres" if compose else "serve",
        requirements=(Path.cwd() / "requirements.txt").is_file(),
    )

    dockerfile_path = out_path / "Dockerfile"
    if dockerfile_path.exists() and dockerfile_path.read_text(encoding="utf-8") != dockerfile_content:
        kept, number = out_path / "Dockerfile.old", 2
        while kept.exists():
            kept, number = out_path / f"Dockerfile.old{number}", number + 1
        dockerfile_path.replace(kept)
        console.print(f"[yellow]The Dockerfile that was here is now {kept.name}[/yellow]")
    dockerfile_path.write_text(dockerfile_content, encoding="utf-8")

    console.print(f"\n[bold green]✓ Generated {dockerfile_path}[/bold green]")
    console.print(f"[dim]Agent path inside image: {agent_path}[/dim]")

    # The image copies the whole build context: without this, the .env that
    # holds LLM_API_KEY went into it (the 0.5.0rc4 gate).
    ignore_path = Path.cwd() / ".dockerignore"
    if not ignore_path.exists():
        ignore_path.write_text(_dockerignore_content(Path.cwd()), encoding="utf-8")
        console.print(f"[bold green]✓ Generated {ignore_path}[/bold green] (keeps .env and secrets out of the image)")
    elif not any(
        line.strip() in {"**/.env", "**/.env*"}
        for line in ignore_path.read_text(encoding="utf-8").splitlines()
    ):
        # ".env" alone matches only at the build context's root (the 0.5.0rc5
        # gate: an agent's app/.env went into the image).
        console.print(
            "[yellow]⚠ Your .dockerignore does not exclude .env in every folder: the image "
            "copies the build context, so a .env holding LLM_API_KEY would be in it. "
            "Add **/.env and **/.env.*[/yellow]"
        )

    if compose:
        _write_compose(console, out_path, Path.cwd(), dockerfile_path)
        return

    console.print("\n[bold]Next Steps:[/bold]")
    console.print("1. Build the image:")
    console.print(f"   {_docker_build_command(dockerfile_path, Path.cwd())}")

    console.print("\n2. Run with local workspace:")
    console.print(
        # By name: the value comes from your shell's environment, not the
        # command line (the 0.5.0rc3 gate).
        "   docker run -p 8000:8000 -e LLM_API_KEY omnicoreagent-serve"
    )

    console.print("\n   Or run with S3/R2 workspace persistence:")
    for line in _docker_run_lines(
        "omnicoreagent-serve",
        [
            "LLM_API_KEY",
            "OMNICOREAGENT_WORKSPACE_BACKEND=s3",
            "AWS_S3_BUCKET=your-bucket",
            "AWS_ACCESS_KEY_ID",
            "AWS_SECRET_ACCESS_KEY",
        ],
    ):
        console.print(line)

    console.print(
        "\n[yellow]⚠ Local workspace is ephemeral unless you mount a volume.[/yellow]"
    )


_COMPOSE_NAMES = ("compose.yaml", "compose.yml", "docker-compose.yaml", "docker-compose.yml")


def _refuse_beside_another_compose_file(out_path: Path) -> None:
    """Two Compose files in one folder: Compose takes compose.yaml and leaves the
    other without more than a warning."""
    for name in _COMPOSE_NAMES:
        path = out_path / name
        if path.exists() and not path.read_text(encoding="utf-8").startswith(COMPOSE_HEADER):
            raise click.ClickException(
                f"{path} is there already. Have the agent's files in a folder of their own: "
                "add --output-dir deploy"
            )


def _write_compose(console: Any, out_path: Path, project_root: Path, dockerfile: Path) -> None:
    """compose.yaml and .env beside the Dockerfile. Neither is ever replaced: they
    are for a person to edit, and .env may hold the key."""
    context = Path(os.path.relpath(project_root, out_path)).as_posix()
    up = "docker compose up -d --wait --build"
    contents = {
        "compose.yaml": compose_file(
            name=project_name(project_root.resolve().name),
            build={
                "context": quoted(context),
                "dockerfile": quoted(Path(os.path.relpath(dockerfile, project_root)).as_posix()),
            },
            up=up,
        ),
        ".env": env_file(),
    }
    for name, content in contents.items():
        path = out_path / name
        if path.exists():
            console.print(f"[yellow]{path} is already there, and was left as it is[/yellow]")
            if name == ".env" and re.search(r"^\s*(export\s+)?DATABASE_URL\s*=", path.read_text(encoding="utf-8"), re.M):
                console.print(
                    "[yellow]The DATABASE_URL in it is not used here: in the container, that name is "
                    "the PostgreSQL beside the agent. For another one, set OMNICOREAGENT_DATABASE_URL[/yellow]"
                )
            continue
        path.write_text(content, encoding="utf-8")
        if name == ".env":
            path.chmod(0o600)
        console.print(f"[bold green]✓ Generated {path}[/bold green]")

    steps = [
        f"Put your model key in {out_path / '.env'} (LLM_API_KEY=...). Keep that file out of git.",
        up,
        "docker compose exec agent cat /secrets/token   (the login token that was made for you)",
    ]
    if out_path != project_root.resolve():
        steps.insert(1, f"cd {shlex.quote(str(out_path))}")
    console.print("\n[bold]Next Steps:[/bold]")
    for number, step in enumerate(steps, 1):
        # soft_wrap and no markup: a command broken over two lines can't be pasted.
        console.print(f"{number}. {step}", soft_wrap=True, markup=False, highlight=False)


def main():
    """Entry point for the CLI."""
    cli()


if __name__ == "__main__":
    main()
