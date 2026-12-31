"""
Tool Response Offloader

Offloads large tool responses to the file system to reduce context bloat.
Only a preview is loaded into the LLM context, with a reference to the full
content that the agent can access on demand.

Inspired by:
- Cursor's "Turning long tool responses into files" pattern
- Anthropic's "Context efficient tool results" pattern
"""

from __future__ import annotations

import json
import hashlib
import re
from dataclasses import dataclass
from typing import TYPE_CHECKING, Optional, Dict, Any
from datetime import datetime, timedelta, timezone

from omnicoreagent.core.summarizer.tokenizer import count_tokens
from omnicoreagent.core.logging import logger
from omnicoreagent.core.privacy import PrivacyFilter

if TYPE_CHECKING:
    from omnicoreagent.core.workspace.config import WorkspaceConfig
    from omnicoreagent.core.workspace.manager import Workspace
    from omnicoreagent.core.workspace.storage import WorkspaceStorage


@dataclass
class OffloadConfig:
    """Configuration for tool response offloading."""

    enabled: bool = True
    threshold_tokens: int = 500
    threshold_bytes: int = 2000
    max_preview_tokens: int = 150
    max_preview_lines: int = 10
    # Old results are removed once a day after this many days. None keeps them
    # all: a result is gone for good, so that is for you to choose.
    retention_days: float | None = None
    include_metadata: bool = True

    @classmethod
    def from_dict(cls, config: dict) -> "OffloadConfig":
        """Create config from dictionary."""
        if not config:
            return cls()

        return cls(
            enabled=config.get("enabled", True),
            threshold_tokens=config.get("threshold_tokens", 500),
            threshold_bytes=config.get("threshold_bytes", 2000),
            max_preview_tokens=config.get("max_preview_tokens", 150),
            max_preview_lines=config.get("max_preview_lines", 10),
            retention_days=config.get("retention_days"),
            include_metadata=config.get("include_metadata", True),
        )


def owner_digest(session_id: Any) -> str:
    """What the note beside a result says of the session it belongs to."""
    return hashlib.sha256(str(session_id).encode("utf-8")).hexdigest()[:16]


def _current_owner() -> str | None:
    """A digest of the session whose run is executing, or None outside a run
    (an application calling the offloader itself, which may read anything)."""
    from omnicoreagent.core.runs import current_run

    run = current_run()
    return None if run is None else owner_digest(run.artifact_session)


# The name of a result and of the note beside it, and nothing else.
_ID = r"\w+_\d{8}_\d{6}_[0-9a-f]{8}"
_RESULT_FILE = re.compile(rf"({_ID})(\.meta\.json|\.txt|\.json|\.xml)")
_ANY_ID = re.compile(rf"{_ID}(?![0-9A-Za-z])")


def artifact_ids_in(text: str) -> set[str]:
    return set(_ANY_ID.findall(text))


@dataclass(frozen=True)
class SavedResult:
    """A saved tool result as its files and the note beside it say."""

    artifact_id: str
    files: tuple[str, ...]
    # The agent that answers for it. None: saved by a version up to 0.8.2, which
    # didn't say, or without ``include_metadata``.
    agent: str | None = None
    # The memory its run is in, which knows when that is over (``which_memory``).
    memory: str | None = None
    owner: str | None = None
    for_goal: bool = False


@dataclass
class OffloadedResponse:
    """Represents an offloaded tool response."""

    artifact_id: str
    artifact_path: str
    preview: str
    original_tokens: int
    preview_tokens: int
    tool_name: str
    timestamp: str
    storage_key: str | None = None
    # The session it belongs to (a digest); None when saved outside a run.
    owner: str | None = None

    @property
    def context_message(self) -> str:
        """Generate the message to include in LLM context."""
        tokens_saved = self.original_tokens - self.preview_tokens
        return (
            f"[TOOL RESPONSE OFFLOADED]\n"
            f"Tool: {self.tool_name}\n"
            f"Artifact ID: {self.artifact_id}\n"
            f"Original size: {self.original_tokens} tokens → Preview: {self.preview_tokens} tokens "
            f"(saved {tokens_saved} tokens)\n\n"
            f"--- PREVIEW ---\n{self.preview}\n"
            f"--- END PREVIEW ---\n\n"
            f"📁 Full response saved to: {self.artifact_path}\n"
            f"💡 Use read_artifact('{self.artifact_id}') to load full content when needed."
        )


class ToolResponseOffloader:
    """
    Manages offloading of large tool responses to the file system.

    When a tool returns a response exceeding the configured threshold,
    this class:
    1. Saves the full response to a file
    2. Creates a preview (first N tokens/lines)
    3. Returns a context-efficient message with preview + file reference

    The agent is given tools to read the full content on demand.
    """

    def __init__(
        self,
        config: OffloadConfig | dict = None,
        base_dir: str = None,
        storage: WorkspaceStorage | None = None,
        workspace: Workspace | None = None,
        workspace_config: WorkspaceConfig | dict | None = None,
        privacy_filter: PrivacyFilter | None = None,
        agent_name: str | None = None,
    ):
        if isinstance(config, dict):
            config = OffloadConfig.from_dict(config)
        self.config = config or OffloadConfig()
        self._base_dir = base_dir
        self._storage = storage
        self._workspace = workspace
        self._workspace_config = workspace_config
        self._privacy_filter = privacy_filter
        self._agent_name = agent_name

        self._artifacts: Dict[str, OffloadedResponse] = {}

        self._offload_count = 0
        self._tokens_saved = 0

    def bind_workspace(self, workspace: Workspace) -> "ToolResponseOffloader":
        """Use a shared runtime workspace when storage was not injected directly."""
        if self._storage is None:
            self._workspace = workspace
        return self

    @property
    def storage(self) -> WorkspaceStorage:
        """Workspace artifacts area used for persisted tool responses."""
        if self._storage is None:
            if self._workspace is None:
                from omnicoreagent.core.workspace.manager import Workspace

                self._workspace = Workspace.from_config(
                    workspace_dir=self._base_dir,
                    config=self._workspace_config,
                )
            self._storage = self._workspace.artifacts
        return self._storage

    def _ensure_storage_dir(self):
        """Create storage directory if it doesn't exist."""
        self.storage.ensure_root()

        if not self.storage.exists(".gitignore"):
            self.storage.write_text(".gitignore", "*\n!.gitignore\n")

    def _generate_artifact_id(self, tool_name: str, content: str, owner: str | None = None) -> str:
        """Generate a unique but readable artifact ID."""
        content_hash = hashlib.md5(f"{owner or ''}{content}".encode()).hexdigest()[:8]
        timestamp = datetime.now().strftime("%Y%m%d_%H%M%S")

        clean_name = "".join(c if c.isalnum() or c == "_" else "_" for c in tool_name)

        return f"{clean_name}_{timestamp}_{content_hash}"

    def should_offload(self, response: str) -> bool:
        """
        Check if a tool response should be offloaded.

        Args:
            response: The tool response string

        Returns:
            True if the response exceeds configured thresholds
        """
        if not self.config.enabled:
            return False

        if len(response.encode("utf-8")) > self.config.threshold_bytes:
            return True

        token_count = count_tokens(response)
        if token_count > self.config.threshold_tokens:
            return True

        return False

    def get_preview(self, response: str) -> str:
        """
        Generate a preview of the response.

        Uses both line limit and token limit, whichever is more constraining.

        Args:
            response: Full response text

        Returns:
            Truncated preview text
        """
        lines = response.split("\n")

        preview_lines = lines[: self.config.max_preview_lines]
        preview = "\n".join(preview_lines)

        preview_tokens = count_tokens(preview)

        if preview_tokens <= self.config.max_preview_tokens:
            if len(lines) > self.config.max_preview_lines:
                preview += (
                    f"\n... [{len(lines) - self.config.max_preview_lines} more lines]"
                )
            return preview

        target_chars = int(
            len(preview) * (self.config.max_preview_tokens / preview_tokens)
        )
        preview = preview[:target_chars]

        remaining_lines = len(lines) - preview.count("\n")
        preview += f"\n... [truncated, {remaining_lines} more lines]"

        return preview

    def offload(
        self,
        tool_name: str,
        response: str,
        metadata: Optional[Dict[str, Any]] = None,
    ) -> OffloadedResponse:
        """
        Offload a tool response to the file system.

        Args:
            tool_name: Name of the tool that produced the response
            response: Full response text
            metadata: Optional metadata to store alongside

        Returns:
            OffloadedResponse with preview and file reference
        """
        if self._privacy_filter is not None:
            response = self._privacy_filter.redact(response, boundary="workspace")
            metadata = self._privacy_filter.redact(metadata, boundary="workspace")
        self._ensure_storage_dir()
        owner = _current_owner()
        artifact_id = self._generate_artifact_id(tool_name, response, owner)

        extension = self._detect_extension(response)
        filename = f"{artifact_id}{extension}"
        artifact_path = self.storage.location(filename)

        original_tokens = count_tokens(response)
        preview = self.get_preview(response)
        preview_tokens = count_tokens(preview)

        timestamp = datetime.now().isoformat()
        # The note first: a process that dies in between leaves no result that
        # nobody can tell the owner of.
        if self.config.include_metadata:
            meta = {
                "artifact_id": artifact_id,
                "tool_name": tool_name,
                "original_tokens": original_tokens,
                "original_bytes": len(response.encode("utf-8")),
                "timestamp": timestamp,
                "owner": owner,
                **self._who_answers_for_it(),
                "custom": metadata or {},
            }
            self.storage.write_text(
                f"{artifact_id}.meta.json",
                json.dumps(meta, indent=2),
            )

        self.storage.write_text(filename, response)

        offloaded = OffloadedResponse(
            artifact_id=artifact_id,
            artifact_path=str(artifact_path),
            preview=preview,
            original_tokens=original_tokens,
            preview_tokens=preview_tokens,
            tool_name=tool_name,
            timestamp=timestamp,
            storage_key=filename,
            owner=owner,
        )

        self._artifacts[artifact_id] = offloaded
        self._offload_count += 1
        self._tokens_saved += original_tokens - preview_tokens

        logger.info(
            f"Offloaded tool response: {tool_name} -> {artifact_id} "
            f"({original_tokens} → {preview_tokens} tokens, saved {original_tokens - preview_tokens})"
        )

        return offloaded

    def _who_answers_for_it(self) -> dict[str, Any]:
        """For its removal later: the agent whose setting decides, and whether a
        goal's work saved it, which goes on after its runs have ended."""
        from omnicoreagent.core.runs import current_run

        run = current_run()
        if run is None:
            return {"agent": self._agent_name, "memory": None, "for_goal": False}
        return {"agent": run.artifact_agent, "memory": run.artifact_memory, "for_goal": str(run.artifact_session).startswith("goal:")}

    def _detect_extension(self, content: str) -> str:
        """Detect appropriate file extension for content."""
        content_stripped = content.strip()

        if content_stripped.startswith("{") or content_stripped.startswith("["):
            try:
                json.loads(content_stripped)
                return ".json"
            except json.JSONDecodeError:
                pass

        if content_stripped.startswith("<?xml") or content_stripped.startswith("<"):
            return ".xml"

        return ".txt"

    def read_artifact(self, artifact_id: str) -> Optional[str]:
        """
        Read full content of an offloaded artifact.

        Args:
            artifact_id: The artifact ID to read

        Returns:
            Full content string, or None if not found. Inside a run, one that
            belongs to another session is not found.
        """
        if not self._may_read(artifact_id):
            return None
        if artifact_id in self._artifacts:
            artifact = self._artifacts[artifact_id]
            storage_key = artifact.storage_key
            if storage_key and self.storage.exists(storage_key):
                return self.storage.read_text(storage_key)

        for ext in [".txt", ".json", ".xml"]:
            storage_key = f"{artifact_id}{ext}"
            if self.storage.exists(storage_key):
                return self.storage.read_text(storage_key)

        return None

    def _may_read(self, artifact_id: str) -> bool:
        """Whether the run executing now may read this artifact: one agent can
        serve many users, and an ID in one conversation must not open another's."""
        reader = _current_owner()
        if reader is None:
            return True
        if artifact_id.endswith(".meta"):
            return False  # the note beside an artifact, not an artifact
        known = self._artifacts.get(artifact_id)
        owner = known.owner if known is not None else self._stored_owner(artifact_id)
        return owner is None or owner == reader

    def _stored_owner(self, artifact_id: str) -> str | None:
        """The owner written beside an artifact by an earlier process. None for
        one saved before owners were kept, or without ``include_metadata``."""
        note = f"{artifact_id}.meta.json"
        try:
            if not self.storage.exists(note):
                return None
            return json.loads(self.storage.read_text(note)).get("owner")
        except (ValueError, AttributeError):
            return None

    def tail_artifact(self, artifact_id: str, lines: int = 50) -> Optional[str]:
        """
        Read last N lines of an offloaded artifact.

        Args:
            artifact_id: The artifact ID to read
            lines: Number of lines from end

        Returns:
            Last N lines, or None if not found
        """
        content = self.read_artifact(artifact_id)
        if content is None:
            return None

        all_lines = content.split("\n")
        tail_lines = all_lines[-lines:]

        if len(all_lines) > lines:
            return f"... [{len(all_lines) - lines} lines above]\n" + "\n".join(
                tail_lines
            )

        return "\n".join(tail_lines)

    def search_artifact(self, artifact_id: str, query: str) -> Optional[str]:
        """
        Search within an offloaded artifact.

        Args:
            artifact_id: The artifact ID to search
            query: Search query (case-insensitive)

        Returns:
            Matching lines with context, or None if not found
        """
        content = self.read_artifact(artifact_id)
        if content is None:
            return None

        lines = content.split("\n")
        matches = []

        for i, line in enumerate(lines):
            if query.lower() in line.lower():
                start = max(0, i - 1)
                end = min(len(lines), i + 2)
                context_lines = lines[start:end]
                matches.append(f"Line {i + 1}:\n" + "\n".join(context_lines))

        if not matches:
            return f"No matches found for '{query}'"

        result = f"Found {len(matches)} matches for '{query}':\n\n"
        result += "\n---\n".join(matches[:10])

        if len(matches) > 10:
            result += f"\n\n... and {len(matches) - 10} more matches"

        return result

    def saved_before(self, moment: datetime) -> list[SavedResult]:
        """The tool results saved before then. Any other file in there is not
        ours: only a result's own name counts, and a note has to be about it."""
        found: dict[str, dict[str, datetime]] = {}
        for file in self.storage.list_files():
            named = None if file.is_dir else _RESULT_FILE.fullmatch(file.name)
            if named is None:
                continue
            modified = file.modified_at
            if modified.tzinfo is None:  # a store that gives naive local time
                modified = modified.astimezone(timezone.utc)
            found.setdefault(named[1], {})[file.path] = modified
        results = []
        for artifact_id, files in found.items():
            if max(files.values()) >= moment:
                continue
            note, about = f"{artifact_id}.meta.json", {}
            if any(path.endswith(".meta.json") for path in files):
                try:
                    about = json.loads(self.storage.read_text(note))
                    if about["artifact_id"] != artifact_id:
                        continue
                except Exception as exc:  # noqa: BLE001 - it stays.
                    logger.warning(f"Tool result {artifact_id} stays, its note can't be read: {type(exc).__name__}: {exc}")
                    continue
            results.append(
                SavedResult(
                    artifact_id=artifact_id,
                    # The note last: without it, nobody could tell whose the rest is.
                    files=tuple(sorted(files, key=lambda path: path.endswith(".meta.json"))),
                    agent=about.get("agent"), memory=about.get("memory"), owner=about.get("owner"), for_goal=bool(about.get("for_goal")),
                )
            )
        return results

    def remove(self, result: SavedResult) -> None:
        for path in result.files:
            self.storage.delete(path)
        self._artifacts.pop(result.artifact_id, None)

    def let_go_of(self, session_id: str) -> None:
        """A goal was deleted: what its work saved is an ordinary result now."""
        owner = owner_digest(session_id)
        for result in self.saved_before(datetime.max.replace(tzinfo=timezone.utc)):
            if result.owner == owner and result.for_goal:
                note = f"{result.artifact_id}.meta.json"
                about = json.loads(self.storage.read_text(note))
                self.storage.write_text(note, json.dumps({**about, "for_goal": False}, indent=2))

    def cleanup_old_artifacts(self):
        """Remove the results older than ``retention_days``, except a goal's. It
        can't tell which a run in progress still needs: ``agent.prune_tool_results``
        can, and the agent does that by itself once a day."""
        if self.config.retention_days is None:
            return
        cutoff = datetime.now(timezone.utc) - timedelta(days=self.config.retention_days)
        for result in self.saved_before(cutoff):
            if not result.for_goal:
                try:
                    self.remove(result)
                except Exception as e:
                    logger.warning(f"Failed to cleanup artifact {result.artifact_id}: {e}")

    def get_stats(self) -> dict:
        """Get offloading statistics."""
        return {
            "offload_count": self._offload_count,
            "tokens_saved": self._tokens_saved,
            "active_artifacts": len(self._artifacts),
            "config": {
                "enabled": self.config.enabled,
                "threshold_tokens": self.config.threshold_tokens,
                "threshold_bytes": self.config.threshold_bytes,
                "max_preview_tokens": self.config.max_preview_tokens,
            },
        }

    def list_artifacts(self) -> list:
        """List the artifacts of the session whose run is executing; outside a
        run, all that this agent has saved since it started."""
        reader = _current_owner()
        return [
            {
                "id": a.artifact_id,
                "tool": a.tool_name,
                "tokens_saved": a.original_tokens - a.preview_tokens,
                "timestamp": a.timestamp,
            }
            for a in self._artifacts.values()
            if reader is None or a.owner == reader
        ]
