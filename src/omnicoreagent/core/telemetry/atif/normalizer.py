"""OmniCoreAgent canonical action normalizer chained with ``atif.BuiltinActionNormalizer``.

Implements the official ``atif.ActionNormalizer`` protocol so OmniCoreAgent's
built-in tools (``execute``, ``run_code``, workspace file tools, subagents,
skills, and MCP tools) map onto ATIF v2.0 canonical overlays while preserving
the raw tool call name and arguments untouched for SFT/RL replay.
"""

from __future__ import annotations

from typing import Any

from atif import ActionNormalizerChain, BuiltinActionNormalizer
from atif.v2.canonical_actions import (
    CanonicalAction,
    CanonicalFileDelete,
    CanonicalFileList,
    CanonicalFileMove,
    CanonicalFileRead,
    CanonicalFileSearch,
    CanonicalFileWrite,
    CanonicalMcpProvenance,
    CanonicalResourceDiscovery,
    CanonicalScriptExec,
    CanonicalShellCommand,
    CanonicalSkillActivate,
    CanonicalSkillReference,
    CanonicalSkillScript,
    CanonicalSubagent,
)
from atif.v2.models import Action

WAL_EXTENSION_NAMESPACE = "com.omnicoreagent.wal"
GOVERNANCE_EXTENSION_NAMESPACE = "com.omnicoreagent.governance"
OUTCOME_EXTENSION_NAMESPACE = "com.omnicoreagent.outcome"
TOOL_META_EXTENSION_NAMESPACE = "com.omnicoreagent.tool"


def _str_or_none(value: Any) -> str | None:
    if value is None:
        return None
    text = str(value).strip()
    return text or None


def _int_or_none(value: Any) -> int | None:
    if isinstance(value, bool) or value is None:
        return None
    try:
        return int(value)
    except (TypeError, ValueError):
        return None


def _float_or_none(value: Any) -> float | None:
    if isinstance(value, bool) or value is None:
        return None
    try:
        return float(value)
    except (TypeError, ValueError):
        return None


class OmniCoreAgentActionNormalizer:
    """Map OmniCoreAgent-specific tool names and metadata onto ATIF v2.0 ``CanonicalAction``."""

    def normalize(self, action: Action) -> CanonicalAction | None:
        name = (action.name or "").strip()
        lower = name.lower()
        args = action.arguments if isinstance(action.arguments, dict) else {}
        ext = action.extensions or {}
        tool_meta = ext.get(TOOL_META_EXTENSION_NAMESPACE) or {}
        provider = str(tool_meta.get("provider") or "").lower()
        server = _str_or_none(tool_meta.get("server"))

        # MCP tools carry explicit server provenance so cross-harness analyzers can group by server.
        if provider == "mcp" or server:
            raw_tool = _str_or_none(tool_meta.get("tool_name")) or name
            return CanonicalAction(
                type="mcp_tool",
                mcp=CanonicalMcpProvenance(
                    server_name=server or "mcp",
                    tool_name=raw_tool,
                ),
            )

        # Subagent delegations map to ATIF canonical subagent actions.
        if provider == "subagent" or lower.startswith("delegate_") or lower in {
            "call_subagent",
            "delegate_task",
            "spawn_subagent",
        }:
            return CanonicalAction(
                type="subagent",
                subagent=CanonicalSubagent(
                    trajectory_id=_str_or_none(tool_meta.get("child_trajectory_id")),
                    agent_name=_str_or_none(tool_meta.get("subagent_name"))
                    or (name.removeprefix("delegate_") if lower.startswith("delegate_") else name),
                    prompt=_str_or_none(
                        args.get("query") or args.get("prompt") or args.get("task") or args.get("instruction")
                    ),
                ),
            )

        # OmniCoreAgent's sandboxed shell tool.
        if lower == "execute":
            command = _str_or_none(args.get("command") or args.get("cmd"))
            if command:
                return CanonicalAction(
                    type="shell_command",
                    shell_command=CanonicalShellCommand(
                        command=command,
                        cwd=_str_or_none(args.get("cwd") or args.get("working_dir")),
                        exit_code=_int_or_none(tool_meta.get("exit_code")),
                        timeout_sec=_float_or_none(args.get("timeout") or args.get("timeout_seconds")),
                    ),
                )

        # OmniCoreAgent's Monty sandboxed code-mode tool.
        if lower == "run_code" or provider == "code":
            source = _str_or_none(args.get("code") or args.get("script") or args.get("source"))
            return CanonicalAction(
                type="script_exec",
                script_exec=CanonicalScriptExec(
                    language=_str_or_none(args.get("language")) or "python",
                    source=source,
                    exit_code=_int_or_none(tool_meta.get("exit_code")),
                ),
            )

        # Workspace file & artifact tools.
        if lower in {"read_file", "read_artifact", "memory_read", "read_memory"}:
            path = _str_or_none(
                args.get("path") or args.get("file_path") or args.get("artifact_id") or args.get("filename")
            )
            if path:
                scope = "artifact" if lower == "read_artifact" else ("memory" if "memory" in lower else "workspace")
                return CanonicalAction(
                    type="file_read",
                    file_read=CanonicalFileRead(
                        scope=scope,
                        path=path,
                        line_start=_int_or_none(args.get("start_line") or args.get("line_start")),
                        line_end=_int_or_none(args.get("end_line") or args.get("line_end")),
                    ),
                )

        if lower in {"write_file", "create_file", "edit_file", "replace_in_file", "append_file", "memory_write"}:
            path = _str_or_none(args.get("path") or args.get("file_path") or args.get("filename"))
            if path:
                if lower in {"edit_file", "replace_in_file"}:
                    operation = "edit"
                elif lower == "append_file":
                    operation = "append"
                else:
                    operation = "create"
                scope = "memory" if "memory" in lower else "workspace"
                return CanonicalAction(
                    type="file_write",
                    file_write=CanonicalFileWrite(
                        scope=scope,
                        path=path,
                        operation=operation,
                    ),
                )

        if lower in {"search_files", "grep_files", "search_workspace", "memory_search"}:
            query = _str_or_none(args.get("query") or args.get("pattern"))
            if query:
                scope = "memory" if "memory" in lower else "workspace"
                return CanonicalAction(
                    type="file_search",
                    file_search=CanonicalFileSearch(
                        scope=scope,
                        query=query,
                        directory=_str_or_none(args.get("directory") or args.get("path")),
                    ),
                )

        if lower in {"list_files", "list_directory", "list_workspace_files", "list_artifacts"}:
            scope = "artifact" if "artifact" in lower else "workspace"
            return CanonicalAction(
                type="file_list",
                file_list=CanonicalFileList(
                    scope=scope,
                    directory=_str_or_none(args.get("directory") or args.get("path")),
                    glob_pattern=_str_or_none(args.get("glob") or args.get("pattern")),
                ),
            )

        if lower in {"move_file", "rename_file"}:
            src = _str_or_none(args.get("source") or args.get("src"))
            dst = _str_or_none(args.get("destination") or args.get("dst") or args.get("target"))
            if src and dst:
                return CanonicalAction(
                    type="file_move",
                    file_move=CanonicalFileMove(source=src, destination=dst),
                )

        if lower in {"delete_file", "remove_file"}:
            path = _str_or_none(args.get("path") or args.get("file_path"))
            if path:
                return CanonicalAction(
                    type="file_delete",
                    file_delete=CanonicalFileDelete(path=path),
                )

        # Agent skills tools.
        if lower in {"activate_skill", "load_skill"}:
            skill_name = _str_or_none(args.get("skill_name") or args.get("name"))
            if skill_name:
                return CanonicalAction(
                    type="skill_activate",
                    skill_activate=CanonicalSkillActivate(skill_name=skill_name),
                )

        if lower in {"read_skill_reference", "read_skill_file"}:
            skill_name = _str_or_none(args.get("skill_name") or args.get("name"))
            if skill_name:
                return CanonicalAction(
                    type="skill_reference",
                    skill_reference=CanonicalSkillReference(
                        skill_name=skill_name,
                        path=_str_or_none(args.get("path") or args.get("file_path")),
                    ),
                )

        if lower in {"run_skill_script", "execute_skill_script"}:
            skill_name = _str_or_none(args.get("skill_name") or args.get("name"))
            script_name = _str_or_none(args.get("script_name") or args.get("script"))
            if skill_name and script_name:
                return CanonicalAction(
                    type="skill_script",
                    skill_script=CanonicalSkillScript(
                        skill_name=skill_name,
                        script_name=script_name,
                        cwd=_str_or_none(args.get("cwd")),
                    ),
                )

        # Tool / resource discovery tools.
        if lower in {"search_tools", "discover_tools", "find_tools"}:
            return CanonicalAction(
                type="resource_discovery",
                resource_discovery=CanonicalResourceDiscovery(
                    query=_str_or_none(args.get("query") or args.get("search")),
                ),
            )

        # Defer all other tool names to BuiltinActionNormalizer in the chain.
        return None


def build_omnicoreagent_normalizer() -> ActionNormalizerChain:
    """Return an ``ActionNormalizerChain`` combining OmniCoreAgent + official ATIF built-ins."""
    return ActionNormalizerChain([OmniCoreAgentActionNormalizer(), BuiltinActionNormalizer()])
