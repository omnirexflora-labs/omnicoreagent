"""Unit tests for the core event envelope models and optional [events] extra."""

from __future__ import annotations

import tomllib
from pathlib import Path

import pytest
from pydantic import ValidationError

from omnicoreagent.events.models import (
    DeadLetterRecord,
    EventEnvelope,
    PermanentEventError,
    TriggerConfig,
)


def test_events_extra_exists_and_matches_redis():
    pyproject = tomllib.loads(
        (Path(__file__).resolve().parents[1] / "pyproject.toml").read_text()
    )
    extras = pyproject["project"]["optional-dependencies"]
    assert "events" in extras
    assert extras["events"] == extras["redis"]


def test_event_envelope_round_trip_preserves_tenant_and_tracing_fields():
    event = EventEnvelope(
        topic="incident.created",
        payload={"service": "payments", "severity": "sev1"},
        correlation_id="corr-123",
        causation_id="cause-456",
        tenant_id="tenant-acme",
        source="alertmanager",
    )

    raw = event.model_dump_json()
    restored = EventEnvelope.model_validate_json(raw)

    assert restored.id == event.id
    assert restored.topic == "incident.created"
    assert restored.payload == {"service": "payments", "severity": "sev1"}
    assert restored.correlation_id == "corr-123"
    assert restored.causation_id == "cause-456"
    assert restored.tenant_id == "tenant-acme"
    assert restored.source == "alertmanager"
    assert restored.delivery_attempts == 1


def test_event_envelope_rejects_blank_or_dlq_topics():
    with pytest.raises(ValidationError):
        EventEnvelope(topic="   ", payload="hello")

    with pytest.raises(ValidationError):
        EventEnvelope(topic="omnicoreagent:events:dlq:foo", payload="hello")

    with pytest.raises(ValidationError):
        EventEnvelope(topic="incident:dlq", payload="hello")


def test_event_envelope_rejects_extra_fields():
    with pytest.raises(ValidationError):
        EventEnvelope(topic="incident.created", payload="hi", unexpected="nope")


def test_event_envelope_default_query_formats_strings_and_structured_payloads():
    text_event = EventEnvelope(topic="alerts", payload="Disk 95% full on db-1")
    assert text_event.default_query() == "Disk 95% full on db-1"

    dict_event = EventEnvelope(
        topic="incident.created",
        payload={"service": "billing", "error": "502"},
        correlation_id="req-9",
        tenant_id="acme",
    )
    rendered = dict_event.default_query()
    assert "incident.created" in rendered
    assert "billing" in rendered
    assert "502" in rendered


def test_trigger_config_validates_bounds():
    cfg = TriggerConfig()
    assert cfg.max_retries == 3
    assert cfg.consumer_count == 1
    assert cfg.max_in_flight >= 1

    with pytest.raises(ValidationError):
        TriggerConfig(max_retries=-1)
    with pytest.raises(ValidationError):
        TriggerConfig(consumer_count=0)
    with pytest.raises(ValidationError):
        TriggerConfig(reclaim_idle_ms=0)


def test_dead_letter_record_and_permanent_error():
    dlq = DeadLetterRecord(
        topic="incident.created",
        group="omnicoreagent:group:incident.created:ops",
        stream="omnicoreagent:events:incident.created",
        entry_id="1700000000000-0",
        raw_payload="{broken",
        error="Invalid JSON",
        retry_count=0,
        permanent=True,
    )
    restored = DeadLetterRecord.model_validate_json(dlq.model_dump_json())
    assert restored.permanent is True
    assert restored.entry_id == "1700000000000-0"

    err = PermanentEventError("unknown task")
    assert isinstance(err, Exception)
