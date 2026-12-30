from pathlib import Path


DOC_ROOTS = [
    Path("README.md"),
    Path("cookbook"),
    Path("docs"),
    Path("docker"),
]

FORBIDDEN_PUBLIC_API_KEY_NAMES = {
    "OPENAI_API_KEY",
    "ANTHROPIC_API_KEY",
    "GEMINI_API_KEY",
    "GROQ_API_KEY",
}


def _iter_user_facing_files():
    for root in DOC_ROOTS:
        if root.is_file():
            yield root
            continue
        for path in root.rglob("*"):
            if path.name in {"Dockerfile", ".env.example"} or path.suffix in {
                ".md",
                ".mdx",
                ".py",
                ".yml",
                ".yaml",
            }:
                yield path


def test_user_facing_docs_use_single_llm_api_key_name():
    offenders = []
    for path in _iter_user_facing_files():
        if path.as_posix() == "docs/changelog.mdx":
            continue
        text = path.read_text(encoding="utf-8")
        found = sorted(name for name in FORBIDDEN_PUBLIC_API_KEY_NAMES if name in text)
        if found:
            offenders.append(f"{path}: {', '.join(found)}")

    assert not offenders, (
        "User-facing docs and cookbook examples must expose LLM_API_KEY as the "
        "single public LLM credential variable:\n" + "\n".join(offenders)
    )


def test_user_facing_docs_do_not_use_stale_omniserve_prefixes():
    stale_prefixes = {"OMNISERVE_", "OMNISERVER_"}
    offenders = []
    for path in _iter_user_facing_files():
        text = path.read_text(encoding="utf-8")
        found = sorted(prefix for prefix in stale_prefixes if prefix in text)
        if found:
            offenders.append(f"{path}: {', '.join(found)}")

    assert not offenders, (
        "User-facing docs and Docker examples must use OMNICOREAGENT_SERVE_* "
        "or OMNICOREAGENT_BACKGROUND_* env prefixes:\n" + "\n".join(offenders)
    )


def test_omniserve_docs_include_all_public_env_vars():
    expected = {
        "OMNICOREAGENT_SERVE_HOST",
        "OMNICOREAGENT_SERVE_PORT",
        "OMNICOREAGENT_SERVE_WORKERS",
        "OMNICOREAGENT_SERVE_API_PREFIX",
        "OMNICOREAGENT_SERVE_ENABLE_DOCS",
        "OMNICOREAGENT_SERVE_ENABLE_REDOC",
        "OMNICOREAGENT_SERVE_CORS_ENABLED",
        "OMNICOREAGENT_SERVE_CORS_ORIGINS",
        "OMNICOREAGENT_SERVE_CORS_METHODS",
        "OMNICOREAGENT_SERVE_CORS_HEADERS",
        "OMNICOREAGENT_SERVE_CORS_CREDENTIALS",
        "OMNICOREAGENT_SERVE_AUTH_ENABLED",
        "OMNICOREAGENT_SERVE_AUTH_TOKEN",
        "OMNICOREAGENT_SERVE_REQUEST_LOGGING",
        "OMNICOREAGENT_SERVE_LOG_LEVEL",
        "OMNICOREAGENT_SERVE_REQUEST_TIMEOUT",
        "OMNICOREAGENT_SERVE_RATE_LIMIT_ENABLED",
        "OMNICOREAGENT_SERVE_RATE_LIMIT_REQUESTS",
        "OMNICOREAGENT_SERVE_RATE_LIMIT_WINDOW",
        "OMNICOREAGENT_BACKGROUND_ENABLED",
        "OMNICOREAGENT_BACKGROUND_AGENT_ID",
        "OMNICOREAGENT_BACKGROUND_TASK_STORE",
        "OMNICOREAGENT_BACKGROUND_TASK_STORE_URL",
        "OMNICOREAGENT_BACKGROUND_TASK_STORE_URI",
        "OMNICOREAGENT_BACKGROUND_TASK_STORE_DATABASE",
        "OMNICOREAGENT_BACKGROUND_TASK_STORE_PREFIX",
        "OMNICOREAGENT_BACKGROUND_TASK_STORE_COLLECTION_PREFIX",
        "OMNICOREAGENT_BACKGROUND_TASK_STORE_CONNECT_TIMEOUT",
        "OMNICOREAGENT_BACKGROUND_START_WORKER",
    }
    docs = {
        Path("docs/how-to-guides/omniserve.mdx"),
        Path("docs/how-to-guides/configuration.mdx"),
        Path("cookbook/omniserve/README.mdx"),
    }

    for path in docs:
        text = path.read_text(encoding="utf-8")
        missing = sorted(name for name in expected if name not in text)
        assert not missing, f"{path} is missing OmniServe env vars: {missing}"


def test_omniserve_docs_do_not_show_separate_or_stale_serve_version():
    docs = [
        Path("docs/how-to-guides/omniserve.mdx"),
        Path("cookbook/omniserve/README.mdx"),
        Path("cookbook/omniserve/python_api.py"),
        Path("cookbook/omniserve/cli_agent.py"),
    ]

    offenders = []
    for path in docs:
        text = path.read_text(encoding="utf-8")
        found = [phrase for phrase in ("OmniServe v", "v0.0.1") if phrase in text]
        if found:
            offenders.append(f"{path}: {', '.join(found)}")

    assert not offenders, (
        "OmniServe inherits OmniCoreAgent package versioning and must not show "
        "a separate stale version:\n" + "\n".join(offenders)
    )


def test_omniserve_docs_use_consistent_docker_image_name():
    docs = [
        Path("docs/how-to-guides/omniserve.mdx"),
        Path("cookbook/omniserve/README.mdx"),
        Path("docker/Dockerfile"),
        Path("docker/docker-compose.yml"),
        Path("docker/prometheus.yml"),
    ]

    for path in docs:
        text = path.read_text(encoding="utf-8")
        assert "omnicoreagent-serve" in text
        assert "omniserver" not in text


def test_background_docs_do_not_claim_sql_is_only_durable_store():
    docs = [
        Path("docs/how-to-guides/omniserve.mdx"),
        Path("docs/how-to-guides/configuration.mdx"),
        Path("docs/core-concepts/background-agents.mdx"),
        Path("cookbook/background_agents/README.mdx"),
        Path("cookbook/omniserve/README.mdx"),
    ]
    forbidden = [
        "choose `sql` when",
        'task_store="sql"` when',
        "State is restart-persistent when the task store is SQL.",
    ]

    offenders = []
    for path in docs:
        text = path.read_text(encoding="utf-8")
        found = [phrase for phrase in forbidden if phrase in text]
        if found:
            offenders.append(f"{path}: {', '.join(found)}")

    assert not offenders, (
        "Background docs must present sql, redis, and mongodb as durable "
        "task-store choices:\n" + "\n".join(offenders)
    )


def test_background_docs_show_optional_extras_for_remote_task_stores():
    docs = [
        Path("docs/core-concepts/background-agents.mdx"),
        Path("cookbook/background_agents/README.mdx"),
    ]

    for path in docs:
        text = path.read_text(encoding="utf-8")
        assert 'omnicoreagent[redis]' in text
        assert 'omnicoreagent[mongodb]' in text


def test_background_docs_use_current_event_vocabulary():
    stale_events = {
        "background_task_started",
        "background_task_completed",
        "background_task_error",
    }
    docs = [
        Path("docs/core-concepts/events.mdx"),
        Path("docs/core-concepts/background-agents.mdx"),
        Path("cookbook/background_agents/README.mdx"),
    ]

    offenders = []
    for path in docs:
        text = path.read_text(encoding="utf-8")
        found = sorted(event for event in stale_events if event in text)
        if found:
            offenders.append(f"{path}: {', '.join(found)}")

    assert not offenders, (
        "Background docs must use current run lifecycle events and "
        "not stale background task event names:\n"
        + "\n".join(offenders)
    )

    events_doc = Path("docs/core-concepts/events.mdx").read_text(encoding="utf-8")
    for expected in {
        "background_task_scheduled",
        "background_run_queued",
        "background_run_claimed",
        "background_run_started",
        "background_run_completed",
    }:
        assert expected in events_doc


def test_background_cookbook_describes_workspace_event_replay():
    text = Path("cookbook/background_agents/README.mdx").read_text(encoding="utf-8")

    assert 'event.payload["event"]' not in text
    assert "events.jsonl" in text
    assert "get_run_events(run_id)" in text


def test_ci_enforces_live_background_task_store_backends():
    workflow = Path(".github/workflows/python-app.yml").read_text(encoding="utf-8")

    for expected in {
        "redis:7-alpine",
        "mongo:7",
        "OMNICOREAGENT_TEST_REDIS_URL",
        "OMNICOREAGENT_TEST_MONGODB_URI",
        "OMNICOREAGENT_TEST_MONGODB_DATABASE",
        "Run live background manager backend tests",
        "tests/test_background_durable_manager_integration.py",
    }:
        assert expected in workflow


def test_background_docs_explain_durable_restart_behavior():
    docs = [
        Path("docs/core-concepts/background-agents.mdx"),
        Path("docs/how-to-guides/omniserve.mdx"),
        Path("cookbook/background_agents/README.mdx"),
    ]

    for path in docs:
        text = path.read_text(encoding="utf-8")
        assert "queued run" in text
        assert "same task store" in text or (
            "same SQL, Redis, or" in text and "MongoDB task store" in text
        )
        assert "in-memory" in text.lower()


def test_background_docs_show_public_status_and_run_endpoints():
    docs = [
        Path("docs/core-concepts/background-agents.mdx"),
        Path("docs/how-to-guides/omniserve.mdx"),
        Path("cookbook/background_agents/README.mdx"),
    ]
    endpoints = {
        "/background/status",
        "/background/tasks/",
        "/background/runs/$RUN_ID",
        "/background/runs/$RUN_ID/events",
        "/background/runs/$RUN_ID/workspace",
    }

    for path in docs:
        text = path.read_text(encoding="utf-8")
        missing = sorted(endpoint for endpoint in endpoints if endpoint not in text)
        assert not missing, f"{path} is missing background endpoints: {missing}"
        assert "curl http://localhost:8000/background/runs/{run_id}" not in text


def test_background_task_store_env_examples_are_documented():
    docs = [
        Path("docs/how-to-guides/configuration.mdx"),
        Path("docs/how-to-guides/omniserve.mdx"),
        Path("cookbook/background_agents/README.mdx"),
    ]
    expected = {
        "OMNICOREAGENT_BACKGROUND_TASK_STORE=sql",
        "OMNICOREAGENT_BACKGROUND_TASK_STORE_URL=sqlite:///.omnicoreagent/background.db",
        "OMNICOREAGENT_BACKGROUND_TASK_STORE=redis",
        "OMNICOREAGENT_BACKGROUND_TASK_STORE_URL=redis://localhost:6379/0",
        "OMNICOREAGENT_BACKGROUND_TASK_STORE=mongodb",
        "OMNICOREAGENT_BACKGROUND_TASK_STORE_URI=mongodb://localhost:27017",
        "OMNICOREAGENT_BACKGROUND_TASK_STORE_DATABASE=omnicoreagent",
    }

    for path in docs:
        text = path.read_text(encoding="utf-8")
        missing = sorted(name for name in expected if name not in text)
        assert not missing, f"{path} is missing task-store env examples: {missing}"
        assert "Pick one backend" in text or ("Pick" in text and "one backend" in text)


def test_background_docs_include_durable_backend_selection_guidance():
    docs = [
        Path("docs/core-concepts/background-agents.mdx"),
        Path("docs/how-to-guides/configuration.mdx"),
        Path("docs/how-to-guides/omniserve.mdx"),
        Path("cookbook/background_agents/README.mdx"),
    ]
    expected = {
        "Use SQL for local durability with",
        "PostgreSQL when several processes share one store",
        "Use Redis when your deployment already operates",
        "MongoDB is your durable operational store",
    }

    for path in docs:
        text = path.read_text(encoding="utf-8")
        missing = sorted(phrase for phrase in expected if phrase not in text)
        assert not missing, f"{path} is missing backend selection guidance: {missing}"


def test_telemetry_docs_describe_trace_lookup_and_run_scoped_streaming():
    docs = [
        Path("docs/core-concepts/events.mdx"),
        Path("docs/how-to-guides/basic-usage.mdx"),
        Path("docs/how-to-guides/observability.mdx"),
    ]
    expected = {
        'result["trace_id"]',
        'result["run_id"]',
        "get_trace",
        "get_latest_trace",
        "normalize=True",
    }

    for path in docs:
        text = path.read_text(encoding="utf-8")
        missing = sorted(phrase for phrase in expected if phrase not in text)
        assert not missing, f"{path} is missing telemetry contract docs: {missing}"

    omniserve_text = Path("docs/how-to-guides/omniserve.mdx").read_text(
        encoding="utf-8"
    )
    for expected_route in {
        "/events/{session_id}",
        "/events/{session_id}/list",
        "/events/{session_id}/trace",
        "?run_id=",
    }:
        assert expected_route in omniserve_text

    for path in [
        Path("docs/core-concepts/events.mdx"),
        Path("docs/how-to-guides/observability.mdx"),
        Path("docs/how-to-guides/omniserve.mdx"),
    ]:
        text = path.read_text(encoding="utf-8")
        assert "?run_id=" in text


def test_telemetry_docs_do_not_reference_old_event_router():
    docs = [
        Path("README.md"),
        Path("docs"),
        Path("cookbook"),
        Path("engineering/architecture/telemetry.md"),
        Path("engineering/specifications/telemetry.md"),
    ]
    forbidden = {
        "EventRouter",
        "event router",
        "event-router",
        "core/events",
    }
    # The release pages name it once, as removed, with what replaced it.
    release_pages = {Path("docs/upgrading.mdx"), Path("docs/changelog.mdx")}
    offenders: list[str] = []

    for path in docs:
        files = [path] if path.is_file() else path.rglob("*")
        for file_path in files:
            if file_path.suffix not in {".md", ".mdx", ".py"} or file_path in release_pages:
                continue
            text = file_path.read_text(encoding="utf-8")
            found = sorted(phrase for phrase in forbidden if phrase in text)
            if found:
                offenders.append(f"{file_path}: {', '.join(found)}")

    assert not offenders, "Old event-router wording remains:\n" + "\n".join(offenders)


def test_telemetry_export_docs_and_extras_are_grounded():
    docs = [
        Path("README.md"),
        Path("docs/how-to-guides/observability.mdx"),
        Path("docs/how-to-guides/configuration.mdx"),
        Path("docs/getting-started/installation.mdx"),
    ]
    expected = {
        "omnicoreagent[otel]",
        "LangSmith",
        "Opik",
        "OTLP",
    }

    for path in docs:
        text = path.read_text(encoding="utf-8")
        missing = sorted(phrase for phrase in expected if phrase not in text)
        assert not missing, f"{path} is missing telemetry export docs: {missing}"

    spec = Path("engineering/specifications/telemetry.md").read_text(encoding="utf-8")
    for phrase in {"LangSmith", "Opik", "OTLP", "Export Contract"}:
        assert phrase in spec

    pyproject = Path("pyproject.toml").read_text(encoding="utf-8")
    for extra in {
        "otel = [",
        "langsmith = [",
        "opik = [",
        "opentelemetry-exporter-otlp-proto-http",
    }:
        assert extra in pyproject


def test_every_test_the_threat_model_cites_exists():
    import ast
    import re

    text = Path("engineering/architecture/threat-model.md").read_text()
    cited = set(re.findall(r"`(tests/[\w/]+\.py)::(\w+)`", text))
    assert cited, "the threat model must cite the tests that prove its controls"
    missing = []
    for path, name in sorted(cited):
        source = Path(path)
        tree = ast.parse(source.read_text()) if source.exists() else None
        defined = {
            node.name
            for node in ast.walk(tree)
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef))
        } if tree else set()
        if name not in defined:
            missing.append(f"{path}::{name}")
    assert missing == []


def test_the_security_model_page_is_published_and_states_its_limits():
    import json

    pages = json.dumps(json.loads(Path("docs.json").read_text()))
    text = Path("docs/core-concepts/security-model.mdx").read_text()

    assert "docs/core-concepts/security-model" in pages
    assert "## What is not protected" in text
    # The page states the default, and how to leave it (0.5.0: on by default).
    assert "Governance is on by default" in text
    assert '{"enabled": False}' in text


def test_a_page_says_when_a_feature_is_not_published_yet():
    """The docs site is built from main, so it shows a feature before anyone can
    install it. The pages say so while the changelog has a next release, and
    stop saying so once that release is out."""
    mark = "Part of the next release, and not in the published version yet"
    marked = {path.as_posix() for path in Path("docs").rglob("*.mdx") if mark in path.read_text(encoding="utf-8")}
    if '<Update label="Next release"' in Path("docs/changelog.mdx").read_text(encoding="utf-8"):
        assert "docs/core-concepts/goals.mdx" in marked
    else:
        assert not marked, f"released, so take the mark off: {sorted(marked)}"
        assert "come with the next release" not in Path("docs.json").read_text(encoding="utf-8"), "the banner too"
