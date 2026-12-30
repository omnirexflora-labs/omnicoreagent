"""
Artifact Tool for accessing offloaded tool responses.

When tool responses are large (exceed token threshold), they are saved to files
and only a preview is shown in context. This tool allows the agent to retrieve
the full content on demand.

Based on patterns from:
- Cursor's "Turning long tool responses into files"
- Anthropic's "Context efficient tool results"
"""

from omnicoreagent.core.tools.local_tools_registry import ToolRegistry
from omnicoreagent.core.workspace.artifacts import ToolResponseOffloader

ARTIFACT_TOOL_MARKER = "_omnicoreagent_builtin_artifact_tool"


def _mark_artifact_tool(registry: ToolRegistry, name: str) -> None:
    registry.mark_internal_tool_provider(name, "artifact")


def build_tool_registry_artifact_tool(
    offloader: ToolResponseOffloader, registry: ToolRegistry
) -> ToolRegistry:
    """
    Register artifact access tools in a ToolRegistry.

    These tools allow the agent to retrieve full content from offloaded
    tool responses that were saved to files to reduce context size.
    """

    def gone() -> str:
        days = offloader.config.retention_days
        return "" if days is None else f" A result older than {days:g} days may have been removed: call its tool again."

    DEFAULT_READ_MAX_CHARS = 32_000
    # Hard ceiling on a single read_artifact call. Without this, models pass
    # max_chars=2_000_000 (observed on terminal-bench sanitize-git-repo) and
    # inject 500k+ tokens into context in one turn.
    HARD_MAX_READ_CHARS = 64_000

    @registry.register_tool(
        name="read_artifact",
        description="""
        Read content from an offloaded tool response (bounded by default to
        avoid blowing up context on multi-megabyte artifacts).

        Use `offset` and `max_chars` (capped at 64000) to paginate large
        artifacts, or prefer `search_artifact` / `tail_artifact` when you only
        need matching lines.
        """,
        inputSchema={
            "type": "object",
            "properties": {
                "artifact_id": {
                    "type": "string",
                    "description": "The artifact ID shown in the offloaded response message",
                },
                "offset": {
                    "type": "integer",
                    "description": "Character offset to start reading from (default: 0)",
                    "default": 0,
                },
                "max_chars": {
                    "type": "integer",
                    "description": "Maximum characters to return (default: 32000, hard max: 64000)",
                    "default": DEFAULT_READ_MAX_CHARS,
                    "maximum": HARD_MAX_READ_CHARS,
                },
            },
            "required": ["artifact_id"],
            "additionalProperties": False,
        },
    )
    def read_artifact(
        artifact_id: str,
        offset: int = 0,
        max_chars: int = DEFAULT_READ_MAX_CHARS,
    ) -> str | dict[str, str | None]:
        content = offloader.read_artifact(artifact_id)
        if content is None:
            return {
                "status": "error",
                "data": None,
                "message": f"Artifact '{artifact_id}' not found. Check the artifact ID and try again.{gone()}",
            }
        start = max(0, int(offset))
        limit = max(1, min(int(max_chars), HARD_MAX_READ_CHARS))
        total = len(content)
        if start == 0 and total <= limit:
            return content
        end = min(total, start + limit)
        chunk = content[start:end]
        if end < total or start > 0:
            return (
                f"{chunk}\n\n"
                f"... [truncated: showing chars {start}..{end} of {total}. "
                f"Use read_artifact('{artifact_id}', offset={end}, max_chars={limit}), "
                f"search_artifact, or tail_artifact for more.]"
            )
        return chunk
    setattr(read_artifact, ARTIFACT_TOOL_MARKER, True)
    _mark_artifact_tool(registry, "read_artifact")

    @registry.register_tool(
        name="tail_artifact",
        description="""
        Read the last N lines of an offloaded artifact.
        
        Useful for log files or streaming data where you want to see 
        the most recent content without loading everything.
        """,
        inputSchema={
            "type": "object",
            "properties": {
                "artifact_id": {
                    "type": "string",
                    "description": "The artifact ID to read",
                },
                "lines": {
                    "type": "integer",
                    "description": "Number of lines from the end (default: 50)",
                    "default": 50,
                },
            },
            "required": ["artifact_id"],
            "additionalProperties": False,
        },
    )
    def tail_artifact(artifact_id: str, lines: int = 50) -> str | dict[str, str | None]:
        content = offloader.tail_artifact(artifact_id, lines)
        if content is None:
            return {
                "status": "error",
                "data": None,
                "message": f"Artifact '{artifact_id}' not found.{gone()}",
            }
        return content
    setattr(tail_artifact, ARTIFACT_TOOL_MARKER, True)
    _mark_artifact_tool(registry, "tail_artifact")

    @registry.register_tool(
        name="search_artifact",
        description="""
        Search for specific text within an offloaded artifact.
        
        Returns matching lines with surrounding context. Useful when looking 
        for specific information in a large tool response without loading 
        the entire file.
        """,
        inputSchema={
            "type": "object",
            "properties": {
                "artifact_id": {
                    "type": "string",
                    "description": "The artifact ID to search",
                },
                "query": {
                    "type": "string",
                    "description": "Search term (case-insensitive)",
                },
            },
            "required": ["artifact_id", "query"],
            "additionalProperties": False,
        },
    )
    def search_artifact(artifact_id: str, query: str) -> str | dict[str, str | None]:
        content = offloader.search_artifact(artifact_id, query)
        if content is None:
            return {
                "status": "error",
                "data": None,
                "message": f"Artifact '{artifact_id}' not found.{gone()}",
            }
        return content
    setattr(search_artifact, ARTIFACT_TOOL_MARKER, True)
    _mark_artifact_tool(registry, "search_artifact")

    @registry.register_tool(
        name="list_artifacts",
        description="""
        List all tool responses that have been offloaded in the current session.
        
        Shows artifact IDs, source tools, and tokens saved. Use this to see
        what offloaded data is available for retrieval.
        """,
        inputSchema={
            "type": "object",
            "properties": {},
            "required": [],
            "additionalProperties": False,
        },
    )
    def list_artifacts() -> str:
        artifacts = offloader.list_artifacts()
        if not artifacts:
            return "No artifacts have been offloaded in this session."

        lines = ["Offloaded artifacts in this session:\n"]
        for a in artifacts:
            lines.append(
                f"• {a['id']}\n  Tool: {a['tool']}, Tokens saved: {a['tokens_saved']}\n"
            )

        lines.append(f"\nTotal tokens saved: {sum(a['tokens_saved'] for a in artifacts)}")

        return "\n".join(lines)
    setattr(list_artifacts, ARTIFACT_TOOL_MARKER, True)
    _mark_artifact_tool(registry, "list_artifacts")

    return registry
