"""Release telemetry event envelope builder."""

from __future__ import annotations

from acme_metrics import record_digest


def build_event_envelope(event_name: str, payload: bytes) -> dict:
    result = record_digest(event_name, payload)
    return {
        "event": result["metric"],
        "digest": result["digest"],
        "schema_version": result["schema_version"],
        "core_version": result["core_version"],
    }
