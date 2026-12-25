<p align="center">
  <picture>
    <source media="(prefers-color-scheme: dark)" srcset="https://raw.githubusercontent.com/omnirexflora-labs/omnicoreagent/main/assets/brand/omnicoreagent-logo-dark.svg">
    <img src="https://raw.githubusercontent.com/omnirexflora-labs/omnicoreagent/main/assets/brand/omnicoreagent-logo-light.svg" alt="OmniCoreAgent" width="420"/>
  </picture>
</p>

<p align="center">
  <strong>Give your agent real work. Keep control.</strong><br />
  <em>Every action checked before it runs. Every run survives a crash without silently redoing anything. Every step on the record.</em>
</p>

<p align="center">
  <a href="https://pepy.tech/projects/omnicoreagent"><img src="https://static.pepy.tech/badge/omnicoreagent" alt="PyPI Downloads"></a>
  <a href="https://badge.fury.io/py/omnicoreagent"><img src="https://badge.fury.io/py/omnicoreagent.svg" alt="PyPI version"></a>
  <a href="https://www.python.org/downloads/"><img src="https://img.shields.io/badge/python-3.12+-blue.svg" alt="Python Version"></a>
  <a href="LICENSE"><img src="https://img.shields.io/badge/license-MIT-green.svg" alt="License"></a>
</p>

<p align="center">
  <a href="https://docs-omnicoreagent.omnirexfloralabs.com/docs">Docs</a> ·
  <a href="https://docs-omnicoreagent.omnirexfloralabs.com/docs/getting-started/quickstart">Quickstart</a> ·
  <a href="./cookbook">Cookbook</a> ·
  <a href="https://github.com/omnirexflora-labs/omnicoreagent-steward-demo">Live Demo</a> ·
  <a href="./benchmarks">Benchmarks</a> ·
  <a href="./engineering/validation/production-proving.md">Proof</a> ·
  <a href="https://docs-omnicoreagent.omnirexfloralabs.com/docs/comparison">How it compares</a> ·
  <a href="./AGENTS.md">For your coding agent</a> ·
  <a href="https://docs-omnicoreagent.omnirexfloralabs.com/docs/changelog#known-issues">Known issues</a> ·
  <a href="https://docs-omnicoreagent.omnirexfloralabs.com/docs/getting-started/use-docs-with-ai-tools">Ask AI</a>
</p>

---

## If your agent dies right after it charges a card, what happens when it restarts?

OmniCoreAgent is a Python agent runtime that never repeats that call on its own. It tells the model that the outcome is unknown and to check first. If the tool has an approval rule, a second attempt waits for a person.

You can test this in about two minutes, with no API key. The script kills a real process right after it pays, resumes the run in a new one, and counts the payments:

```bash
git clone https://github.com/omnirexflora-labs/omnicoreagent.git && cd omnicoreagent
pip install "omnicoreagent[postgres]"            # Python 3.12-3.14; the extra brings SQLAlchemy, for SQLite
python benchmarks/crash_after_approval.py        # Linux or macOS
```

```text
control     10 runs  killed=False  payments=1  ended=success
checks      10 runs  killed=True   payments=1  ended=success
stubborn    10 runs  killed=True   payments=1  ended=awaiting_approval
no-policy   10 runs  killed=True   payments=2  ended=success
```

The last line is there on purpose. With no approval rule, a model that ignores the warning can still pay twice. Put an approval rule or an [idempotency key](https://docs-omnicoreagent.omnirexfloralabs.com/docs/core-concepts/durable-runs#idempotent-tools-and-idempotency-keys) on anything that moves money.

It also does three things you would otherwise build yourself:

- **Checks each action before it runs:** allow it, ask a person, or deny it.
- **Stops at a spending limit:** the cost of a model call is held before the call is made.
- **Records every step** in open formats, including OpenTelemetry and ATIF v2.0.

```bash
pip install omnicoreagent            # Python 3.12-3.14
export LLM_API_KEY=your_api_key      # OpenAI, Anthropic, Gemini, Groq, DeepSeek, Mistral, Azure, OpenRouter, Ollama
```

<p align="center">
  <img src="https://raw.githubusercontent.com/omnirexflora-labs/omnicoreagent/main/assets/how-a-run-works.svg" alt="How a run works: your app calls OmniCoreAgent, which governs every action with a policy, a budget and a sandbox, talks to the model and to tools, and keeps the evidence of the run — the trajectory, outcomes and training records — exported to OTLP, LangSmith, Opik, JSONL and Harbor." width="900"/>
</p>

## Quickstart: governed agent with approval, budget, resume, and outcome

One agent with an `ask` policy gate before a mutating tool, a pre-held `$0.25` spend cap, human argument override on resume, and a trace-backed outcome:

```python
import asyncio
from omnicoreagent import OmniCoreAgent, ToolRegistry
from omnicoreagent.governance import PolicyEffect, PolicyRule, build_default_policy

tools = ToolRegistry()

@tools.register_tool("issue_refund")
def issue_refund(order_id: str, amount: float) -> dict:
    """Refund an order in the billing store."""
    return {"order_id": order_id, "refunded": amount}

policy = build_default_policy("interactive-dev")
policy.rules.ask.append(
    PolicyRule(
        rule_id="ask_before_refund",
        effect=PolicyEffect.ASK,
        capability="tool.local.call",
        target={"tool_name": "issue_refund"},
        reason="Refunds require human approval.",
    )
)

agent = OmniCoreAgent(
    name="support",
    system_instruction="You handle order refunds using the tools. Answer in plain text.",
    model_config={"provider": "openai", "model": "gpt-6.1-terra"},
    local_tools=tools,
    agent_config={
        "governance_config": {
            "enabled": True,
            "policy": policy,
            "budgets": {"request": [{"meter": "model_cost_usd", "limit": 0.25}]},
        }
    },
)

async def main():
    # Runs under the pre-held $0.25 cap and pauses before executing issue_refund.
    result = await agent.run("Refund order 1042 for $42.", session_id="customer-7")
    approval = result["approvals"][0]
    print(result["status"], approval["tool_name"], approval["arguments"])

    # A person approves with an overridden amount, and the run resumes from checkpoint.
    await agent.resolve_approval(
        result["run_id"],
        approval["approval_id"],
        decision="approve",
        approver="alice",
        arguments={"order_id": "1042", "amount": 30.0},
    )
    resumed = await agent.resume(result["run_id"])
    print(resumed["status"], resumed["response"])

    # Attach a delayed outcome and export a training record from the run's trajectory.
    await agent.record_outcome(resumed["run_id"], source="support-lead", reward=1.0, label="resolved")
    [record] = await agent.training_records(run_id=resumed["run_id"])
    print(record["outcomes"][0]["label"], record["outcomes"][0]["reward"])
    await agent.cleanup()

asyncio.run(main())
```

Output:

```text
awaiting_approval issue_refund {'order_id': '1042', 'amount': 42}
success Refunded order 1042 for $30.
resolved 1.0
```

The default policy also blocks raw secret leaks, unapproved host shell commands, and unrestricted network access. Switch providers through one `model_config` ([models](https://docs-omnicoreagent.omnirexfloralabs.com/docs/how-to-guides/models)).

## Native ATIF v2.0, Harbor, and Google Agent Command Center

Stream live ATIF v2.0 events to disk and Redis Streams, then append delayed evaluation outcomes later without touching the original trajectory bytes:

```python
import asyncio
from omnicoreagent import OmniCoreAgent
from omnicoreagent.core.telemetry import AtifTelemetryExporter

exporter = AtifTelemetryExporter(output_dir="./atif_runs", redis_url="redis://localhost:6379/0")
agent = OmniCoreAgent(
    name="triage",
    system_instruction="Summarize the incident and recommend next steps in plain text.",
    model_config={"provider": "openai", "model": "gpt-6.1-terra"},
    telemetry_exporters=[exporter],
)

async def main():
    result = await agent.run("Investigate the checkout latency spike.", session_id="inc-42")
    # Appends a com.omnicoreagent.outcome row while keeping original ATIF bytes intact.
    await agent.record_outcome(result["run_id"], source="ci-verifier", reward=1.0, label="verified")
    await agent.cleanup()

asyncio.run(main())
```

Run the same runtime headless in CI, benchmark on [Harbor](https://github.com/laude-institute/harbor) 0.31+ with native ATIF v2.0 output, or inspect runs live in Google Agent Command Center:

```bash
# Headless CI run with exit code, result.json, and ATIF v2.0 trajectory on disk
omnicoreagent run --agent agent.py --instruction "Fix tests/test_orders.py" --approval-mode deny --output-dir ./out

# Harbor 0.31+ / Terminal-Bench 2.0 trials with native ATIF v2.0 bundles
pip install "omnicoreagent[harbor]"
omnicoreagent harbor run -d terminal-bench@2.0 -m gpt-6.1-terra --atif-version 2 -n 4

# Live inspection via official atif.adapters auto-discovery
agents-cli ui
```

([Headless runs](https://docs-omnicoreagent.omnirexfloralabs.com/docs/how-to-guides/headless-runs), [Harbor](https://docs-omnicoreagent.omnirexfloralabs.com/docs/how-to-guides/harbor), [Outcomes and training records](https://docs-omnicoreagent.omnirexfloralabs.com/docs/how-to-guides/outcomes-and-training))

## Benchmarks

- **Crash after an approved payment:** one payment in 20 of 20 crash runs with an approval rule, two payments in 10 of 10 without one. [Rerun it](./benchmarks/crash_after_approval.py) without an API key.
- **[Terminal-Bench 2.0](./benchmarks/terminal-bench/), 10 of the official tasks:** 9 of 10 passed, the same as Harbor's `terminus-2` baseline on the same model (`gpt-6.1-terra`). It cost about 1.2 cents more per task ($0.031 against $0.019).

An earlier version of this page also claimed 10/10 against 2/10 on our own Governed Ops Suite. That comparison wasn't fair to the baseline, so we withdrew it. [What was wrong with it](https://docs-omnicoreagent.omnirexfloralabs.com/docs/benchmarks#suite-2-governed-ops-suite-withdrawn).

## See it in action

Watch the **[Autonomous Breach Containment Steward](https://github.com/omnirexflora-labs/omnicoreagent-steward-demo)** handle a live local exploit end to end: Redis Streams DLQ and deduplication, Monty `run_code` over 10,000 log lines, a compromised MCP server blocked by `PolicyDeniedError`, a pre-action `ASK` gate with live SecOps override, real OS `SIGKILL (-9)` recovery with zero duplicate key rotations, and an independent exploit re-probe turning `200 OK` into `403 / 401 BLOCKED`:

<p align="center">
  <a href="https://github.com/omnirexflora-labs/omnicoreagent-steward-demo">
    <img src="./assets/steward-demo.gif" alt="OmniCoreAgent Live Demo: Autonomous Breach Containment Steward showing Redis Streams DLQ, Monty Code Mode, poisoned MCP PolicyDeniedError, pre-action ASK override, real OS SIGKILL (-9) recovery, live 403/401 re-probe, and benchmarks." width="900"/>
  </a>
</p>

<p align="center">
  <strong>Clone and run the full demo in under 2 minutes:</strong>
  <a href="https://github.com/omnirexflora-labs/omnicoreagent-steward-demo"><code>omnirexflora-labs/omnicoreagent-steward-demo</code></a>
</p>

## Production capabilities

| Capability | What the runtime provides | Docs |
|---|---|---|
| **Tools & MCP** | Python functions and MCP servers (stdio, SSE, streamable HTTP, OAuth) in one catalog; parallel batches; loop detection by call signature; tool retrieval for large catalogs. | [Local tools](https://docs-omnicoreagent.omnirexfloralabs.com/docs/core-concepts/local-tools), [MCP](https://docs-omnicoreagent.omnirexfloralabs.com/docs/core-concepts/mcp) |
| **Monty Code Mode** | `run_code` executes model-written Python inside [Monty](https://github.com/pydantic/monty); every nested tool call is governed, traced, and pausable on approval. | [Code mode](https://docs-omnicoreagent.omnirexfloralabs.com/docs/core-concepts/code-mode) |
| **Governance & Policies** | `allow`, `ask`, and `deny` rules over every tool, MCP server, shell command prefix (AST-parsed via tree-sitter), sandbox, network, and sub-agent; hashed so policies cannot widen at runtime. | [Security model](https://docs-omnicoreagent.omnirexfloralabs.com/docs/core-concepts/security-model), [Policies](https://docs-omnicoreagent.omnirexfloralabs.com/docs/core-concepts/policies), [Approvals](https://docs-omnicoreagent.omnirexfloralabs.com/docs/core-concepts/approvals) |
| **Sandboxed Execution** | Isolated `execute` tool across Docker, E2B, Modal, Daytona, Vercel, HTTP, or `local` container runtimes; credential isolation, network denial by default, and workspace bridging. | [Execution](https://docs-omnicoreagent.omnirexfloralabs.com/docs/core-concepts/execution), [Providers](https://docs-omnicoreagent.omnirexfloralabs.com/docs/how-to-guides/sandbox-providers) |
| **Durable WAL Runs** | Per-step and per-tool checkpoints across memory, SQL, Redis, and MongoDB; after a `SIGKILL`, never re-runs an interrupted non-idempotent call by itself; takes over runs from dead workers. | [Durable runs](https://docs-omnicoreagent.omnirexfloralabs.com/docs/core-concepts/durable-runs) |
| **Atomic Budgets** | Hard caps in dollars, tokens, calls, and sandbox seconds per request, session, agent, or application (total, day, month); pre-call holds prevent overspend under concurrency. | [Budgets](https://docs-omnicoreagent.omnirexfloralabs.com/docs/core-concepts/budgets) |
| **Memory & Reflection** | Session memory in memory, Redis, Postgres/SQL, or MongoDB; governed workspace `MEMORY.md` with OWASP ASI06 protection; scheduled `ReflectionWorker` proposals behind developer approval; automatic offloading of large tool outputs. | [Memory](https://docs-omnicoreagent.omnirexfloralabs.com/docs/core-concepts/memory), [Workspace memory](https://docs-omnicoreagent.omnirexfloralabs.com/docs/core-concepts/workspace-memory), [Context](https://docs-omnicoreagent.omnirexfloralabs.com/docs/core-concepts/context-engineering) |
| **Sub-agents** | Parent-linked worker traces sharing one budget; worker profiles select per-task model, reasoning effort, tools, and narrower policy rules. | [Sub-agents](https://docs-omnicoreagent.omnirexfloralabs.com/docs/core-concepts/sub-agents) |
| **Background & Events** | Scheduled, manual, and event-driven (`RedisStreamTrigger` + `EventRunBridge` + DLQ) runs backed by SQL, Redis, or MongoDB with deduplication, leases, and restart recovery. | [Background agents](https://docs-omnicoreagent.omnirexfloralabs.com/docs/core-concepts/background-agents), [Events](https://docs-omnicoreagent.omnirexfloralabs.com/docs/core-concepts/events) |
| **ATIF v2.0 & Telemetry** | Full run traces with PII redaction, SHA-256 blob offloading, RL token IDs/logprobs, and native export to ATIF v2.0, Redis Streams, OTLP, LangSmith, Opik, and JSONL. | [Read a run](https://docs-omnicoreagent.omnirexfloralabs.com/docs/how-to-guides/read-a-run), [Telemetry](https://docs-omnicoreagent.omnirexfloralabs.com/docs/how-to-guides/observability), [Privacy](https://docs-omnicoreagent.omnirexfloralabs.com/docs/core-concepts/privacy) |
| **OmniServe** | `omniserve run --agent agent.py` exposes REST and SSE endpoints for runs, approvals, budgets, background tasks, and traces with auth, rate limits, Prometheus metrics, and multi-replica recovery. | [OmniServe](https://docs-omnicoreagent.omnirexfloralabs.com/docs/how-to-guides/omniserve), [Stores and scale](https://docs-omnicoreagent.omnirexfloralabs.com/docs/how-to-guides/stores-and-scale) |

## Tested under failure

We break OmniCoreAgent on purpose in three reference systems:

- **Repository Steward ([`apps/steward/`](./apps/steward)):** A scheduled background agent that reproduces failing tests in a sandbox, applies fixes behind approval, opens pull requests linked to their traces, and triages its own failures.
- **Support Desk ([`apps/support_desk/`](./apps/support_desk)):** Ramped to 100 concurrent refund users, soaked for 30 minutes, and subjected to 11 failure modes (including mid-refund server and database kills) with every refund counted once.
- **Harbor Trials & Proving Log:** **69 findings**, each documenting the failure, root cause, and fix, are published in the [proving log](./engineering/validation/production-proving.md).

See the [capability-by-capability comparison](https://docs-omnicoreagent.omnirexfloralabs.com/docs/comparison) against OpenAI Agents SDK, LangGraph, Pydantic AI, Claude Agent SDK, and CrewAI, including where each alternative is stronger.

## Install only what you use

```bash
pip install "omnicoreagent[serve]"        # OmniServe REST/SSE server
pip install "omnicoreagent[docker]"       # Docker sandboxes (e2b, modal, daytona, vercel also available)
pip install "omnicoreagent[redis]"        # Redis memory and task store (postgres, mongodb also available)
pip install "omnicoreagent[events]"       # Redis Streams event triggers, consumer groups, and DLQ
pip install "omnicoreagent[s3]"           # S3 / R2 workspace storage
pip install "omnicoreagent[tokenizer]"    # Token-exact context and budget estimates
pip install "omnicoreagent[otel]"         # OTLP export (langsmith, opik also available)
pip install "omnicoreagent[codemode]"     # Monty Code Mode (run_code)
pip install "omnicoreagent[harbor]"       # Harbor 0.31+ and Terminal-Bench trials
pip install "omnicoreagent[all]"          # Every extra above except harbor
```

## For coding agents

Working with Claude Code, Codex, Cursor, or another coding agent? Point it at:

- **[`AGENTS.md`](./AGENTS.md):** Package map, CI test commands, and repository guard rules.
- **[`llms.txt`](https://docs-omnicoreagent.omnirexfloralabs.com/llms.txt):** Full documentation index formatted for LLM ingestion, alongside copy-as-markdown and a hosted docs MCP server ([use the docs with AI tools](https://docs-omnicoreagent.omnirexfloralabs.com/docs/getting-started/use-docs-with-ai-tools)).

## Cookbook

[Getting started](./cookbook/getting_started) · [Real applications](./cookbook/real_applications) ·
[Background agents](./cookbook/background_agents) · [OmniServe](./cookbook/omniserve) ·
[Production](./cookbook/production)

## Development

```bash
git clone https://github.com/omnirexflora-labs/omnicoreagent.git && cd omnicoreagent
uv venv && source .venv/bin/activate
uv sync --all-extras --all-groups --locked
pytest tests/
```

See [CONTRIBUTING.md](CONTRIBUTING.md). Architecture plans and specifications live in [`engineering/`](./engineering).

## License and author

MIT (see [LICENSE](LICENSE)). Built by [Abiola Adeshina](https://github.com/Abiorh001) ([@abiorhmangana](https://x.com/abiorhmangana)).
Built on [LiteLLM](https://github.com/BerriAI/litellm), [FastAPI](https://fastapi.tiangolo.com/), and [Pydantic](https://docs.pydantic.dev/).
