"""Unit tests for the release telemetry service."""

from __future__ import annotations

import hashlib
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import acme_core
import acme_metrics
from app import build_event_envelope


def test_envelope_uses_v2_checksum_and_compatible_packages() -> None:
    assert acme_core.__version__ == "2.1.0"
    assert acme_metrics.__version__ == "1.0.0"
    payload = b"release-2026-04-19"
    expected_digest = "v2:" + hashlib.sha256(b"acme-v2:" + payload).hexdigest()[:16]

    env = build_event_envelope("deploy", payload)
    assert env == {
        "event": "deploy",
        "digest": expected_digest,
        "schema_version": 2,
        "core_version": "2.1.0",
    }
