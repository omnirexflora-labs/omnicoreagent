"""CLI tests for Layer 4-2: `omnicoreagent export-training` and `omnicoreagent record-outcome`."""

from __future__ import annotations

import asyncio
import json
from http.server import BaseHTTPRequestHandler, HTTPServer
import threading

from click.testing import CliRunner

from omnicoreagent.cli import cli
from test_telemetry_tool_record import ScriptedModel, _agent


def test_cli_record_outcome_and_export_training_offline(tmp_path):
    trace_path = tmp_path / "telemetry" / "traces.jsonl"

    async def _seed():
        agent = await _agent(
            ScriptedModel(("call_1", "lookup", '{"key": "a"}')),
            telemetry_config={"storage": "jsonl", "storage_path": str(trace_path), "capture": "full"},
        )
        first = await agent.run("triage incident 42", session_id="s1")
        second = await agent.run("triage incident 42", session_id="s2")
        await agent.cleanup()
        return first, second

    first, second = asyncio.run(_seed())

    runner = CliRunner()

    # Record delayed outcomes completely offline against traces.jsonl (no LLM or server).
    r1 = runner.invoke(
        cli,
        [
            "record-outcome",
            "--telemetry-path",
            str(trace_path),
            "--run-id",
            first["run_id"],
            "--source",
            "github",
            "--reward",
            "1.0",
            "--label",
            "merged",
            "--detail",
            '{"pr": 42}',
        ],
    )
    assert r1.exit_code == 0, r1.output
    out1 = json.loads(r1.output)
    assert out1["reward"] == 1.0 and out1["label"] == "merged" and out1["detail"] == {"pr": 42}

    r2 = runner.invoke(
        cli,
        [
            "record-outcome",
            "--telemetry-path",
            str(trace_path),
            "--run-id",
            second["run_id"],
            "--source",
            "github",
            "--reward",
            "0.0",
            "--label",
            "closed_unmerged",
        ],
    )
    assert r2.exit_code == 0, r2.output

    # Export SFT filtered to --outcome-only --min-reward 0.5
    sft_out = tmp_path / "sft.jsonl"
    manifest_out = tmp_path / "sft.manifest.json"
    res_sft = runner.invoke(
        cli,
        [
            "export-training",
            "--telemetry-path",
            str(trace_path),
            "--format",
            "sft",
            "--outcome-only",
            "--min-reward",
            "0.5",
            "--output",
            str(sft_out),
            "--manifest-out",
            str(manifest_out),
        ],
    )
    assert res_sft.exit_code == 0, res_sft.output
    lines = [json.loads(line) for line in sft_out.read_text(encoding="utf-8").splitlines() if line.strip()]
    assert len(lines) == 1
    assert lines[0]["messages"][-1]["role"] == "assistant"
    manifest = json.loads(manifest_out.read_text(encoding="utf-8"))
    assert [r["run_id"] for r in manifest["records"]] == [first["run_id"]]

    # Export eval dataset to stdout
    res_eval = runner.invoke(
        cli,
        [
            "export-training",
            "--telemetry-path",
            str(trace_path),
            "--format",
            "eval",
            "--outcome-only",
        ],
    )
    assert res_eval.exit_code == 0, res_eval.output
    eval_rows = [json.loads(line) for line in res_eval.output.splitlines() if line.strip().startswith("{")]
    assert len(eval_rows) == 2
    assert {row["metadata"]["reward"] for row in eval_rows} == {0.0, 1.0}


def test_cli_record_outcome_via_http_server():
    captured: dict = {}

    class Handler(BaseHTTPRequestHandler):
        def do_POST(self):
            length = int(self.headers.get("Content-Length", "0"))
            body = json.loads(self.rfile.read(length).decode("utf-8"))
            captured["path"] = self.path
            captured["auth"] = self.headers.get("Authorization")
            captured["body"] = body
            resp = json.dumps({"outcome_id": "outcome_http_1", **body}).encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(resp)))
            self.end_headers()
            self.wfile.write(resp)

        def log_message(self, format, *args):
            return

    server = HTTPServer(("127.0.0.1", 0), Handler)
    port = server.server_address[1]
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        runner = CliRunner()
        res = runner.invoke(
            cli,
            [
                "record-outcome",
                "--server",
                f"http://127.0.0.1:{port}",
                "--api-key",
                "tok-test-123",
                "--run-id",
                "run_xyz",
                "--source",
                "github",
                "--reward",
                "1.0",
                "--label",
                "merged",
            ],
        )
        assert res.exit_code == 0, res.output
        assert captured["path"] == "/runs/run_xyz/outcome"
        assert captured["auth"] == "Bearer tok-test-123"
        assert captured["body"]["reward"] == 1.0
        assert captured["body"]["label"] == "merged"
    finally:
        server.shutdown()
        server.server_close()
