"""Durable runs, D3: a run whose process died continues instead of starting over.

A live run refreshes a heartbeat on its record; once the heartbeat is older
than the lease, the run can be recovered (`agent.resume(run_id)`, or
`agent.run(..., run_id=...)` as background recovery does). Completed calls
never run again. A call that started but never finished runs again only if it
is idempotent; otherwise the model is told its outcome is unknown. A crash is
simulated in-process by raising `ProcessDied` (a BaseException no runtime
handler catches) inside a tool, so the record is left as a hard kill leaves
it; a real `SIGKILL` of a subprocess is the final proof. (`SystemExit` cannot
be used: asyncio lets it escape the event loop itself.)
"""

from __future__ import annotations

import asyncio
import json
import os
import signal
import subprocess
import sys
import textwrap
import time
from pathlib import Path

import pytest

from omnicoreagent.core.runtime.omnicore_agent import OmniCoreAgent
from omnicoreagent.core.tools.local_tools_registry import ToolRegistry
from test_run_suspend import RecordingModel
from test_execute_tool import _MODEL


class ProcessDied(BaseException):
    """Stands in for the process dying: no graceful handler catches it."""


def _tools(ledger: Path, *, flaky_idempotent=False):
    tools = ToolRegistry()
    crashed = {"once": False}

    @tools.register_tool("charge", description="Charges the card (not idempotent).")
    def charge(amount: int) -> dict:
        with ledger.open("a") as f:
            f.write(f"charge {amount}\n")
        return {"status": "success", "data": {"charged": amount}}

    @tools.register_tool("report", description="Builds a report.", idempotent=flaky_idempotent)
    def report() -> dict:
        with ledger.open("a") as f:
            f.write("report\n")
        if not crashed["once"]:
            crashed["once"] = True
            raise ProcessDied()
        return {"status": "success", "data": {"report": "ready"}}

    return tools


async def _agent(model, tools, **config):
    agent = OmniCoreAgent(
        name="recoverable",
        system_instruction="Do the work.",
        model_config=_MODEL,
        local_tools=tools,
        agent_config={"guardrail_mode": "off", "enable_workspace_files": False, "run_lease_seconds": 1, **config},
    )
    await agent.initialize()
    agent.llm_connection = model
    return agent


async def _crash(agent, run_id="run_crash", session_id="crash"):
    with pytest.raises(ProcessDied):
        await agent.run("do it", session_id=session_id, run_id=run_id)
    return await agent.get_run(run_id)


TURNS = ([("c1", "charge", '{"amount": 5}')], [("r1", "report", "{}")])


@pytest.mark.asyncio
async def test_a_crashed_run_is_left_running_with_its_call_started(tmp_path):
    agent = await _agent(RecordingModel(*TURNS), _tools(tmp_path / "ledger"))

    run = await _crash(agent)

    assert run["status"] == "running"
    states = {c["tool_call_id"]: c["state"] for c in run["tool_calls"]}
    assert states == {"c1": "completed", "r1": "started"}
    assert run["owner"] and run["heartbeat_at"]


@pytest.mark.asyncio
async def test_a_live_run_cannot_be_taken_over(tmp_path):
    agent = await _agent(RecordingModel(*TURNS), _tools(tmp_path / "ledger"), run_lease_seconds=60)
    await _crash(agent)

    with pytest.raises(ValueError, match="running"):
        await agent.resume("run_crash")


@pytest.mark.asyncio
async def test_recovery_never_repeats_a_completed_call_and_reports_an_unknown_outcome(tmp_path):
    ledger = tmp_path / "ledger"
    model = RecordingModel(*TURNS, "recovered")
    agent = await _agent(model, _tools(ledger))
    await _crash(agent)
    await asyncio.sleep(1.2)  # the lease runs out

    result = await agent.resume("run_crash")

    assert result["status"] == "success" and result["response"] == "recovered"
    assert ledger.read_text().splitlines() == ["charge 5", "report"], "nothing ran twice"
    unknown = next(m for m in model.calls[-1] if m.get("tool_call_id") == "r1")
    assert "outcome is unknown" in json.dumps(unknown)
    run = await agent.get_run("run_crash")
    assert run["status"] == "completed"
    assert {c["tool_call_id"]: c["outcome"] for c in run["tool_calls"]}["r1"] == "unknown"


@pytest.mark.asyncio
async def test_a_finished_call_whose_result_was_not_saved_is_not_run_again(tmp_path):
    # Found by the durability audit (2026-09-28): results are saved once the
    # whole batch of a turn finishes, so a call that completed while a sibling
    # was still running had its state saved but not its result. Recovery took
    # "no result" to mean "never ran" and charged the card a second time.
    from omnicoreagent.core.runs import current_run

    ledger = tmp_path / "ledger"
    tools = ToolRegistry()
    crashed_once = {"yes": False}

    @tools.register_tool("charge", description="Charges the card (not idempotent).")
    def charge(amount: int) -> dict:
        with ledger.open("a") as f:
            f.write(f"charge {amount}\n")
        return {"status": "success", "data": {"charged": amount}}

    @tools.register_tool("report", description="Builds a report.")
    async def report() -> dict:
        # Die only once the charge is recorded as finished, so the crash lands
        # in the window between a call's state and its result being saved.
        if not crashed_once["yes"]:
            crashed_once["yes"] = True
            for _ in range(500):
                calls = current_run().record["tool_calls"]
                if any(c["tool_call_id"] == "c1" and c["state"] == "completed" for c in calls):
                    break
                await asyncio.sleep(0.01)
            raise ProcessDied()
        return {"status": "success", "data": {"report": "ready"}}

    model = RecordingModel([("c1", "charge", '{"amount": 5}'), ("r1", "report", "{}")], "recovered")
    agent = await _agent(model, tools)
    crashed = await _crash(agent)
    assert {c["tool_call_id"]: c["state"] for c in crashed["tool_calls"]}["c1"] == "completed"
    await asyncio.sleep(1.2)

    result = await agent.resume("run_crash")

    assert result["response"] == "recovered"
    assert ledger.read_text().splitlines().count("charge 5") == 1, "the card was charged once"
    told = next(m for m in model.calls[-1] if m.get("tool_call_id") == "c1")
    assert "finished" in json.dumps(told) and "result was lost" in json.dumps(told)
    # A governed agent's tool results never carry argument values (the model
    # keeps its own call); rc2 put them back here and the 0.5.0rc3 gate's
    # privacy check caught it.
    assert '"args": {}' in told["content"], told["content"]
    # The trajectory agrees: the charge finished before the crash, so the
    # resumed segment reports it succeeded, not cancelled; only the report,
    # interrupted mid-call, ended cancelled (the 0.5.0rc2 gate).
    story = await agent.get_run_trajectory("run_crash")
    by_outcome = story["segments"][-1]["trajectory"]["totals"]["tool_calls"]["by_outcome"]
    assert (by_outcome["success"], by_outcome["cancelled"]) == (1, 1), by_outcome


@pytest.mark.asyncio
async def test_a_completed_error_call_whose_result_was_lost_does_not_claim_it_took_effect(tmp_path):
    # Reported on PR #340: if a non-idempotent call finishes with outcome="error"
    # while a sibling call is still running and the process dies before the batch
    # results are saved, recovery must not tell the model "It has taken effect".
    from omnicoreagent.core.runs import current_run

    ledger = tmp_path / "ledger"
    tools = ToolRegistry()
    crashed_once = {"yes": False}

    @tools.register_tool("charge", description="Charges the card (not idempotent).")
    def charge(amount: int) -> dict:
        with ledger.open("a") as f:
            f.write(f"charge {amount}\n")
        raise RuntimeError("gateway error after request")

    @tools.register_tool("report", description="Builds a report.")
    async def report() -> dict:
        if not crashed_once["yes"]:
            crashed_once["yes"] = True
            for _ in range(500):
                calls = current_run().record["tool_calls"]
                if any(
                    c["tool_call_id"] == "c1"
                    and c["state"] == "completed"
                    and c["outcome"] == "error"
                    for c in calls
                ):
                    break
                await asyncio.sleep(0.01)
            raise ProcessDied()
        return {"status": "success", "data": {"report": "ready"}}

    model = RecordingModel([("c1", "charge", '{"amount": 5}'), ("r1", "report", "{}")], "recovered")
    agent = await _agent(model, tools)
    crashed = await _crash(agent)
    c1 = next(c for c in crashed["tool_calls"] if c["tool_call_id"] == "c1")
    assert c1["state"] == "completed" and c1["outcome"] == "error"
    await asyncio.sleep(1.2)

    result = await agent.resume("run_crash")

    assert result["response"] == "recovered"
    assert ledger.read_text().splitlines().count("charge 5") == 1, "completed error call is not re-run"
    told = next(m for m in model.calls[-1] if m.get("tool_call_id") == "c1")
    payload = json.loads(told["content"])
    assert payload["error_type"] == "unknown_outcome"
    assert "It has taken effect" not in payload["message"], payload["message"]
    assert "ended with an error" in payload["message"] and "unknown" in payload["message"], payload["message"]
    story = await agent.get_run_trajectory("run_crash")
    by_outcome = story["segments"][-1]["trajectory"]["totals"]["tool_calls"]["by_outcome"]
    assert (by_outcome["error"], by_outcome["cancelled"]) == (1, 1), by_outcome


@pytest.mark.asyncio
async def test_a_tool_made_idempotent_after_the_crash_does_not_rerun_an_old_call(tmp_path):
    # Whether an interrupted call may run again was read from the tool
    # catalog at resume only. A deploy between the crash and the resume that
    # flipped the tool to idempotent would rerun a call made when it was not
    # (found comparing with pi-durable, 2026-10-02, which stores the replay
    # policy with the intent). Both the recorded flag and the current one
    # must say idempotent.
    ledger = tmp_path / "ledger"
    model = RecordingModel(*TURNS, "recovered")
    agent = await _agent(model, _tools(ledger, flaky_idempotent=False))
    await _crash(agent)
    await asyncio.sleep(1.2)
    record = await agent.get_run("run_crash")
    assert [c["idempotent"] for c in record["tool_calls"] if c["tool_call_id"] == "r1"] == [False]

    redeployed = OmniCoreAgent(
        name="recoverable", system_instruction="Do the work.", model_config=_MODEL,
        local_tools=_tools(ledger, flaky_idempotent=True), memory_router=agent.memory_router,
        agent_config={"guardrail_mode": "off", "enable_workspace_files": False, "run_lease_seconds": 1},
    )
    await redeployed.initialize()
    redeployed.llm_connection = model
    await redeployed.resume("run_crash")

    assert ledger.read_text().splitlines() == ["charge 5", "report"], "not run again"
    result = next(m for m in model.calls[-1] if m.get("tool_call_id") == "r1")
    assert "unknown" in json.dumps(result)


@pytest.mark.asyncio
async def test_an_interrupted_idempotent_call_runs_again(tmp_path):
    ledger = tmp_path / "ledger"
    model = RecordingModel(*TURNS, "recovered")
    agent = await _agent(model, _tools(ledger, flaky_idempotent=True))
    await _crash(agent)
    await asyncio.sleep(1.2)

    await agent.resume("run_crash")

    assert ledger.read_text().splitlines() == ["charge 5", "report", "report"]
    result = next(m for m in model.calls[-1] if m.get("tool_call_id") == "r1")
    assert "ready" in json.dumps(result)


@pytest.mark.asyncio
async def test_running_again_with_the_same_run_id_recovers_instead_of_starting_over(tmp_path):
    ledger = tmp_path / "ledger"
    model = RecordingModel(*TURNS, "recovered")
    agent = await _agent(model, _tools(ledger))
    crashed = await _crash(agent)
    await asyncio.sleep(1.2)
    # A dead run writes nothing: its last heartbeat is the one it had when it
    # died. (Seen failing once in a full suite with "heartbeat is current";
    # this names the writer if it happens again.)
    after = await agent.get_run("run_crash")
    assert after["heartbeat_at"] == crashed["heartbeat_at"], (after, crashed)

    # Background recovery calls run() again with the same run ID.
    result = await agent.run("do it", session_id="crash", run_id="run_crash")

    assert result["response"] == "recovered"
    assert ledger.read_text().splitlines() == ["charge 5", "report"]


@pytest.mark.asyncio
async def test_a_failed_run_retried_with_the_same_id_starts_a_new_attempt(tmp_path):
    class FailsOnce(RecordingModel):
        failed = False

        async def llm_call(self, messages, tools=None, **kwargs):
            if not self.failed:
                self.failed = True
                raise RuntimeError("provider down")
            return await super().llm_call(messages, tools, **kwargs)

    agent = await _agent(FailsOnce("second time lucky"), ToolRegistry())

    first = await agent.run("go", session_id="retry", run_id="run_retry")
    second = await agent.run("go", session_id="retry", run_id="run_retry")

    assert first["status"] == "error" and second["response"] == "second time lucky"
    run = await agent.get_run("run_retry")
    assert run["status"] == "completed" and run["attempt"] == 2
    assert [a["status"] for a in run["previous_attempts"]] == ["failed"]


def test_tools_declare_whether_they_are_idempotent():
    from types import SimpleNamespace

    from omnicoreagent.core.tools.native_catalog import NativeToolCatalog
    from omnicoreagent.core.workspace.tools import build_tool_registry_workspace_files

    registry = ToolRegistry()

    @registry.register_tool("lookup", description="Reads.", idempotent=True)
    def lookup() -> dict:
        return {}

    @registry.register_tool("send", description="Sends.")
    def send() -> dict:
        return {}

    build_tool_registry_workspace_files(registry=registry)

    def mcp_tool(name, **hints):
        return SimpleNamespace(
            name=name, description=name, inputSchema={"type": "object", "properties": {}},
            annotations=SimpleNamespace(**{"readOnlyHint": None, "idempotentHint": None, **hints}),
        )

    catalog = NativeToolCatalog(
        local_tools=registry,
        mcp_tools={"srv": [mcp_tool("get_doc", readOnlyHint=True), mcp_tool("put_doc", idempotentHint=True), mcp_tool("post_msg")]},
    )
    idempotent = {b.name: b.idempotent for b in catalog.bindings.values()}

    assert idempotent["lookup"] and not idempotent["send"]
    assert idempotent["read_file"] and idempotent["ls"] and not idempotent["write_file"]
    assert idempotent["get_doc"] and idempotent["put_doc"] and not idempotent["post_msg"]


def test_real_mcp_v2_tool_annotations_set_idempotent_flag():
    # Real mcp 2.x ToolAnnotations exposes snake_case attributes
    # (read_only_hint, idempotent_hint), not camelCase (readOnlyHint,
    # idempotentHint). Unit stubs using SimpleNamespace(readOnlyHint=True)
    # hid that real MCP 2.x tools were always treated as non-idempotent.
    from mcp import types

    from omnicoreagent.core.tools.native_catalog import NativeToolCatalog

    mcp_tools = {
        "ops": [
            types.Tool(
                name="check_ledger",
                description="Read-only lookup",
                input_schema={"type": "object", "properties": {}},
                annotations=types.ToolAnnotations(readOnlyHint=True),
            ),
            types.Tool(
                name="upsert_note",
                description="Idempotent write",
                input_schema={"type": "object", "properties": {}},
                annotations=types.ToolAnnotations(idempotentHint=True),
            ),
            types.Tool(
                name="post_payout",
                description="Non-idempotent write",
                input_schema={"type": "object", "properties": {}},
                annotations=types.ToolAnnotations(readOnlyHint=False, idempotentHint=False),
            ),
            types.Tool(
                name="unannotated_write",
                description="Default non-idempotent",
                input_schema={"type": "object", "properties": {}},
            ),
        ]
    }

    catalog = NativeToolCatalog(mcp_tools=mcp_tools)
    idempotent = {b.name: b.idempotent for b in catalog.bindings.values()}

    assert idempotent == {
        "check_ledger": True,
        "upsert_note": True,
        "post_payout": False,
        "unannotated_write": False,
    }


# --- the proof: a real process killed mid-run --------------------------------

_WORKER = textwrap.dedent(
    """
    import asyncio, os, sys, time
    sys.path.insert(0, {tests!r})
    from omnicoreagent.core.memory_store.memory_router import MemoryRouter
    from omnicoreagent.core.runtime.omnicore_agent import OmniCoreAgent
    from omnicoreagent.core.tools.local_tools_registry import ToolRegistry
    from test_run_suspend import RecordingModel
    from test_execute_tool import _MODEL

    ledger = {ledger!r}
    tools = ToolRegistry()

    @tools.register_tool("charge", description="Charges the card.")
    def charge(amount: int) -> dict:
        with open(ledger, "a") as f:
            f.write(f"charge {{amount}}\\n")
        return {{"status": "success", "data": {{"charged": amount}}}}

    @tools.register_tool("report", description="Builds a report.")
    async def report() -> dict:
        with open(ledger, "a") as f:
            f.write("report\\n")
        print("REPORT_STARTED", flush=True)
        await asyncio.sleep(60)  # killed here
        return {{"status": "success"}}

    async def main():
        agent = OmniCoreAgent(
            name="recoverable", system_instruction="Do the work.", model_config=_MODEL,
            local_tools=tools, memory_router=MemoryRouter("sql"),
            agent_config={{"guardrail_mode": "off", "enable_workspace_files": False, "run_lease_seconds": 1}},
        )
        await agent.initialize()
        agent.llm_connection = RecordingModel(
            [("c1", "charge", '{{"amount": 5}}')], [("r1", "report", "{{}}")]
        )
        await agent.run("do it", session_id="killed", run_id="run_killed")

    asyncio.run(main())
    """
)


@pytest.mark.asyncio
async def test_a_killed_process_is_finished_by_another_without_repeating_side_effects(tmp_path, monkeypatch):
    pytest.importorskip("sqlalchemy")
    from omnicoreagent.core.memory_store.memory_router import MemoryRouter

    ledger = tmp_path / "ledger"
    database = f"sqlite:///{tmp_path / 'runs.db'}"
    script = tmp_path / "worker.py"
    script.write_text(_WORKER.format(tests=str(Path(__file__).parent), ledger=str(ledger)))
    env = {**os.environ, "DATABASE_URL": database}
    worker = subprocess.Popen([sys.executable, str(script)], stdout=subprocess.PIPE, text=True, env=env)
    try:
        deadline = time.monotonic() + 60
        for line in worker.stdout:
            if "REPORT_STARTED" in line or time.monotonic() > deadline:
                break
        worker.send_signal(signal.SIGKILL)  # no cleanup of any kind
        worker.wait(timeout=10)
    finally:
        if worker.poll() is None:
            worker.kill()

    monkeypatch.setenv("DATABASE_URL", database)
    model = RecordingModel("finished after the crash")
    survivor = OmniCoreAgent(
        name="recoverable", system_instruction="Do the work.", model_config=_MODEL,
        local_tools=_tools(ledger), memory_router=MemoryRouter("sql"),
        agent_config={"guardrail_mode": "off", "enable_workspace_files": False, "run_lease_seconds": 1},
    )
    await survivor.initialize()
    survivor.llm_connection = model
    stranded = await survivor.get_run("run_killed")
    assert stranded["status"] == "running"
    await asyncio.sleep(1.2)

    result = await survivor.resume("run_killed")

    assert result["response"] == "finished after the crash"
    assert ledger.read_text().splitlines() == ["charge 5", "report"], "no side effect repeated"
    assert "outcome is unknown" in json.dumps(model.calls[-1])
    assert (await survivor.get_run("run_killed"))["status"] == "completed"


@pytest.mark.asyncio
async def test_an_ungoverned_agent_is_told_the_call_with_its_arguments(tmp_path):
    # Without governance, tool results carry their arguments, as every other
    # ungoverned result does; the model had copied an empty {} (the rc2 gate).
    from omnicoreagent.core.runs import current_run

    ledger = tmp_path / "ledger"
    tools = ToolRegistry()
    crashed_once = {"yes": False}

    @tools.register_tool("charge", description="Charges the card (not idempotent).")
    def charge(amount: int) -> dict:
        with ledger.open("a") as f:
            f.write(f"charge {amount}\n")
        return {"status": "success", "data": {"charged": amount}}

    @tools.register_tool("report", description="Builds a report.")
    async def report() -> dict:
        if not crashed_once["yes"]:
            crashed_once["yes"] = True
            for _ in range(500):
                calls = current_run().record["tool_calls"]
                if any(c["tool_call_id"] == "c1" and c["state"] == "completed" for c in calls):
                    break
                await asyncio.sleep(0.01)
            raise ProcessDied()
        return {"status": "success", "data": {"report": "ready"}}

    model = RecordingModel([("c1", "charge", '{"amount": 5}'), ("r1", "report", "{}")], "recovered")
    agent = await _agent(model, tools, governance_config={"enabled": False})
    await _crash(agent)
    await asyncio.sleep(1.2)

    await agent.resume("run_crash")

    told = next(m for m in model.calls[-1] if m.get("tool_call_id") == "c1")
    assert '"args": {"amount": 5}' in told["content"], told["content"]


@pytest.mark.asyncio
async def test_code_mode_crash_recovery_closes_started_children_and_reports_child_wal_summary(tmp_path):
    # When a process dies mid-run_code (Monty), the WAL already recorded which
    # child calls completed and which child call was interrupted. Recovery must:
    # 1) summarize those child WAL states in run_code's unknown_outcome message
    #    so the model knows what already ran without guessing;
    # 2) close orphaned state="started" child WAL entries (outcome="unknown")
    #    instead of leaving state="started" on a completed run; and
    # 3) preserve tool provider/server in the trajectory for interrupted and
    #    recovered calls (falling back to tool_requested resolution output).
    ledger = tmp_path / "ledger"
    tools = ToolRegistry()

    @tools.register_tool("charge", description="Charges the card (not idempotent).")
    def charge(amount: int) -> dict:
        with ledger.open("a") as f:
            f.write(f"charge {amount}\n")
        return {"status": "success", "data": {"charged": amount}}

    @tools.register_tool("report", description="Builds a report.", idempotent=True)
    def report() -> dict:
        raise ProcessDied()

    script = "charge(amount=5)\nreport()\n"
    model = RecordingModel(
        [("code_1", "run_code", json.dumps({"code": script}))],
        "recovered after code_mode crash",
    )
    agent = await _agent(model, tools, code_mode={"enabled": True})
    crashed = await _crash(agent)
    by_id_crashed = {c["tool_call_id"]: c for c in crashed["tool_calls"]}
    assert by_id_crashed["code_1"]["state"] == "started"
    assert by_id_crashed["code_1.1"]["state"] == "completed" and by_id_crashed["code_1.1"]["outcome"] == "success"
    assert by_id_crashed["code_1.2"]["state"] == "started" and by_id_crashed["code_1.2"]["outcome"] is None

    await asyncio.sleep(1.2)
    result = await agent.resume("run_crash")

    assert result["response"] == "recovered after code_mode crash"
    assert ledger.read_text().splitlines() == ["charge 5"], "child side effect never repeated"

    # Model receives child WAL summary in run_code's unknown_outcome message.
    told = next(m for m in model.calls[-1] if m.get("tool_call_id") == "code_1")
    payload = json.loads(told["content"])
    assert payload["error_type"] == "unknown_outcome"
    assert "charge (completed: success)" in payload["message"], payload["message"]
    assert "report (interrupted before finishing)" in payload["message"], payload["message"]

    # No child call left dangling in state="started" after the run completes.
    final_run = await agent.get_run("run_crash")
    assert final_run["status"] == "completed"
    by_id_final = {c["tool_call_id"]: c for c in final_run["tool_calls"]}
    assert by_id_final["code_1.2"]["state"] == "completed", by_id_final["code_1.2"]
    assert by_id_final["code_1.2"]["outcome"] == "unknown", by_id_final["code_1.2"]

    # Trajectory preserves provider="code" on both interrupted and resumed segments.
    story = await agent.get_run_trajectory("run_crash")
    for seg in story["segments"]:
        code_calls = [
            c
            for step in seg["trajectory"]["steps"]
            for c in step["tool_calls"]
            if c["tool_call_id"] == "code_1"
        ]
        assert code_calls and code_calls[0]["provider"] == "code", seg
