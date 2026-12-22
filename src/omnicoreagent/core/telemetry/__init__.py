from omnicoreagent.core.telemetry.context import (
    TelemetryContext,
    current_telemetry_context,
    reset_telemetry_context,
    set_telemetry_context,
)
from omnicoreagent.core.telemetry.exporters import (
    InMemoryTelemetryExporter,
    JsonlTelemetryExporter,
    LangSmithTelemetryExporter,
    OTelEventRecord,
    OTelSpanRecord,
    OTelTraceMapper,
    OTLPHttpTelemetryExporter,
    OpikTelemetryExporter,
    TelemetryExportError,
    TelemetryExporter,
    TelemetryExportResult,
    build_telemetry_exporter,
    export_trace_to_many,
)
from omnicoreagent.core.telemetry.models import (
    CaptureState,
    FOUNDATION_EVENT_TYPES,
    FOUNDATION_SPAN_KINDS,
    ActorType,
    SpanStatus,
    TelemetryActor,
    TelemetryCapture,
    TelemetryError,
    TelemetryEvent,
    TelemetrySpan,
    TelemetryStreamScope,
    TelemetryTrace,
    TelemetryTraceMetadata,
    TelemetryProvenance,
    TokenUsage,
    TraceFilter,
    TraceEvidenceStatus,
    TraceStatus,
)
from omnicoreagent.core.telemetry.normalizer import TelemetryNormalizer
from omnicoreagent.core.telemetry.evidence import (
    EvidenceReference,
    EvidenceValidationError,
    GenericTraceEvidenceAdapter,
    OmniCoreEvidenceAdapter,
    PORTABLE_EVIDENCE_CONTRACT,
    PORTABLE_EVIDENCE_SCHEMA,
    PORTABLE_EVIDENCE_SCHEMA_VERSION,
    PortableExecutionEvidence,
    validate_portable_evidence_document,
)
from omnicoreagent.core.telemetry.payloads import (
    LocalTelemetryPayloadStore,
    TelemetryPayloadStore,
    WorkspaceTelemetryPayloadStore,
)
from omnicoreagent.core.telemetry.recorder import TelemetryRecorder
from omnicoreagent.core.telemetry.redaction import (
    TelemetryConfig,
    TelemetryPayloadError,
    redact_payload,
)
from omnicoreagent.core.telemetry.store import (
    AbstractTelemetryStore,
    InMemoryTelemetryStore,
    JsonlTelemetryStore,
)
from omnicoreagent.core.telemetry.stream import TelemetryStream

# Lazy-load ATIF v2.0 symbols so importing core telemetry (and initializing an
# agent) does not eagerly pull in `atif` / `pydantic` until ATIF is used.
_ATIF_EXPORTS = frozenset(
    {
        "AtifEventStreamSink",
        "AtifTelemetryExporter",
        "LocalAtifBlobStore",
        "OmniCoreAgentActionNormalizer",
        "OmniCoreAgentAtifAdapter",
        "RedisAtifStreamPublisher",
        "append_outcome_extension",
        "build_outcome_extension_record",
        "consolidate_to_atif_v2",
        "trajectory_to_atif_events",
        "write_atif_v2_bundle",
    }
)


def __getattr__(name: str):
    if name in _ATIF_EXPORTS:
        from omnicoreagent.core.telemetry import atif as _atif_mod

        return getattr(_atif_mod, name)
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")

__all__ = [
    "AbstractTelemetryStore",
    "ActorType",
    "AtifEventStreamSink",
    "AtifTelemetryExporter",
    "CaptureState",
    "FOUNDATION_EVENT_TYPES",
    "FOUNDATION_SPAN_KINDS",
    "InMemoryTelemetryStore",
    "InMemoryTelemetryExporter",
    "JsonlTelemetryStore",
    "LocalAtifBlobStore",
    "LocalTelemetryPayloadStore",
    "JsonlTelemetryExporter",
    "LangSmithTelemetryExporter",
    "OTelEventRecord",
    "OTelSpanRecord",
    "OTelTraceMapper",
    "OTLPHttpTelemetryExporter",
    "OmniCoreAgentActionNormalizer",
    "OmniCoreAgentAtifAdapter",
    "OpikTelemetryExporter",
    "RedisAtifStreamPublisher",
    "SpanStatus",
    "TelemetryActor",
    "TelemetryCapture",
    "TelemetryConfig",
    "TelemetryContext",
    "TelemetryError",
    "TelemetryEvent",
    "TelemetryExportError",
    "TelemetryExporter",
    "TelemetryExportResult",
    "TelemetryNormalizer",
    "EvidenceReference",
    "EvidenceValidationError",
    "GenericTraceEvidenceAdapter",
    "OmniCoreEvidenceAdapter",
    "PortableExecutionEvidence",
    "PORTABLE_EVIDENCE_CONTRACT",
    "PORTABLE_EVIDENCE_SCHEMA",
    "PORTABLE_EVIDENCE_SCHEMA_VERSION",
    "validate_portable_evidence_document",
    "TelemetryPayloadError",
    "TelemetryPayloadStore",
    "TelemetryRecorder",
    "TelemetrySpan",
    "TelemetryStream",
    "TelemetryStreamScope",
    "TelemetryTrace",
    "TelemetryTraceMetadata",
    "TelemetryProvenance",
    "TokenUsage",
    "TraceFilter",
    "TraceEvidenceStatus",
    "TraceStatus",
    "WorkspaceTelemetryPayloadStore",
    "append_outcome_extension",
    "build_outcome_extension_record",
    "build_telemetry_exporter",
    "consolidate_to_atif_v2",
    "current_telemetry_context",
    "export_trace_to_many",
    "reset_telemetry_context",
    "redact_payload",
    "set_telemetry_context",
    "trajectory_to_atif_events",
    "write_atif_v2_bundle",
]
