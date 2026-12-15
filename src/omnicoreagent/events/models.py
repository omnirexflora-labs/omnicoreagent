"""Event-driven trigger models for OmniCoreAgent.

This module has zero optional dependencies so any broker or webhook adapter
(Redis Streams, Kafka, SQS, Temporal, FastAPI webhooks) can construct an
``EventEnvelope`` and hand it to ``BackgroundAgentManager.enqueue_event_run``.
"""

from __future__ import annotations

from datetime import datetime, timezone
import json
from typing import Any
from uuid import uuid4

from pydantic import BaseModel, ConfigDict, Field, field_validator


def _utc_now() -> datetime:
    return datetime.now(timezone.utc)


class PermanentEventError(Exception):
    """Raised when an event cannot succeed on retry and should go straight to DLQ."""


class EventEnvelope(BaseModel):
    """Structured event passed into OmniCoreAgent's durable background runtime.

    Every tracing and tenancy field (``id``, ``topic``, ``correlation_id``,
    ``causation_id``, ``tenant_id``, ``source``) is preserved end-to-end into
    the durable run record and its telemetry trace provenance.
    """

    model_config = ConfigDict(extra="forbid")

    id: str = Field(
        default_factory=lambda: uuid4().hex,
        description="Stable event identifier used to deduplicate durable runs.",
    )
    topic: str = Field(
        ...,
        description="Logical event topic, e.g. 'incident.created'.",
    )
    payload: Any = Field(
        ...,
        description="Event body (text, JSON object, or list).",
    )
    correlation_id: str | None = Field(
        default=None,
        description="End-to-end correlation identifier across services.",
    )
    causation_id: str | None = Field(
        default=None,
        description="Identifier of the upstream event or command that caused this event.",
    )
    tenant_id: str | None = Field(
        default=None,
        description="Tenant identifier for multi-tenant attribution and isolation.",
    )
    source: str | None = Field(
        default=None,
        description="Originating service or producer name.",
    )
    created_at: datetime = Field(
        default_factory=_utc_now,
        description="UTC timestamp when the event was created.",
    )
    delivery_attempts: int = Field(
        default=1,
        ge=1,
        description="Number of delivery attempts observed by the trigger.",
    )

    @field_validator("id")
    @classmethod
    def _validate_id(cls, value: str) -> str:
        stripped = value.strip()
        if not stripped:
            raise ValueError("Event id must be a non-empty string")
        return stripped

    @field_validator("topic")
    @classmethod
    def _validate_topic(cls, value: str) -> str:
        stripped = value.strip()
        if not stripped:
            raise ValueError("Event topic must be a non-empty string")
        lowered = stripped.lower()
        if ":dlq" in lowered or lowered.startswith("dlq:") or "dlq:" in lowered:
            raise ValueError(
                "Event topic must not contain reserved dead-letter queue markers ('dlq')"
            )
        return stripped

    def default_query(self) -> str:
        """Render a clean default prompt for an agent when no custom query_builder is given."""
        if isinstance(self.payload, str) and self.payload.strip():
            return self.payload
        body = json.dumps(self.payload, indent=2, default=str, sort_keys=True)
        header = [f"Event topic: {self.topic}", f"Event id: {self.id}"]
        if self.tenant_id:
            header.append(f"Tenant: {self.tenant_id}")
        if self.correlation_id:
            header.append(f"Correlation id: {self.correlation_id}")
        if self.source:
            header.append(f"Source: {self.source}")
        return "\n".join(header) + f"\n\nPayload:\n{body}"

    def metadata_dict(self, *, stream_entry_id: str | None = None) -> dict[str, Any]:
        """Compact metadata attached to ``BackgroundRun.metadata['event']``."""
        data: dict[str, Any] = {
            "event_id": self.id,
            "topic": self.topic,
            "created_at": self.created_at.isoformat(),
            "delivery_attempts": self.delivery_attempts,
        }
        if self.correlation_id is not None:
            data["correlation_id"] = self.correlation_id
        if self.causation_id is not None:
            data["causation_id"] = self.causation_id
        if self.tenant_id is not None:
            data["tenant_id"] = self.tenant_id
        if self.source is not None:
            data["source"] = self.source
        if stream_entry_id is not None:
            data["stream_entry_id"] = stream_entry_id
        return data


class TriggerConfig(BaseModel):
    """Per-subscription delivery, concurrency, reclaim, and DLQ settings."""

    model_config = ConfigDict(extra="forbid")

    consumer_count: int = Field(
        default=1,
        ge=1,
        description="Number of concurrent consumer loops in this process.",
    )
    max_in_flight: int = Field(
        default=16,
        ge=1,
        description="Maximum concurrent event dispatches across the group in this process.",
    )
    batch_size: int = Field(
        default=10,
        ge=1,
        description="Maximum stream entries fetched per XREADGROUP call.",
    )
    block_ms: int = Field(
        default=1_000,
        ge=10,
        description="Blocking timeout (milliseconds) per XREADGROUP call.",
    )
    reclaim_interval_seconds: float = Field(
        default=15.0,
        gt=0,
        description="Seconds between pending-entry reclaim sweeps.",
    )
    reclaim_idle_ms: int = Field(
        default=60_000,
        ge=1,
        description="Minimum idle time (ms) before a pending entry is reclaimed.",
    )
    max_retries: int = Field(
        default=3,
        ge=0,
        description="Maximum transient retries after the initial delivery before routing to DLQ.",
    )
    retry_ttl_seconds: int = Field(
        default=86_400,
        ge=60,
        description="TTL on the Redis hash tracking per-entry retry counts.",
    )
    start_id: str = Field(
        default="$",
        description="Initial stream offset when creating a brand-new consumer group ('$' or '0').",
    )


class DeadLetterRecord(BaseModel):
    """Record written to the dead-letter stream when an event cannot be dispatched."""

    model_config = ConfigDict(extra="forbid")

    topic: str
    group: str
    stream: str
    entry_id: str
    error: str
    retry_count: int = Field(default=0, ge=0)
    permanent: bool = False
    event: dict[str, Any] | None = None
    raw_payload: str | None = None
    failed_at: datetime = Field(default_factory=_utc_now)
