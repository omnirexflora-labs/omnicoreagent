<p align="center">
  <picture>
    <source media="(prefers-color-scheme: dark)" srcset="https://raw.githubusercontent.com/omnirexflora-labs/omnicoreagent/main/assets/brand/omnicoreagent-logo-dark.svg">
    <img src="https://raw.githubusercontent.com/omnirexflora-labs/omnicoreagent/main/assets/brand/omnicoreagent-logo-light.svg" alt="OmniCoreAgent" width="420"/>
  </picture>
</p>

<p align="center">
  <strong>Give your agent real work. Keep control.</strong><br />
  <em>Every tool call is checked before it runs. Runs can resume after a crash. Every step is on the record.</em>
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
  <a href="https://github.com/omnirexflora-labs/omnicoreagent-steward-demo">Demo</a> ·
  <a href="./benchmarks">Benchmarks</a> ·
  <a href="./engineering/validation/production-proving.md">What broke in testing</a> ·
  <a href="https://docs-omnicoreagent.omnirexfloralabs.com/docs/comparison">How it compares</a> ·
  <a href="./AGENTS.md">For your coding agent</a> ·
  <a href="https://docs-omnicoreagent.omnirexfloralabs.com/docs/changelog#known-issues">Known issues</a> ·
  <a href="https://docs-omnicoreagent.omnirexfloralabs.com/docs/getting-started/use-docs-with-ai-tools">Ask AI</a>
</p>

---

## If your agent dies right after it charges a card, what happens when it restarts?

OmniCoreAgent is a Python agent runtime. When it resumes the run, it doesn't repeat that call on its own. It tells the model that the outcome is unknown and to check first. If the model asks for the call again anyway, [a person is asked first](https://docs-omnicoreagent.omnirexfloralabs.com/docs/core-concepts/durable-runs#if-the-model-asks-for-a-lost-call-again).

One case does run a call again: a tool you mark as safe to repeat. Up to 0.8.0 there was a second: a [background task with retries turned on](https://docs-omnicoreagent.omnirexfloralabs.com/docs/core-concepts/background-agents) started over if its worker was shut down in the middle of a run.

You can test this yourself, with no API key. The script kills a real process right after it pays, resumes the run in a new one, and counts the payments:

```bash
git clone https://github.com/omnirexflora-labs/omnicoreagent.git && cd omnicoreagent
pip install "omnicoreagent[postgres]"            # Python 3.12-3.14; the extra brings SQLAlchemy, for SQLite
python benchmarks/crash_after_approval.py        # Linux or macOS
```

```text
control     10 runs  killed=False  payments=1  ended=success
checks      10 runs  killed=True   payments=1  ended=success
stubborn    10 runs  killed=True   payments=1  ended=awaiting_approval
no-policy   10 runs  killed=True   payments=1  ended=awaiting_approval
```

In the last two cases the model ignores the warning and asks to pay again, so the run waits for a person. In the very last one there isn't even an approval rule. (On 0.8.0 and earlier, that one paid twice.) One setting [turns this off](https://docs-omnicoreagent.omnirexfloralabs.com/docs/core-concepts/durable-runs#if-the-model-asks-for-a-lost-call-again) or skips the repeat for agents that nobody watches.

A person can still say yes to a second payment, so put an [idempotency key](https://docs-omnicoreagent.omnirexfloralabs.com/docs/core-concepts/durable-runs#idempotent-tools-and-idempotency-keys) on anything that moves money.

It also does three things you would otherwise build yourself:

- **Checks each tool call before it runs:** allow it, ask a person, or deny it.
- **Stops at a spending limit:** the estimated cost of a model call is held before the call is made.
- **Records every step**, and exports to OpenTelemetry and ATIF v2.0.

And when the work takes weeks instead of one answer, give the agent a [goal](https://docs-omnicoreagent.omnirexfloralabs.com/docs/core-concepts/goals): what has to be true at the end, and who or what decides that it is. It wakes, works on what is left, asks when it needs a person, and stops when the goal is met. One call stops it.

```bash
pip install omnicoreagent            # Python 3.12-3.14
export LLM_API_KEY=your_api_key      # OpenAI, Anthropic, Gemini, Groq, DeepSeek, Mistral, Azure, OpenRouter, Ollama
```

<p align="center">
  <img src="https://raw.githubusercontent.com/omnirexflora-labs/omnicoreagent/main/assets/how-a-run-works.svg" alt="How a run works: your app calls OmniCoreAgent, which checks every tool call against a policy, with budgets and sandboxes when you set them, talks to the model and to tools, and keeps the evidence of the run — the trajectory, outcomes and training records — exported to OTLP, LangSmith, Opik, JSONL and Harbor." width="900"/>
</p>

## Quickstart: governed agent with approval, budget, resume, and outcome

One agent with an `ask` policy gate before a mutating tool, a `$0.25` spending limit checked before each model call, human argument override on resume, and a trace-backed outcome:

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
    # Runs under the $0.25 limit and pauses before executing issue_refund.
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

Example output (your model's wording will differ):

```text
awaiting_approval issue_refund {'order_id': '1042', 'amount': 42}
success Refunded order 1042 for $30.
resolved 1.0
```

The default policy allows your own tools and refuses shell commands on the host, so add an `ask` or `deny` rule for each tool that needs one. Switch providers through one `model_config` ([models](https://docs-omnicoreagent.omnirexfloralabs.com/docs/how-to-guides/models)).

## Native ATIF v2.0 and Harbor

Write each finished run as ATIF v2.0 to disk and Redis Streams, then append delayed evaluation outcomes later without touching the original trajectory bytes:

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

Run the same runtime headless in CI, or on [Harbor](https://github.com/laude-institute/harbor) 0.31+ with native ATIF v2.0 output:

```bash
# Headless CI run with exit code, result.json, and ATIF v2.0 trajectory on disk
omnicoreagent run --agent agent.py --instruction "Fix tests/test_orders.py" --approval-mode deny --output-dir ./out

# Harbor 0.31+ / Terminal-Bench 2.0 trials with native ATIF v2.0 bundles
pip install "omnicoreagent[harbor]"
omnicoreagent harbor run -d terminal-bench@2.0 -m gpt-6.1-terra --atif-version 2 -n 4

# Check an exported file with the official validator
atif validate ./out/trajectory.atif.jsonl
```

([Headless runs](https://docs-omnicoreagent.omnirexfloralabs.com/docs/how-to-guides/headless-runs), [Harbor](https://docs-omnicoreagent.omnirexfloralabs.com/docs/how-to-guides/harbor), [Outcomes and training records](https://docs-omnicoreagent.omnirexfloralabs.com/docs/how-to-guides/outcomes-and-training))

## Benchmarks

- **Crash after an approved payment:** one payment in 30 of 30 crash runs, with and without an approval rule. [Rerun it](./benchmarks/crash_after_approval.py) without an API key.
- **[Terminal-Bench 2.0](./benchmarks/terminal-bench/), 10 of the official tasks:** 9 of 10 passed, the same as Harbor's `terminus-2` baseline on the same model (`gpt-6.1-terra`). It cost about 1.3 cents more per task ($0.031 against $0.019). This is one run of each task, after we fixed four problems found on the same tasks.

## See it in action

The **[Breach Containment Steward](https://github.com/omnirexflora-labs/omnicoreagent-steward-demo)** is a demo you can clone and run with a model API key. An agent finds a leaked signing key in a local test service, reads 10,000 log lines with `run_code`, patches the service, and asks a person before it rotates the key. An MCP server in the demo tries to make it read a secrets file, which the policy denies. The demo then kills the worker with `SIGKILL`, and a new process finishes the job from the checkpoint.

## Production capabilities

| Capability | What the runtime provides | Docs |
|---|---|---|
| **Tools & MCP** | Python functions and MCP servers (stdio, SSE, streamable HTTP, OAuth) in one catalog; parallel batches; loop detection by call signature; tool retrieval for large catalogs. | [Local tools](https://docs-omnicoreagent.omnirexfloralabs.com/docs/core-concepts/local-tools), [MCP](https://docs-omnicoreagent.omnirexfloralabs.com/docs/core-concepts/mcp) |
| **Monty Code Mode** | `run_code` executes model-written Python inside [Monty](https://github.com/pydantic/monty); every nested tool call is governed, traced, and pausable on approval. | [Code mode](https://docs-omnicoreagent.omnirexfloralabs.com/docs/core-concepts/code-mode) |
| **Governance & Policies** | `allow`, `ask`, and `deny` rules for tools, MCP servers, shell commands (parsed with tree-sitter), sandboxes and their network, and sub-agents; the policy's hash is recorded with each decision. | [Security model](https://docs-omnicoreagent.omnirexfloralabs.com/docs/core-concepts/security-model), [Policies](https://docs-omnicoreagent.omnirexfloralabs.com/docs/core-concepts/policies), [Approvals](https://docs-omnicoreagent.omnirexfloralabs.com/docs/core-concepts/approvals) |
| **Sandboxed Execution** | An `execute` tool that runs commands in Docker, E2B, Modal, Daytona or Vercel sandboxes, or your own HTTP service. The network is off by default, and only the environment you declare goes in. The `local` option runs on the host and is not isolated. | [Execution](https://docs-omnicoreagent.omnirexfloralabs.com/docs/core-concepts/execution), [Providers](https://docs-omnicoreagent.omnirexfloralabs.com/docs/how-to-guides/sandbox-providers) |
| **Durable runs** | Checkpoints per step and per tool call. With a SQL, Redis or MongoDB store, a run can resume after a `SIGKILL`; the runtime does not re-run an interrupted non-idempotent call by itself; OmniServe and background workers take over runs from dead processes. | [Durable runs](https://docs-omnicoreagent.omnirexfloralabs.com/docs/core-concepts/durable-runs) |
| **Budgets** | Limits in dollars, tokens, calls, and sandbox seconds per request, session, agent, or application (total, day, month). The estimated cost of a model call is held before the call, and concurrent runs share one counter. The estimate is a token count, so leave some headroom (up to 0.8.0 it also left out tool definitions). | [Budgets](https://docs-omnicoreagent.omnirexfloralabs.com/docs/core-concepts/budgets) |
| **Memory & Reflection** | Session memory in memory, Redis, Postgres/SQL, or MongoDB; opt-in workspace `MEMORY.md` that the agent's file tools cannot change by default; scheduled `ReflectionWorker` proposals that a developer approves; automatic offloading of large tool outputs. | [Memory](https://docs-omnicoreagent.omnirexfloralabs.com/docs/core-concepts/memory), [Workspace memory](https://docs-omnicoreagent.omnirexfloralabs.com/docs/core-concepts/workspace-memory), [Context](https://docs-omnicoreagent.omnirexfloralabs.com/docs/core-concepts/context-engineering) |
| **Sub-agents** | Parent-linked worker traces sharing one budget; worker profiles select per-task model, reasoning effort, tools, and narrower policy rules. | [Sub-agents](https://docs-omnicoreagent.omnirexfloralabs.com/docs/core-concepts/sub-agents) |
| **Background & Events** | Scheduled, manual, and event-driven (`RedisStreamTrigger` + `EventRunBridge` + DLQ) runs backed by SQL, Redis, or MongoDB with deduplication, leases, and restart recovery. | [Background agents](https://docs-omnicoreagent.omnirexfloralabs.com/docs/core-concepts/background-agents), [Events](https://docs-omnicoreagent.omnirexfloralabs.com/docs/core-concepts/events) |
| **Goals** | Work that lasts longer than one run, set by your code, a person or the agent, with an end date and a budget. Your function or the person who set it judges the results, never the agent. It chooses when it wakes next, remembers what was cut off by a crash, takes messages while it works, and one stop ends a goal with every goal under it. | [Goals](https://docs-omnicoreagent.omnirexfloralabs.com/docs/core-concepts/goals), [Tell your app](https://docs-omnicoreagent.omnirexfloralabs.com/docs/core-concepts/background-agents#tell-your-app-when-a-person-is-needed) |
| **Learning** | An agent writes a lesson from its own runs that went wrong. It is tested on finished runs, with every tool call answered from the saved ones, and used once it does clearly better and a person agrees. Off until you turn it on, with a budget and an undo. | [Learning](https://docs-omnicoreagent.omnirexfloralabs.com/docs/core-concepts/learning) |
| **Users & sessions** | A session belongs to a user, and a user has many. Tools read who is asking from the run, not from the model. Give OmniServe a function that says who sent a request (`identify=`), and a person reaches only their own sessions, runs and goals. | [Memory](https://docs-omnicoreagent.omnirexfloralabs.com/docs/core-concepts/memory#whose-conversation-it-is), [Who is asking](https://docs-omnicoreagent.omnirexfloralabs.com/docs/how-to-guides/omniserve#who-is-asking) |
| **ATIF v2.0 & Telemetry** | Run traces with recognised personal data redacted, and export to ATIF v2.0 (files or Redis Streams), OTLP, LangSmith, Opik, and JSONL. | [Read a run](https://docs-omnicoreagent.omnirexfloralabs.com/docs/how-to-guides/read-a-run), [Telemetry](https://docs-omnicoreagent.omnirexfloralabs.com/docs/how-to-guides/observability), [Privacy](https://docs-omnicoreagent.omnirexfloralabs.com/docs/core-concepts/privacy) |
| **OmniServe** | `omniserve run --agent agent.py` exposes REST and SSE endpoints for runs, approvals, budgets, background tasks, and traces with auth, rate limits, Prometheus metrics, and multi-replica recovery. One `docker compose up` hosts it with PostgreSQL, saved files and a login token. | [OmniServe](https://docs-omnicoreagent.omnirexfloralabs.com/docs/how-to-guides/omniserve), [Host your own agent](https://docs-omnicoreagent.omnirexfloralabs.com/docs/how-to-guides/self-hosting), [Stores and scale](https://docs-omnicoreagent.omnirexfloralabs.com/docs/how-to-guides/stores-and-scale) |

## Tested under failure

We run OmniCoreAgent in two reference apps and break it on purpose:

- **Repository Steward ([`apps/steward/`](./apps/steward)):** a background agent we ran on a server in September 2026. It reproduced a failing test of this repository in a sandbox, wrote the fix, and opened pull requests, with a person approving each GitHub write ([#251](https://github.com/omnirexflora-labs/omnicoreagent/pull/251) and [#252](https://github.com/omnirexflora-labs/omnicoreagent/pull/252) were merged). It also turned one of its own failed runs into a work item.
- **Support Desk ([`apps/support_desk/`](./apps/support_desk)):** run with a scripted fake model on a 2-core container, with up to 100 users at once, a separate 30-minute run with 20 users, and 11 kinds of failure, including killing the server in the middle of a refund and killing Postgres during runs. Refunds needed a person's approval. [No refund was issued twice](./engineering/architecture/production-readiness-plan.md#p7-the-final-measurement-2026-10-08).
- **What broke:** the [proving log](./engineering/validation/production-proving.md) lists 69 numbered findings from these apps and from Harbor trials: mostly runtime defects, plus some missing features, wrong defaults and slow paths. Most entries say what broke, why, and what changed.

See the [capability-by-capability comparison](https://docs-omnicoreagent.omnirexfloralabs.com/docs/comparison) against OpenAI Agents SDK, LangGraph, Pydantic AI, Claude Agent SDK, CrewAI, and Agno, including where each alternative is stronger.

## Install only what you use

```bash
pip install "omnicoreagent[serve]"        # OmniServe REST/SSE server
pip install "omnicoreagent[docker]"       # Docker sandboxes (e2b, modal, daytona, vercel also available)
pip install "omnicoreagent[redis]"        # Redis memory and task store (postgres, mongodb also available)
pip install "omnicoreagent[events]"       # Redis Streams event triggers, consumer groups, and DLQ
pip install "omnicoreagent[s3]"           # S3 / R2 workspace storage
pip install "omnicoreagent[tokenizer]"    # Token counts from tiktoken for context and budget estimates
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
