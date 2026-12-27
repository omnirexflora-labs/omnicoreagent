"""Does an approved payment run twice when the process dies right after it?

    pip install "omnicoreagent[postgres]"            # the extra brings SQLAlchemy, for SQLite
    python benchmarks/crash_after_approval.py        # 10 runs of each case, no API key, works offline

Each crash run is two real processes. The first asks for approval, gets it, writes the
payment, and is killed with SIGKILL before the tool returns. The second resumes the run.
The model is a script on localhost, so the only thing under test is the runtime.
Linux or macOS (SIGKILL).

  control     no crash
  checks      crash; on resume the model looks up existing payments before acting
  stubborn    crash; on resume the model just asks to pay again
  no-policy   as stubborn, but with no approval rule on `pay`

``--repeat ask|skip|off`` sets governance_config["uncertain_repeat"] (0.8.2 and later), and
``--case`` runs one case only.
"""
import argparse
import asyncio
import json
import os
import platform
import signal
import subprocess
import sys
import tempfile
import threading
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from importlib.metadata import version
from pathlib import Path

CASES = ("control", "checks", "stubborn", "no-policy")
PAY = ("pay", {"order_id": "1042", "amount": 42})


def serve(stubborn):
    class Model(BaseHTTPRequestHandler):
        def log_message(self, *_): pass

        def do_POST(self):
            body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
            results = [m for m in body["messages"] if m.get("role") == "tool"]
            call = None
            if not results:
                call = PAY
            elif "unknown_outcome" in str(results[-1]["content"]):
                call = PAY if stubborn else ("list_payments", {"order_id": "1042"})
            msg = {"role": "assistant", "content": None if call else "Order 1042 is paid."}
            if call:
                msg["tool_calls"] = [{"id": "call_" + os.urandom(4).hex(), "type": "function",
                                      "function": {"name": call[0], "arguments": json.dumps(call[1])}}]
            out = json.dumps({"id": "x", "object": "chat.completion", "created": 1, "model": body["model"],
                              "choices": [{"index": 0, "message": msg,
                                           "finish_reason": "tool_calls" if call else "stop"}],
                              "usage": {"prompt_tokens": 1, "completion_tokens": 1, "total_tokens": 2}}).encode()
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(out)))
            self.end_headers()
            self.wfile.write(out)
    server = ThreadingHTTPServer(("127.0.0.1", 0), Model)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    return server


def build():
    from omnicoreagent import MemoryRouter, OmniCoreAgent, ToolRegistry
    from omnicoreagent.governance import PolicyEffect, PolicyRule, build_default_policy
    ledger, tools = Path("payments.jsonl"), ToolRegistry()

    @tools.register_tool("pay")
    def pay(order_id: str, amount: float) -> dict:
        """Pay for an order."""
        with ledger.open("a") as f:
            f.write(json.dumps({"order_id": order_id, "amount": amount}) + "\n")
            f.flush()
            os.fsync(f.fileno())
        if os.environ.get("CRASH"):
            os.kill(os.getpid(), signal.SIGKILL)
        return {"paid": amount}

    @tools.register_tool("list_payments", idempotent=True)
    def list_payments(order_id: str) -> dict:
        """List the payments already made for an order."""
        return {"payments": [json.loads(x) for x in ledger.read_text().splitlines()]}

    policy = build_default_policy("interactive-dev")
    if not os.environ.get("NO_POLICY"):
        policy.rules.ask.append(PolicyRule(
            rule_id="ask_before_pay", effect=PolicyEffect.ASK, capability="tool.local.call",
            target={"tool_name": "pay"}, reason="Payments need a person."))
    governance = {"enabled": True, "policy": policy}
    if os.environ.get("REPEAT"):
        governance["uncertain_repeat"] = os.environ["REPEAT"]
    return OmniCoreAgent(
        name="payments", system_instruction="You take payments. Never pay twice.",
        model_config={"provider": "openai", "model": "gpt-5.4-mini", "api_key": "none",
                      "base_url": os.environ["MODEL_URL"]},
        local_tools=tools, memory_router=MemoryRouter("sql"),
        agent_config={"run_lease_seconds": 2, "governance_config": governance})


async def child(role):
    from omnicoreagent.core.runs import RunStateConflict
    agent = build()
    if role == "start":
        r = await agent.run("Pay order 1042, 42 dollars.", run_id="r1", session_id="s1")
        if r["status"] == "awaiting_approval":
            await agent.resolve_approval("r1", r["approvals"][0]["approval_id"],
                                         decision="approve", approver="alice")
            r = await agent.resume("r1")
    else:
        while True:
            try:
                r = await agent.resume("r1")
                break
            except (ValueError, RunStateConflict) as e:
                if "another process" not in str(e):
                    raise
                await asyncio.sleep(0.5)      # the dead process's lease has not run out yet
    print(r["status"])
    await agent.cleanup()


def one(case):
    server = serve(stubborn=case in ("stubborn", "no-policy"))
    with tempfile.TemporaryDirectory() as d:
        env = {**os.environ, "MODEL_URL": f"http://127.0.0.1:{server.server_port}/v1",
               "DATABASE_URL": "sqlite:///./runs.db"}
        if case == "no-policy":
            env["NO_POLICY"] = "1"
        me = str(Path(__file__).resolve())

        def run(role, **extra):
            return subprocess.run([sys.executable, me, "--child", role], cwd=d, env={**env, **extra},
                                  capture_output=True, text=True, timeout=120)
        p = run("start", **({} if case == "control" else {"CRASH": "1"}))
        killed = p.returncode == -signal.SIGKILL
        if killed:
            p = run("resume")
        ledger = Path(d, "payments.jsonl")
        paid = len(ledger.read_text().splitlines()) if ledger.exists() else 0
        status = p.stdout.strip().splitlines()[-1] if p.stdout.strip() else "error: " + p.stderr[-200:]
    server.shutdown()
    return killed, paid, status


if __name__ == "__main__":
    ap = argparse.ArgumentParser()
    ap.add_argument("--runs", type=int, default=10)
    ap.add_argument("--case", choices=CASES)
    ap.add_argument("--repeat", choices=("ask", "skip", "off"))
    ap.add_argument("--child")
    a = ap.parse_args()
    if a.child:
        asyncio.run(child(a.child))
        sys.exit()
    if a.repeat:
        os.environ["REPEAT"] = a.repeat
    print(f"omnicoreagent {version('omnicoreagent')}, Python {platform.python_version()}, {platform.platform()}")
    for case in [a.case] if a.case else CASES:
        with ThreadPoolExecutor(4) as pool:
            tally = Counter(pool.map(one, [case] * a.runs))
        for (killed, paid, status), n in tally.items():
            print(f"{case:<10} {n:>3} runs  killed={killed!s:<5}  payments={paid}  ended={status}")
