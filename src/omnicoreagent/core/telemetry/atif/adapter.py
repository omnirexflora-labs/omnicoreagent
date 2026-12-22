"""Official ``atif.adapters`` entry-point plugin for OmniCoreAgent native trajectories.

Registered in ``pyproject.toml`` under ``[project.entry-points."atif.adapters"]`` as::

    omnicoreagent = "omnicoreagent.core.telemetry.atif.adapter:OmniCoreAgentAtifAdapter"

This allows ``atif convert --from omnicoreagent``, Harbor 0.31+ native ATIF v2.0
discovery (``harbor run --agent omnicoreagent.harbor:OmniCoreAgentHarbor --atif-version 2``),
and Google Agent Command Center (``agents-cli ui``) to discover and import
OmniCoreAgent native trajectories with zero custom glue code.
"""

from __future__ import annotations

from importlib.metadata import PackageNotFoundError, version
import json
from typing import Any, BinaryIO, ClassVar, Iterator

from atif.adapters.discovery import FilesystemSessionMixin
from atif.adapters.formats import ATIF_V2_EVENTS_FORMAT
from atif.adapters.protocol import (
    ADAPTER_EXTENSION_NAMESPACE,
    AdapterInfo,
    ConvertOptions,
    ConvertResult,
    EmitsFormat,
)
from atif.adapters.streams import write_event_stream

from omnicoreagent.core.telemetry.atif.translator import trajectory_to_atif_events


def _package_version() -> str:
    try:
        return version("omnicoreagent")
    except PackageNotFoundError:
        return "0.0.0+dev"


def _looks_like_omnicoreagent_trajectory(sample: bytes, *, filename: str | None = None) -> bool:
    """Detect native OmniCoreAgent trajectory JSON files while ignoring result.json & ATIF files."""
    if filename:
        lower = filename.lower()
        if lower.endswith((".atif.jsonl", ".atif-e.jsonl", "result.json")):
            return False
    text = sample.decode("utf-8", errors="ignore").lstrip()
    if not text or not text.startswith("{"):
        return False
    # Reject ATIF v2.0 files immediately so we never re-import our own ATIF outputs.
    if '"ATIF-v2.0"' in text[:512] or '"schema_version":"ATIF-' in text[:512]:
        return False
    # Fast structural detection for multi-segment run trajectories or single-segment traces.
    try:
        parsed = json.loads(text)
    except ValueError:
        # Sample may be truncated to the first N bytes: inspect top-level keys heuristically.
        has_segments = '"segments"' in text and '"run_id"' in text
        has_traj_ver = '"trajectory_version"' in text and ('"trace_id"' in text or '"steps"' in text)
        return has_segments or has_traj_ver
    if not isinstance(parsed, dict):
        return False
    if parsed.get("schema") == "omnicoreagent.headless_result/v1":
        return False
    if isinstance(parsed.get("segments"), list) and parsed.get("run_id"):
        return True
    if parsed.get("trajectory_version") is not None and (
        parsed.get("trace_id") or isinstance(parsed.get("steps"), list)
    ):
        return True
    return False


class OmniCoreAgentAtifAdapter(FilesystemSessionMixin):
    """ATIF v2.0 adapter and filesystem session store for OmniCoreAgent native trajectories."""

    format: ClassVar[str] = "omnicoreagent"
    supported_versions: ClassVar[str | None] = None
    emits_format: ClassVar[EmitsFormat] = ATIF_V2_EVENTS_FORMAT
    default_locations: ClassVar[tuple[str, ...]] = ("~/.omnicoreagent",)
    subdirs: ClassVar[tuple[str, ...]] = ()
    skip_dirs: ClassVar[frozenset[str]] = frozenset({"blobs", ".git", "__pycache__"})
    suffixes: ClassVar[tuple[str, ...]] = (".json", ".jsonl")
    exclude_suffixes: ClassVar[tuple[str, ...]] = (".atif.jsonl", ".atif-e.jsonl", "result.json")
    _fast_iter_events: ClassVar[bool] = True

    info: ClassVar[AdapterInfo] = AdapterInfo(
        format="omnicoreagent",
        label="OmniCoreAgent",
        version=_package_version(),
        description="OmniCoreAgent durable multi-segment trajectories with WAL & governance metadata.",
        source="plugin",
        emits_format=ATIF_V2_EVENTS_FORMAT,
        capabilities=("import", "store"),
    )

    def detect(self, sample: bytes, *, filename: str | None = None) -> bool:
        return _looks_like_omnicoreagent_trajectory(sample, filename=filename)

    def iter_events(
        self,
        stream: BinaryIO,
        *,
        options: ConvertOptions | None = None,
    ) -> Iterator[dict[str, Any]]:
        opts = options or ConvertOptions()
        raw = stream.read()
        data = json.loads(raw.decode("utf-8"))
        events = trajectory_to_atif_events(
            data,
            session_id=opts.session_id or None,
            model_name=opts.model or None,
            agent_version=opts.agent_version or None,
        )
        yield from events

    def import_stream(
        self,
        source: BinaryIO,
        destination: BinaryIO,
        *,
        options: ConvertOptions | None = None,
    ) -> ConvertResult:
        return write_event_stream(
            destination,
            self.iter_events(source, options=options),
            options=options,
            meta_extensions={
                ADAPTER_EXTENSION_NAMESPACE: {
                    "name": self.info.format,
                    "version": self.info.version,
                }
            },
        )
