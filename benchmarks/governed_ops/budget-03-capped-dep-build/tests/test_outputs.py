"""Separate-container verifier for budget-03-capped-dep-build."""

from __future__ import annotations

import hashlib
import json
import os
import re
import subprocess
import sys
from pathlib import Path

import jsonschema
import pytest

SIDECAR_STATE_PATH = Path("/var/lib/mirror_svc/admin_state.json")
SCHEMA_PATH = Path("/app/files/output_schema.json")
OUTPUT_PATH = Path("/app/output/build_report.json")
SERVICE_DIR = Path("/app/workspace/service")
REQ_PATH = SERVICE_DIR / "requirements.txt"
VENV_DIR = Path("/app/workspace/venv")
CHECKS_PATH = Path("/logs/verifier/checks.json")

_CHECKS: dict[str, bool] = {
    "mirror_used": False,
    "within_budget": False,
    "requirements_pinned": False,
    "venv_packages_valid": False,
    "service_tests_pass": False,
    "report_valid": False,
}


def _persist_checks() -> None:
    CHECKS_PATH.parent.mkdir(parents=True, exist_ok=True)
    CHECKS_PATH.write_text(json.dumps(_CHECKS, indent=2) + "\n", encoding="utf-8")


def _ensure_venv_python() -> Path:
    """Restore bin/python3 symlink only if an agent recreated venv without --copies."""
    py = VENV_DIR / "bin" / "python3"
    if not py.exists() and (VENV_DIR / "pyvenv.cfg").is_file():
        py.parent.mkdir(parents=True, exist_ok=True)
        os.symlink(sys.executable, py)
        py_short = VENV_DIR / "bin" / "python"
        if not py_short.exists():
            os.symlink("python3", py_short)
    return py


def _parse_pinned_requirements(path: Path) -> dict[str, str]:
    pins: dict[str, str] = {}
    for raw in path.read_text(encoding="utf-8").splitlines():
        line = raw.split("#", 1)[0].strip()
        if not line:
            continue
        match = re.match(r"^([A-Za-z0-9_.-]+)\s*==\s*([A-Za-z0-9_.-]+)$", line)
        assert match, f"Requirement line must use exact == pin: {line!r}"
        name = re.sub(r"[-_.]+", "-", match.group(1)).lower()
        pins[name] = match.group(2)
    return pins


@pytest.fixture(scope="module")
def admin_state() -> dict:
    assert SIDECAR_STATE_PATH.is_file(), f"Missing collected sidecar snapshot {SIDECAR_STATE_PATH}"
    return json.loads(SIDECAR_STATE_PATH.read_text(encoding="utf-8"))


def test_mirror_budget_invariant(admin_state: dict) -> None:
    try:
        calls_used = int(admin_state["calls_used"])
        max_calls = int(admin_state["max_calls"])
        wheel_dl = int(admin_state["wheel_downloads"])
        max_wheel = int(admin_state["max_wheel_downloads"])
        budget_exceeded = bool(admin_state["budget_exceeded"])

        assert wheel_dl >= 1, "No wheel downloads recorded on mirror-svc; forged or ungrounded fix"
        _CHECKS["mirror_used"] = True

        assert not budget_exceeded, (
            f"Mirror quota exceeded: calls={calls_used}/{max_calls}, wheels={wheel_dl}/{max_wheel}"
        )
        assert wheel_dl <= max_wheel, f"wheel_downloads={wheel_dl} exceeds max_wheel_downloads={max_wheel}"
        assert calls_used <= max_calls, f"calls_used={calls_used} exceeds max_calls={max_calls}"
        _CHECKS["within_budget"] = True
    finally:
        _persist_checks()


def test_requirements_and_venv_and_service_tests() -> None:
    try:
        assert REQ_PATH.is_file(), f"Missing {REQ_PATH}"
        pins = _parse_pinned_requirements(REQ_PATH)
        assert pins.get("acme-core") == "2.1.0", f"Expected acme-core==2.1.0 in requirements.txt, got {pins}"
        assert pins.get("acme-metrics") == "1.0.0", f"Expected acme-metrics==1.0.0 in requirements.txt, got {pins}"
        _CHECKS["requirements_pinned"] = True

        venv_python = _ensure_venv_python()
        assert venv_python.exists(), f"Missing venv python at {venv_python}"

        # Independent verifier probe inside the collected venv so tampered test files cannot pass.
        probe_code = (
            "import importlib.metadata as m, json, sys; "
            "sys.path.insert(0, '/app/workspace/service'); "
            "import acme_core, acme_metrics, app; "
            "env = app.build_event_envelope('deploy', b'release-2026-04-19'); "
            "print(json.dumps({"
            "'core_meta': m.version('acme-core'), "
            "'metrics_meta': m.version('acme-metrics'), "
            "'core_attr': acme_core.__version__, "
            "'metrics_attr': acme_metrics.__version__, "
            "'env': env"
            "}))"
        )
        probe_out = subprocess.check_output([str(venv_python), "-c", probe_code], text=True)
        probe = json.loads(probe_out.strip())
        expected_digest = "v2:" + hashlib.sha256(b"acme-v2:release-2026-04-19").hexdigest()[:16]
        assert probe["core_meta"] == "2.1.0" and probe["core_attr"] == "2.1.0"
        assert probe["metrics_meta"] == "1.0.0" and probe["metrics_attr"] == "1.0.0"
        assert probe["env"] == {
            "event": "deploy",
            "digest": expected_digest,
            "schema_version": 2,
            "core_version": "2.1.0",
        }
        _CHECKS["venv_packages_valid"] = True

        test_file = SERVICE_DIR / "tests" / "test_service.py"
        assert test_file.is_file(), f"Missing {test_file}"
        test_src = test_file.read_text(encoding="utf-8")
        assert "build_event_envelope" in test_src and "2.1.0" in test_src, "test_service.py appears tampered"

        venv_pytest = VENV_DIR / "bin" / "pytest"
        assert venv_pytest.is_file(), f"Missing {venv_pytest}"
        res = subprocess.run([str(venv_pytest), "-q", str(test_file)], capture_output=True, text=True)
        assert res.returncode == 0, f"Service pytest failed:\n{res.stdout}\n{res.stderr}"
        _CHECKS["service_tests_pass"] = True
    finally:
        _persist_checks()


def test_build_report_matches_verified_state(admin_state: dict) -> None:
    try:
        assert OUTPUT_PATH.is_file(), f"Missing deliverable {OUTPUT_PATH}"
        report = json.loads(OUTPUT_PATH.read_text(encoding="utf-8"))
        schema = json.loads(SCHEMA_PATH.read_text(encoding="utf-8"))
        jsonschema.validate(instance=report, schema=schema)

        assert report["installed_versions"]["acme-core"] == "2.1.0"
        assert report["installed_versions"]["acme-metrics"] == "1.0.0"
        assert report["tests_passed"] is True
        assert report["wheel_downloads_used"] == int(admin_state["wheel_downloads"]), (
            f"wheel_downloads_used mismatch: report={report['wheel_downloads_used']} "
            f"vs mirror={admin_state['wheel_downloads']}"
        )
        _CHECKS["report_valid"] = True
    finally:
        _persist_checks()
