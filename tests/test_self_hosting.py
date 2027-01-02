"""One command hosts an agent: what it starts, and what it keeps closed.

These need no Docker. ``test_self_hosting_containers.py`` runs the setup itself.
"""

from __future__ import annotations

import json
import os
import shutil
import stat
import subprocess
import threading
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path

import pytest
import yaml
from click.testing import CliRunner

from omnicoreagent import MemoryRouter, OmniServeConfig, _healthcheck
from omnicoreagent.core.runtime import construction
from omnicoreagent.serve import cli as serve_cli
from omnicoreagent.serve.compose import env_file, project_name, repository_compose_file

ROOT = Path(__file__).resolve().parents[1]


@pytest.fixture(autouse=True)
def no_settings_of_this_machine(monkeypatch):
    for name in list(os.environ):
        if name.startswith("OMNICOREAGENT_SERVE_"):
            monkeypatch.delenv(name)


# --- an agent whose code names no store ---------------------------------------


def test_the_environment_chooses_the_store_of_an_agent_that_names_none(tmp_path, monkeypatch):
    """Most examples pass no memory_router: beside a database, such an agent kept
    its runs in the process, and a restart lost them."""
    monkeypatch.setenv("DATABASE_URL", f"sqlite:///{tmp_path}/agent.db")
    monkeypatch.delenv("OMNICOREAGENT_MEMORY_STORE", raising=False)
    assert construction.default_memory_router().memory_store_type == "in_memory"

    monkeypatch.setenv("OMNICOREAGENT_MEMORY_STORE", "sql")
    assert construction.default_memory_router().memory_store_type == "sql"


def test_a_store_that_does_not_exist_is_an_error_and_not_memory(monkeypatch):
    monkeypatch.setenv("OMNICOREAGENT_MEMORY_STORE", "postgres")
    with pytest.raises(ValueError, match="in_memory, sql, redis, mongodb"):
        construction.default_memory_router()


# --- the login token ----------------------------------------------------------


def test_the_token_can_come_from_a_file(tmp_path, monkeypatch):
    (tmp_path / "token").write_text("from-a-file\n")
    monkeypatch.setenv("OMNICOREAGENT_SERVE_AUTH_ENABLED", "true")
    monkeypatch.setenv("OMNICOREAGENT_SERVE_AUTH_TOKEN_FILE", str(tmp_path / "token"))
    assert OmniServeConfig().auth_token == "from-a-file"

    monkeypatch.setenv("OMNICOREAGENT_SERVE_AUTH_TOKEN", "chosen")
    assert OmniServeConfig().auth_token == "chosen"


@pytest.mark.parametrize("content", [None, " \n"])
def test_a_token_file_that_holds_none_never_starts_an_open_server(tmp_path, monkeypatch, content):
    path = tmp_path / "token"
    if content is not None:
        path.write_text(content)
    monkeypatch.setenv("OMNICOREAGENT_SERVE_AUTH_ENABLED", "true")
    monkeypatch.setenv("OMNICOREAGENT_SERVE_AUTH_TOKEN_FILE", str(path))
    with pytest.raises(ValueError, match="AUTH_TOKEN_FILE"):
        OmniServeConfig()


# --- what the server says about itself ----------------------------------------


class _Agent:
    name = "my-agent"
    memory_router = None


def _features(capsys, config, agent) -> str:
    serve_cli._echo_features(config, agent)
    return capsys.readouterr().out


def test_the_start_message_tells_what_is_on_and_not_which_flags_were_used(monkeypatch, capsys):
    """quickstart said that auth was off while the environment had turned it on."""
    monkeypatch.delenv("OMNICOREAGENT_MEMORY_STORE", raising=False)
    said = _features(capsys, OmniServeConfig(), _Agent())
    assert "Auth: ✗" in said
    assert "Sessions and runs: in_memory (a restart loses them)" in said
    assert "task store: in_memory" in said

    monkeypatch.setenv("OMNICOREAGENT_SERVE_AUTH_ENABLED", "true")
    monkeypatch.setenv("OMNICOREAGENT_SERVE_AUTH_TOKEN", "s3cret-value")
    monkeypatch.setenv("OMNICOREAGENT_MEMORY_STORE", "sql")
    monkeypatch.setenv("OMNICOREAGENT_BACKGROUND_TASK_STORE_URL", "postgresql://a:hidden@db/x")
    said = _features(capsys, OmniServeConfig(), _Agent())
    assert "Auth: ✓" in said and "Sessions and runs: sql" in said and "task store: sql" in said
    assert "s3cret-value" not in said and "hidden" not in said

    agent = _Agent()
    agent.memory_router = MemoryRouter("in_memory")
    assert "a restart loses them" in _features(capsys, OmniServeConfig(), agent)


# --- the Compose file ---------------------------------------------------------


def test_the_repository_runs_the_same_setup_that_is_generated():
    written = (ROOT / "docker" / "docker-compose.yml").read_text(encoding="utf-8")
    assert written == repository_compose_file()
    assert (ROOT / "docker" / ".env.example").read_text(encoding="utf-8") == env_file(starter=True)


def test_nothing_is_open_to_the_network_until_somebody_opens_it():
    services = yaml.safe_load(repository_compose_file())["services"]
    assert services["agent"]["ports"] == [
        "${BIND_ADDRESS:-127.0.0.1}:${OMNICOREAGENT_SERVE_PORT:-8000}:8000"
    ]
    assert "ports" not in services["postgres"] and "ports" not in services["setup"]
    assert services["https"]["profiles"] == ["https"]
    assert services["agent"]["environment"]["OMNICOREAGENT_SERVE_AUTH_ENABLED"].endswith(":-true}")

    monitoring = yaml.safe_load((ROOT / "docker" / "docker-compose.monitoring.yml").read_text())
    for name, service in monitoring["services"].items():
        assert all(port.startswith("127.0.0.1:") for port in service["ports"]), name
    password = monitoring["services"]["grafana"]["environment"]["GF_SECURITY_ADMIN_PASSWORD"]
    assert password.startswith("${GRAFANA_PASSWORD:?")


def test_everything_that_must_outlive_a_container_is_on_a_volume():
    compose = yaml.safe_load(repository_compose_file())
    agent = compose["services"]["agent"]
    environment = agent["environment"]
    assert "data:/data" in agent["volumes"]
    assert environment["OMNICOREAGENT_WORKSPACE_DIR"].startswith("/data/")
    assert environment["OMNICOREAGENT_MEMORY_STORE"] == "${OMNICOREAGENT_MEMORY_STORE:-sql}"
    assert environment["OMNICOREAGENT_BACKGROUND_TASK_STORE"].endswith(":-sql}")
    assert set(compose["volumes"]) >= {"data", "postgres", "secrets", "database-secret"}


def test_the_database_cannot_read_the_login_token():
    services = yaml.safe_load(repository_compose_file())["services"]
    assert services["postgres"]["volumes"] == [
        "postgres:/var/lib/postgresql/data",
        "database-secret:/database-secret:ro",
    ]
    assert not any("database-secret" in volume for volume in services["agent"]["volumes"])


def test_the_setup_comes_back_and_the_database_outlives_the_agent():
    services = yaml.safe_load(repository_compose_file())["services"]
    agent, postgres = services["agent"], services["postgres"]
    assert agent["restart"] == postgres["restart"] == "unless-stopped"
    assert agent["environment"]["OMNICOREAGENT_SERVE_WATCHDOG_SECONDS"].endswith(":-120}")
    assert agent["oom_score_adj"] > postgres.get("oom_score_adj", 0)


def test_https_hides_the_request_counts_and_passes_the_callers_address_on():
    compose = yaml.safe_load(repository_compose_file())
    caddyfile = compose["configs"]["caddyfile"]["content"]
    assert "{$$DOMAIN} {" in caddyfile  # from its environment: a new name makes a new container
    assert "respond /prometheus 404" in caddyfile and "reverse_proxy agent:8000" in caddyfile
    trusted = compose["services"]["agent"]["environment"]["OMNICOREAGENT_SERVE_TRUSTED_PROXIES"]
    assert trusted == "${OMNICOREAGENT_SERVE_TRUSTED_PROXIES:-https}" and "https" in compose["services"]


def test_a_database_url_of_the_project_is_not_taken_for_the_agents():
    """A project's own .env often has a DATABASE_URL for its own application."""
    environment = yaml.safe_load(repository_compose_file())["services"]["agent"]["environment"]
    assert environment["DATABASE_URL"].startswith("${OMNICOREAGENT_DATABASE_URL:-postgresql://")
    assert "${DATABASE_URL" not in repository_compose_file()


# --- omniserve generate-dockerfile --compose ----------------------------------


@pytest.fixture
def project(tmp_path, monkeypatch):
    folder = tmp_path / "My Shop Agent"
    (folder / "bots").mkdir(parents=True)
    (folder / "bots" / "shop.py").write_text("agent = None\n")
    monkeypatch.chdir(folder)
    return folder


def _generate(*more: str):
    return CliRunner().invoke(
        serve_cli.cli, ["generate-dockerfile", "--file", "bots/shop.py", *more]
    )


def test_an_agent_file_gets_the_whole_setup(project):
    result = _generate("--compose")
    assert result.exit_code == 0, result.output

    compose = yaml.safe_load((project / "compose.yaml").read_text())
    assert compose["name"] == "my-shop-agent-hosted"
    assert compose["services"]["agent"]["build"] == {"context": ".", "dockerfile": "Dockerfile"}
    assert "omnicoreagent[serve,postgres]" in (project / "Dockerfile").read_text()
    assert "LLM_API_KEY=\n" in (project / ".env").read_text()
    assert stat.S_IMODE((project / ".env").stat().st_mode) == 0o600
    assert "**/.env" in (project / ".dockerignore").read_text().splitlines()
    assert "docker compose up -d --wait --build" in result.output


def test_what_a_person_edited_is_never_replaced(project):
    (project / ".env").write_text("LLM_API_KEY=mine\n")
    assert _generate("--compose").exit_code == 0
    edited = (project / "compose.yaml").read_text() + "# mine\n"
    (project / "compose.yaml").write_text(edited)

    for kept in ("Dockerfile.old", "Dockerfile.old2"):
        (project / "Dockerfile").write_text(f"FROM mine AS {kept}\n")
        result = _generate("--compose")
        assert result.exit_code == 0 and kept in result.output
        assert (project / kept).read_text() == f"FROM mine AS {kept}\n"

    assert (project / ".env").read_text() == "LLM_API_KEY=mine\n"
    assert (project / "compose.yaml").read_text() == edited


@pytest.mark.parametrize("name", ["compose.yaml", "compose.yml", "docker-compose.yml"])
def test_a_project_with_a_compose_file_of_its_own_is_left_alone(project, name):
    """Compose reads one of them and only warns about the other."""
    (project / name).write_text("services: {}\n")
    result = _generate("--compose")
    assert result.exit_code == 1 and "--output-dir deploy" in result.output
    assert {path.name for path in project.iterdir()} == {"bots", name}

    assert _generate("--compose", "--output-dir", "deploy").exit_code == 0
    assert (project / "deploy" / "compose.yaml").exists()


def test_a_database_url_in_a_kept_env_file_is_pointed_out(project):
    (project / ".env").write_text("LLM_API_KEY=mine\nDATABASE_URL=postgresql://app@db/app\n")
    assert "OMNICOREAGENT_DATABASE_URL" in _generate("--compose").output


def test_packages_are_installed_from_requirements_when_there_are_some(project):
    assert _generate().exit_code == 0
    lines = (project / "Dockerfile").read_text().splitlines()
    assert "# COPY requirements*.txt /tmp/requirements/" in lines

    (project / "requirements.txt").write_text("-r requirements-base.txt\n")
    (project / "requirements-base.txt").write_text("pyfiglet\n")
    assert _generate().exit_code == 0
    lines = (project / "Dockerfile").read_text().splitlines()
    assert "COPY requirements*.txt /tmp/requirements/" in lines


def test_a_backup_beside_the_code_is_not_built_into_the_image(project):
    assert _generate("--compose").exit_code == 0
    assert "/backup" in (project / ".dockerignore").read_text().splitlines()


def test_the_files_can_go_in_a_folder_of_their_own(project):
    result = _generate("--compose", "--output-dir", "deploy")
    assert result.exit_code == 0, result.output
    build = yaml.safe_load((project / "deploy" / "compose.yaml").read_text())["services"]["agent"]["build"]
    assert build == {"context": "..", "dockerfile": "deploy/Dockerfile"}


def _compose_works() -> bool:
    return bool(shutil.which("docker")) and not subprocess.run(
        ["docker", "compose", "version"], capture_output=True
    ).returncode


@pytest.mark.skipif(not _compose_works(), reason="Docker Compose is not installed")
@pytest.mark.parametrize("folder", ["2026", "shop # one", "cash$flow", "it's: mine", "true"])
def test_compose_reads_the_files_whatever_the_folder_is_called(tmp_path, monkeypatch, folder):
    (tmp_path / folder).mkdir()
    (tmp_path / folder / "shop.py").write_text("agent = None\n")
    monkeypatch.chdir(tmp_path / folder)
    for more in ([], ["--output-dir", "deploy $1"]):
        made = CliRunner().invoke(
            serve_cli.cli, ["generate-dockerfile", "--file", "shop.py", "--compose", *more]
        )
        assert made.exit_code == 0, made.output
        where = tmp_path / folder / (more[1] if more else "")
        read = subprocess.run(
            ["docker", "compose", "--profile", "https", "config", "--format", "json"],
            cwd=where, capture_output=True, text=True,
        )  # fmt: skip
        assert read.returncode == 0, read.stderr
        config = json.loads(read.stdout.replace("$$", "$"))  # it writes them back doubled
        assert config["name"] == project_name(folder)
        build = config["services"]["agent"]["build"]
        assert Path(build["context"]) == tmp_path / folder
        assert (Path(build["context"]) / build["dockerfile"]).exists()


def test_without_the_flag_only_a_dockerfile_is_written(project):
    assert _generate().exit_code == 0
    assert not (project / "compose.yaml").exists() and not (project / ".env").exists()
    dockerfile = (project / "Dockerfile").read_text()
    # As PID 1 the shell ignored Docker's stop signal, so each stop was a kill.
    assert 'CMD ["sh", "-c", "exec omniserve run' in dockerfile
    assert "apt-get" not in dockerfile


@pytest.mark.parametrize(
    "folder, name",
    [
        ("My Shop Agent", "my-shop-agent-hosted"),
        ("bot_2", "bot_2-hosted"),
        ("-x-", "x-hosted"),
        ("агент", "agent-hosted"),
    ],
)
def test_a_folder_gives_a_valid_project_name(folder, name):
    assert project_name(folder) == name


# --- the health check ---------------------------------------------------------


@pytest.fixture
def server():
    """A server that answers what ``answers`` holds for a path."""
    answers: dict[str, dict] = {}

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):
            self.send_response(200 if self.path in answers else 404)
            self.end_headers()
            self.wfile.write(json.dumps(answers.get(self.path, {})).encode())

        def log_message(self, *args):
            pass

    httpd = HTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=httpd.serve_forever, daemon=True).start()
    yield httpd.server_port, answers
    httpd.shutdown()
    httpd.server_close()


def test_the_health_check_knows_up_from_ready(server, monkeypatch):
    port, answers = server
    monkeypatch.setenv("OMNICOREAGENT_SERVE_PORT", str(port))
    monkeypatch.delenv("OMNICOREAGENT_SERVE_API_PREFIX", raising=False)
    answers.update({"/health": {"status": "healthy"}, "/ready": {"ready": False}})
    assert _healthcheck.healthy("/health") and not _healthcheck.healthy("/ready")
    answers["/ready"] = {"ready": True}
    assert _healthcheck.healthy("/ready")


@pytest.mark.parametrize("prefix", ["/api/v1", "api/v1/"])
def test_the_health_check_follows_the_prefix(server, monkeypatch, prefix):
    port, answers = server
    monkeypatch.setenv("OMNICOREAGENT_SERVE_PORT", str(port))
    monkeypatch.setenv("OMNICOREAGENT_SERVE_API_PREFIX", prefix)
    answers["/api/v1/ready"] = {"ready": True}
    assert _healthcheck.healthy("/ready")


def test_no_server_is_not_healthy(server, monkeypatch):
    monkeypatch.setenv("OMNICOREAGENT_SERVE_PORT", "1")
    assert not _healthcheck.healthy("/health")
