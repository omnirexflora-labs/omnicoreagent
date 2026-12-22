"""ATIF v2.0 ``TelemetryExporter`` for writing local ATIF bundles and optional Redis Streams.

Plug into ``OmniCoreAgent(..., telemetry_exporters=[{"kind": "atif", "output_dir": ...}])``
so every completed trace automatically emits spec-compliant ``.atif-e.jsonl`` +
``.atif.jsonl`` files (and optionally publishes real-time events to Redis Streams),
and ``record_outcome(...)`` appends a ``com.omnicoreagent.outcome`` extension row
without mutating the original trajectory.
"""

from __future__ import annotations

import asyncio
from pathlib import Path
from typing import Any, Mapping

from omnicoreagent.core.telemetry.atif.blobs import (
    DEFAULT_INLINE_LIMIT_BYTES,
    LocalAtifBlobStore,
)
from omnicoreagent.core.telemetry.atif.outcomes import (
    append_outcome_extension,
    build_outcome_extension_record,
)
from omnicoreagent.core.telemetry.atif.stream import (
    DEFAULT_REDIS_ATIF_STREAM,
    RedisAtifStreamPublisher,
)
from omnicoreagent.core.telemetry.atif.translator import (
    consolidate_to_atif_v2,
    trajectory_to_atif_events,
    write_atif_v2_bundle,
)
from omnicoreagent.core.telemetry.exporters import (
    TelemetryExporter,
    TelemetryExportResult,
)
from omnicoreagent.core.telemetry.models import TelemetryTrace
from omnicoreagent.core.telemetry.normalizer import TelemetryNormalizer


class AtifTelemetryExporter(TelemetryExporter):
    """Telemetry exporter that writes native ATIF v2.0 ``.atif-e.jsonl`` and ``.atif.jsonl`` artifacts."""

    name = "atif"

    def __init__(
        self,
        output_dir: str | Path,
        *,
        blob_dir: str | Path | None = None,
        inline_limit_bytes: int = DEFAULT_INLINE_LIMIT_BYTES,
        write_events: bool = True,
        write_consolidated: bool = True,
        redis_url: str | None = None,
        redis_client: Any | None = None,
        redis_stream_key: str = DEFAULT_REDIS_ATIF_STREAM,
        normalize: bool = True,
    ) -> None:
        self.output_dir = Path(output_dir)
        self.blob_store = LocalAtifBlobStore(Path(blob_dir) if blob_dir else self.output_dir / "blobs")
        self.inline_limit_bytes = inline_limit_bytes
        self.write_events = write_events
        self.write_consolidated = write_consolidated
        self.normalize = normalize
        self._redis_publisher = (
            RedisAtifStreamPublisher(
                client=redis_client,
                redis_url=redis_url,
                stream_key=redis_stream_key,
            )
            if (redis_client is not None or redis_url)
            else None
        )

    def paths_for_trace(self, trace_id: str) -> tuple[Path, Path]:
        safe_id = trace_id.replace("/", "_")
        return (
            self.output_dir / f"{safe_id}.atif-e.jsonl",
            self.output_dir / f"{safe_id}.atif.jsonl",
        )

    async def export_trace(
        self,
        trace: TelemetryTrace,
        *,
        wal_record: Mapping[str, Any] | None = None,
    ) -> TelemetryExportResult:
        export_trace = TelemetryNormalizer().normalize(trace) if self.normalize else trace
        events_path, traj_path = self.paths_for_trace(export_trace.trace_id)

        records = await asyncio.to_thread(
            trajectory_to_atif_events,
            export_trace,
            wal_record=wal_record,
            blob_store=self.blob_store,
            inline_limit_bytes=self.inline_limit_bytes,
        )

        await asyncio.to_thread(
            write_atif_v2_bundle,
            export_trace,
            events_path=events_path if self.write_events else None,
            trajectory_path=traj_path if self.write_consolidated else None,
            wal_record=wal_record,
            blob_store=self.blob_store,
            inline_limit_bytes=self.inline_limit_bytes,
            normalize=True,
        )

        if self._redis_publisher is not None:
            await self._redis_publisher.publish_all(records)

        destination = str(traj_path if self.write_consolidated else events_path)
        return TelemetryExportResult(
            exporter=self.name,
            trace_id=export_trace.trace_id,
            exported_spans=len(export_trace.spans),
            exported_events=len(records),
            destination=destination,
            metadata={
                "schema_version": "ATIF-v2.0",
                "events_path": str(events_path) if self.write_events else None,
                "trajectory_path": str(traj_path) if self.write_consolidated else None,
                "redis_stream": self._redis_publisher.stream_key if self._redis_publisher else None,
            },
        )

    async def append_outcome(
        self,
        trace_id: str,
        outcome: Mapping[str, Any],
        *,
        session_id: str | None = None,
        run_id: str | None = None,
    ) -> dict[str, Any]:
        """Append a delayed ``com.omnicoreagent.outcome`` extension row to the exported ATIF files."""
        ext_record = build_outcome_extension_record(
            outcome,
            session_id=session_id,
            trajectory_id=trace_id,
            run_id=run_id,
        )
        events_path, traj_path = self.paths_for_trace(trace_id)

        def _append_files() -> None:
            if self.write_events and events_path.is_file():
                append_outcome_extension(events_path, ext_record)
            if self.write_consolidated and traj_path.is_file():
                append_outcome_extension(traj_path, ext_record)

        await asyncio.to_thread(_append_files)
        if self._redis_publisher is not None:
            await self._redis_publisher.publish(ext_record)
        return ext_record

    async def close(self) -> None:
        if self._redis_publisher is not None:
            await self._redis_publisher.close()


__all__ = ["AtifTelemetryExporter", "consolidate_to_atif_v2"]
