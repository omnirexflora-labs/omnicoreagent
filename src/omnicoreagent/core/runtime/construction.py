from __future__ import annotations

from pathlib import Path
from typing import Any

from omnicoreagent.core.runtime.imports import runtime, runtime_logger
from omnicoreagent.core.runtime.config import normalize_guardrail_mode


def default_memory_router() -> Any:
    return runtime("MemoryRouter")(memory_store_type="in_memory")


def default_telemetry_store(
    *,
    telemetry_config: Any = None,
    workspace_config: Any = None,
) -> Any:
    """Build the built-in telemetry store selected by the effective policy.

    Injected stores are handled by the caller. ``auto`` and ``jsonl`` write
    durable local JSONL (``storage_path``, or ``telemetry/traces.jsonl`` in the
    local workspace directory); ``memory`` is an explicit opt-out. Every
    component that resolves the same file shares one store object.
    """
    from omnicoreagent.core.telemetry import InMemoryTelemetryStore, TelemetryConfig
    from omnicoreagent.core.telemetry.store import shared_jsonl_telemetry_store

    config = TelemetryConfig.from_value(telemetry_config) or TelemetryConfig()
    if config.storage == "memory":
        return InMemoryTelemetryStore(max_traces=config.memory_max_traces)
    return shared_jsonl_telemetry_store(
        _telemetry_jsonl_path(config, workspace_config),
        retention_days=config.retention_days,
        archive_index=_telemetry_archive_index(config),
        archive_bodies=_telemetry_archive_bodies(config, workspace_config),
    )


def _telemetry_archive_index(config: Any) -> Any:
    """The index of finished traces: a shared database when one is configured."""
    if not config.archive_index_url:
        return None
    from omnicoreagent.core.telemetry.archive_index import SqlTelemetryIndex

    return SqlTelemetryIndex(config.archive_index_url)


def _telemetry_archive_bodies(config: Any, workspace_config: Any) -> Any:
    """Where trace bodies go: beside the log, or the deployment's bucket."""
    if config.archive_target != "object_storage":
        if config.archive_bodies_path:
            from omnicoreagent.core.workspace.storage import LocalWorkspaceStorage

            return LocalWorkspaceStorage(Path(config.archive_bodies_path).expanduser())
        return None
    from omnicoreagent.core.workspace.config import resolve_workspace_config
    from omnicoreagent.core.workspace.storage import create_workspace_storage

    resolved_workspace = resolve_workspace_config(workspace_config)
    if resolved_workspace.workspace_backend not in {"s3", "r2"}:
        if config.strict:
            raise ValueError(
                "telemetry archive_target='object_storage' requires an S3 or R2 workspace"
            )
        return None
    return create_workspace_storage(
        namespace="telemetry/traces",
        config=resolved_workspace,
    )


def default_telemetry_payload_store(
    *,
    telemetry_config: Any = None,
    workspace_config: Any = None,
) -> Any:
    """Build the built-in store for oversized redacted telemetry payloads."""
    from omnicoreagent.core.telemetry import TelemetryConfig
    from omnicoreagent.core.telemetry.payloads import (
        LocalTelemetryPayloadStore,
        WorkspaceTelemetryPayloadStore,
    )
    from omnicoreagent.core.workspace.config import resolve_workspace_config

    config = TelemetryConfig.from_value(telemetry_config) or TelemetryConfig()
    if not config.offload_large_payloads:
        return None

    from omnicoreagent.core.workspace.storage import create_workspace_storage

    resolved_workspace = resolve_workspace_config(workspace_config)
    if config.offload_target == "object_storage":
        if resolved_workspace.workspace_backend not in {"s3", "r2"}:
            if config.strict:
                raise ValueError(
                    "telemetry offload_target='object_storage' requires an S3 or R2 workspace"
                )
            return None
        storage = create_workspace_storage(
            namespace="telemetry/payloads",
            config=resolved_workspace,
        )
        return WorkspaceTelemetryPayloadStore(
            storage,
            retention_days=config.payload_retention_days,
        )

    if config.storage_path is not None:
        return LocalTelemetryPayloadStore(
            f"{Path(config.storage_path).expanduser()}.payloads",
            retention_days=config.payload_retention_days,
        )

    storage = create_workspace_storage(
        namespace="telemetry/payloads",
        config=resolved_workspace,
    )
    return WorkspaceTelemetryPayloadStore(
        storage,
        retention_days=config.payload_retention_days,
    )


def _telemetry_jsonl_path(config: Any, workspace_config: Any = None) -> Path:
    if config.storage_path is not None:
        return Path(config.storage_path).expanduser()

    from omnicoreagent.core.workspace.config import (
        WorkspaceConfig,
        resolve_workspace_config,
    )

    resolved_workspace = resolve_workspace_config(workspace_config)
    if resolved_workspace.workspace_backend != "local":
        # A cloud workspace never makes telemetry a cloud dependency: traces
        # stay in the local workspace directory unless a path is configured.
        resolved_workspace = WorkspaceConfig(
            workspace_dir=WorkspaceConfig.from_env().workspace_dir
        )
    return resolved_workspace.local_namespace_path("telemetry") / "traces.jsonl"


def build_guardrail(agent_name: str, agent_config: dict[str, Any]) -> tuple[str, Any]:
    guardrail_mode = normalize_guardrail_mode(agent_config.get("guardrail_mode", "full"))
    if guardrail_mode == "off":
        runtime_logger().info(f"Guardrail disabled for agent '{agent_name}'")
        return guardrail_mode, None

    guardrail_config = agent_config.get("guardrail_config", {})
    detection_config = runtime("DetectionConfig")(**guardrail_config)
    guardrail = runtime("PromptInjectionGuard")(detection_config)
    runtime_logger().info(
        f"Guardrail enabled for agent '{agent_name}' (mode: {guardrail_mode})"
    )
    return guardrail_mode, guardrail


def create_llm_runtime(
    *,
    mcp_tools: list[dict[str, Any]],
    model_config: dict[str, Any],
    debug: bool,
    governance_engine: Any = None,
) -> tuple[Any, Any]:
    if not mcp_tools:
        llm_connection = runtime("LLMConnection")(
            model_config=model_config,
            api_key=model_config.get("api_key"),
        )
        return None, llm_connection

    from omnicoreagent.mcp_clients_connection.client import MCPClient

    mcp_client = MCPClient(
        servers=mcp_tools,
        model_config=model_config,
        api_key=model_config.get("api_key"),
        governance_engine=governance_engine,
        debug=debug,
    )
    return mcp_client, mcp_client.llm_connection


def build_agent_settings(agent_config: dict[str, Any]) -> Any:
    return runtime("AgentConfig")(**agent_config)


def configure_memory_router(
    *,
    memory_router: Any,
    agent_settings: Any,
    summarize_fn: Any,
):
    if not memory_router:
        return

    summary_config = agent_settings.memory_config.get("summary")
    memory_router.set_memory_config(
        mode=agent_settings.memory_config["mode"],
        value=agent_settings.memory_config["value"],
        summary_config=summary_config,
        summarize_fn=summarize_fn
        if summary_config and summary_config.get("enabled")
        else None,
    )


def create_react_agent(
    *,
    agent_settings: Any,
    guardrail: Any,
    guardrail_mode: str,
    governance_engine: Any = None,
) -> Any:
    tool_guardrail = guardrail if guardrail_mode == "full" else None
    return runtime("ReactAgent")(
        config=agent_settings,
        guardrail=tool_guardrail,
        governance_engine=governance_engine,
    )


def _refuse_policy_in_workspace(policy: Any, agent_config: dict[str, Any]) -> None:
    """An agent must not be able to edit its own policy through its workspace."""
    from pathlib import Path

    from omnicoreagent.core.workspace.config import resolve_workspace_config
    from omnicoreagent.governance import PolicyLoadError

    source = getattr(policy.provenance, "source_ref", None)
    if not source:
        return
    workspace = resolve_workspace_config(agent_config.get("workspace_config"))
    if workspace.workspace_backend != "local" or workspace.workspace_dir is None:
        return
    root = Path(workspace.workspace_dir).resolve()
    if Path(source).resolve().is_relative_to(root):
        raise PolicyLoadError(
            f"Policy file {source} is inside the agent's workspace directory {root}, "
            "where the agent can write; keep the policy outside it"
        )


def _apply_configured_budgets(policy: Any, budgets: Any) -> None:
    """Budgets set in ``governance_config``, for applications with no policy file.

    The budget becomes part of the policy and is hashed with it, so it cannot
    be widened at runtime without changing the policy's identity. A policy that
    already sets budgets keeps them: two sources would leave it unclear which
    one governs.
    """
    if budgets is None:
        return
    from omnicoreagent.governance import PolicyBudgets
    from omnicoreagent.governance.hashing import attach_policy_hash

    if policy.budgets is not None:
        raise ValueError(
            "governance_config.budgets cannot be set when the policy already has "
            "budgets; keep them in one place"
        )
    policy.budgets = (
        budgets if isinstance(budgets, PolicyBudgets) else PolicyBudgets(**budgets)
    )
    attach_policy_hash(policy)


def _apply_workspace_memory_policy(policy: Any, agent_config: dict[str, Any]) -> Any:
    """Protect ``MEMORY.md`` and ``memory/*`` from silent self-modification (OWASP ASI06:2026)."""
    wm_raw = agent_config.get("workspace_memory")
    if not wm_raw:
        return policy
    from omnicoreagent.core.workspace.memory import (
        WorkspaceMemoryConfig,
        workspace_memory_policy_rules,
    )
    from omnicoreagent.governance.hashing import attach_policy_hash
    from omnicoreagent.governance.models import PolicyEffect

    cfg = WorkspaceMemoryConfig.from_value(wm_raw)
    rules = workspace_memory_policy_rules(cfg)
    if not rules:
        return policy

    import copy

    updated = copy.deepcopy(policy)
    existing_ids = {
        r.rule_id
        for bucket in (updated.rules.deny, updated.rules.ask, updated.rules.allow)
        for r in bucket
    }
    fresh = [r for r in rules if r.rule_id not in existing_ids]
    if not fresh:
        return policy
    if fresh[0].effect == PolicyEffect.DENY:
        updated.rules.deny[:0] = fresh
    else:
        updated.rules.ask[:0] = fresh
    attach_policy_hash(updated)
    return updated


def build_governance_engine(agent_config: dict[str, Any], telemetry_recorder: Any = None) -> Any:
    governance_config = agent_config.get("governance_config") or {}
    if not governance_config.get("enabled", False):
        return None

    from omnicoreagent.governance import GovernanceEngine, load_policy

    policy = load_policy(
        policy=governance_config.get("policy"),
        explicit_path=governance_config.get("policy_path"),
        project_root=governance_config.get("project_root"),
        profile=governance_config.get("profile", "interactive-dev"),
    )
    _refuse_policy_in_workspace(policy, agent_config)
    _apply_configured_budgets(policy, governance_config.get("budgets"))
    policy = _apply_workspace_memory_policy(policy, agent_config)
    sandbox_runtime = governance_config.get("sandbox_runtime")
    if sandbox_runtime is None and governance_config.get("sandbox_config") is not None:
        from omnicoreagent.sandbox import build_sandbox_runtime

        sandbox_runtime = build_sandbox_runtime(
            governance_config.get("sandbox_config"),
            telemetry_recorder=telemetry_recorder,
        )
    from omnicoreagent.sandbox.factory import sandbox_manifest_from_config

    sandbox_manifest = sandbox_manifest_from_config(governance_config.get("sandbox_manifest"))
    approval_resolver = governance_config.get("approval_resolver")
    if approval_resolver is None and governance_config.get("approval_mode", "suspend") == "suspend":
        from omnicoreagent.core.run_approvals import RunApprovalResolver

        # An unanswered ask pauses the run until a person decides.
        approval_resolver = RunApprovalResolver()
    return GovernanceEngine(
        policy,
        approval_resolver=approval_resolver,
        telemetry_recorder=telemetry_recorder,
        sandbox_runtime=sandbox_runtime,
        sandbox_manifest=sandbox_manifest,
        workspace_bridge=governance_config.get("workspace_bridge"),
        allow_test_sandbox_runtime=governance_config.get(
            "allow_test_sandbox_runtime", False
        ),
        allow_static_high_risk_approvals=governance_config.get(
            "allow_static_high_risk_approvals", False
        ),
    )
