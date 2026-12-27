"""One conversation's saved tool results are not another's to read.

A large tool result is saved as an artifact, and the agent is given tools to
list and read it back. They covered the whole agent: with one agent serving
several users, one session listed and read what another had saved
(2026-12-27).
"""

from __future__ import annotations

import json

import pytest

from omnicoreagent import MemoryRouter
from omnicoreagent.core.runs import RunTracker
from omnicoreagent.core.workspace.artifacts import ToolResponseOffloader


def _offloader(tmp_path, **config):
    return ToolResponseOffloader(
        config={"enabled": True, "threshold_bytes": 10, **config}, base_dir=str(tmp_path)
    )


def _run(session_id, run_id=None):
    return RunTracker(
        MemoryRouter("in_memory"), run_id=run_id or f"run_{session_id}",
        session_id=session_id, agent_name="desk",
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("restarted", [False, True])
async def test_another_session_cannot_list_or_read_it(tmp_path, restarted):
    offloader = _offloader(tmp_path)
    async with _run("alice").active():
        saved = offloader.offload("orders", "alice's orders\n" * 20)
    if restarted:
        offloader = _offloader(tmp_path)

    async with _run("bob").active():
        assert offloader.list_artifacts() == []
        assert offloader.read_artifact(saved.artifact_id) is None
        assert offloader.tail_artifact(saved.artifact_id) is None
        assert offloader.search_artifact(saved.artifact_id, "alice") is None
        assert offloader.read_artifact(f"{saved.artifact_id}.meta") is None
    async with _run("alice", "a later run").active():
        assert "alice's orders" in offloader.read_artifact(saved.artifact_id)


@pytest.mark.asyncio
async def test_the_same_result_saved_by_two_sessions_is_two_artifacts(tmp_path):
    offloader = _offloader(tmp_path)
    saved = {}
    for session in ("alice", "bob"):
        async with _run(session).active():
            saved[session] = offloader.offload("rates", "the same text " * 20)

    assert saved["alice"].artifact_id != saved["bob"].artifact_id
    async with _run("alice").active():
        assert [a["id"] for a in offloader.list_artifacts()] == [saved["alice"].artifact_id]


@pytest.mark.asyncio
async def test_a_lead_reads_what_its_worker_saved(tmp_path):
    offloader = _offloader(tmp_path)
    async with _run("alice").active():
        worker = _run("a session of its own")
        async with worker.active():
            saved = offloader.offload("search", "found it\n" * 20)
        assert "found it" in offloader.read_artifact(saved.artifact_id)
    # A worker resumed alone, in another process, still belongs to its lead.
    again = RunTracker.from_record(
        worker.store, {**json.loads(json.dumps(worker.record)), "version": 1}
    )
    async with again.active():
        assert offloader.read_artifact(saved.artifact_id)


@pytest.mark.asyncio
async def test_an_application_outside_a_run_and_an_older_artifact_still_read(tmp_path):
    offloader = _offloader(tmp_path)
    async with _run("alice").active():
        saved = offloader.offload("orders", "alice's orders\n" * 20)
    assert offloader.read_artifact(saved.artifact_id)
    assert len(offloader.list_artifacts()) == 1

    note = tmp_path / "artifacts" / f"{saved.artifact_id}.meta.json"
    if not note.exists():
        (note,) = tmp_path.rglob(f"{saved.artifact_id}.meta.json")
    kept = json.loads(note.read_text())
    del kept["owner"]
    note.write_text(json.dumps(kept))
    async with _run("bob").active():
        assert _offloader(tmp_path).read_artifact(saved.artifact_id)
