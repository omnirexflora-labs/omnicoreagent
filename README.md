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

A model is not an agent. The runtime around it is what makes it usable in an
application: the loop, the tools, memory, the files it works on, and — once
the agent can do real things — the policy that says what it may do, the
sandbox its code runs in, the record that survives a crash, the budget that
stops it spending, and the evidence a person can read afterwards.

OmniCoreAgent is an **agent runtime** for Python. It includes the **harness**,
the loop, tools, context, workspace and sub-agents around the model, and adds
what running an agent for real needs: a policy on every action, a sandbox as
the boundary for its commands, runs that survive a crash, budgets, and a record
of every step. You use it from Python, from the command line, or as an HTTP
server: one agent object, from a first script to a governed background worker,
and onto a benchmark.

| Layer | What it is | What it gives you |
|---|---|---|
| **The harness** | the loop around the model | tools (yours and MCP), context and memory, a workspace, code mode, skills, sub-agents and worker profiles |
| **Control** | decided before every action | a policy (allow, ask a person, or refuse), approvals, budgets, a sandbox that is the boundary for commands |
| **Durability** | a record every run keeps | pause and resume, survive a crash without redoing work, take over from a dead process |
| **The record** | the evidence of every run | one trace per run, readable start to finish, private by default, exported where you want it |

[How it fits together](https://docs-omnicoreagent.omnirexfloralabs.com/docs/core-concepts/how-it-fits-together)
walks one run through all four.

<p align="center">
  <img src="https://raw.githubusercontent.com/omnirexflora-labs/omnicoreagent/main/assets/how-a-run-works.svg" alt="How a run works: your app calls OmniCoreAgent, which governs every action with a policy, a budget and a sandbox, talks to the model and to tools, and keeps the evidence of the run — the trajectory, outcomes and training records — exported to OTLP, LangSmith, Opik, JSONL and Harbor." width="900"/>
</p>

## See It in Action

Watch the **[Autonomous Breach Containment Steward](https://github.com/omnirexflora-labs/omnicoreagent-steward-demo)** handle a live local exploit end to end — Redis Streams DLQ + dedupe, Monty `run_code` over 10,000 log lines, a compromised MCP server blocked by `PolicyDeniedError`, a pre-action `ASK` gate with live SecOps override, real OS `SIGKILL (-9)` recovery with zero duplicate key rotations, and an independent exploit re-probe turning `200 OK` into `403 / 401 BLOCKED`:

<p align="center">
  <a href="https://github.com/omnirexflora-labs/omnicoreagent-steward-demo">
    <img src="./assets/steward-demo.gif" alt="OmniCoreAgent v0.7.0 Live Demo: Autonomous Breach Containment Steward showing Redis Streams DLQ, Monty Code Mode, poisoned MCP PolicyDeniedError, pre-action ASK override, real OS SIGKILL (-9) recovery, live 403/401 re-probe, and benchmarks." width="900"/>
  </a>
</p>

<p align="center">
  <strong>Clone &amp; run the full demo in under 2 minutes:</strong>
  <a href="https://github.com/omnirexflora-labs/omnicoreagent-steward-demo"><code>omnirexflora-labs/omnicoreagent-steward-demo</code></a>
</p>

## Benchmarks

Reproducible, zero-LLM-judge benchmarks on the same model (`gpt-6.1-terra`): **zero accuracy tax (90% vs. 90%)** on official [Terminal-Bench 2.0](./benchmarks/terminal-bench/) tasks, and **10/10 vs. 2/10** with **0 policy violations**, **0 duplicate `SIGKILL` writes**, and **2.9× lower spend** on the [Governed Ops Suite](./benchmarks/governed_ops/).

<p align="center">
  <a href="./benchmarks/README.md">
    <img src="./benchmarks/results_chart.svg" alt="OmniCoreAgent Benchmarks: 90% vs 90% parity on Terminal-Bench 2.0 (+1.2 cents/task) and 100% vs 20% pass rate with 0 violations, 0 duplicate SIGKILL writes, and 2.9x lower spend on the Governed Ops Suite." width="900"/>
  </a>
</p>

## Install

```bash
pip install omnicoreagent            # Python 3.12–3.14; check with python --version
export LLM_API_KEY=your_api_key      # the key for the provider in model_config
```

On Python 3.10 or 3.11, the install stops and says so.

## Quick start

One agent with a policy gate (`ask` before a mutating tool), a hard dollar
budget, checkpointed pause-and-resume, and a trace-backed outcome:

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
    model_config={"provider": "openai", "model": "gpt-5.6-terra"},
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
    # Runs under the $0.25 cap and pauses before executing issue_refund.
    result = await agent.run("Refund order 1042 for $42.", session_id="customer-7")
    approval = result["approvals"][0]
    print(result["status"], approval["tool_name"], approval["arguments"])

    # A person approves (even overriding the amount), and the run resumes from checkpoint.
    await agent.resolve_approval(
        result["run_id"], approval["approval_id"],
        decision="approve", approver="alice", arguments={"order_id": "1042", "amount": 30.0},
    )
    resumed = await agent.resume(result["run_id"])
    print(resumed["status"], resumed["response"])

    # Every step is recorded; attach delayed outcomes and export training records.
    await agent.record_outcome(resumed["run_id"], source="support-lead", reward=1.0, label="resolved")
    [record] = await agent.training_records(run_id=resumed["run_id"])
    print(record["outcomes"][0]["label"], record["outcomes"][0]["reward"])

    await agent.cleanup()

asyncio.run(main())
```

What it prints:

```text
awaiting_approval issue_refund {'order_id': '1042', 'amount': 42}
success Refunded order 1042 for $30.
resolved 1.0
```

Nothing unapproved ran: the call paused at `awaiting_approval` under a pre-held
`$0.25` budget, resumed cleanly from its checkpoint with Alice's overridden
amount (`$30`), and wrote every step, decision, and outcome into the run's
trace. The default policy also refuses raw secrets, host shell commands, and
unrestricted network. Everything below you add when you need it.

Works with OpenAI, Anthropic, Gemini, Groq, DeepSeek, Mistral, Azure,
OpenRouter and Ollama through one `model_config`
([models](https://docs-omnicoreagent.omnirexfloralabs.com/docs/how-to-guides/models)).

## Every run is evidence

An agent's final answer leaves most of the story out. The runtime keeps the
rest, readable end to end, for every run:

- **What the model saw at each step** — the messages and the tools it was
  offered — **and what it received back**, which is not always what the tool
  returned: a large result is saved to a file and the model is given a
  preview, and the trajectory shows both.
- **Outcomes that arrive later.** A merged pull request, a review, a passing
  CI run: `record_outcome` attaches it to the run that did the work.
- **Training records.** `training_records` returns each finished run as one
  record — what the model was sent, what it produced, what the tools answered,
  the policy that served it, the totals and its outcomes — for an evaluator
  or a trainer.
- **Training export & eval gates.** `omnicoreagent export-training` turns
  finished runs into redacted SFT, DPO, or eval JSONL datasets, and
  `omnicoreagent eval` gates prompt, memory, or policy updates against
  deterministic regression checks.
- **Its own store, and yours.** The runtime keeps the evidence itself and
  exports it to OTLP, LangSmith, Opik or JSONL. The credentials it holds are
  never handed to the model or written into a record.

([Read a run](https://docs-omnicoreagent.omnirexfloralabs.com/docs/how-to-guides/read-a-run), [Outcomes and training records](https://docs-omnicoreagent.omnirexfloralabs.com/docs/how-to-guides/outcomes-and-training), [Workspace memory and reflection](https://docs-omnicoreagent.omnirexfloralabs.com/docs/core-concepts/workspace-memory))

## From a script to CI to a benchmark

The same agent file runs headless — one instruction, a terminal state, an exit
code, and the result and trajectory on disk — for CI and scripts:

```bash
omnicoreagent run --agent agent.py \
  --instruction "Fix the failing test in tests/test_orders.py" \
  --approval-mode deny --timeout 900 --output-dir ./out
```

And on [Harbor](https://github.com/laude-institute/harbor), the framework
Terminal-Bench runs on: the agent is installed into each task's container, and
every trial reports its reward, cost, tokens and a trajectory in Harbor's own
format, beside any other agent's.

```bash
pip install "omnicoreagent[harbor]"
omnicoreagent harbor doctor -m gpt-5.6-terra
omnicoreagent harbor run -d terminal-bench@2.0 -m gpt-5.6-terra -n 4
omnicoreagent harbor results jobs
```

([Headless runs](https://docs-omnicoreagent.omnirexfloralabs.com/docs/how-to-guides/headless-runs),
[Harbor](https://docs-omnicoreagent.omnirexfloralabs.com/docs/how-to-guides/harbor))

## What production needs, and where it is

| Need | What the runtime does | Read |
|---|---|---|
| **Tools** | Your Python functions, and MCP servers (stdio, SSE, streamable HTTP, OAuth) through one catalog; parallel batches; loop detection by call signature; tool retrieval for large tool sets. | [Local tools](https://docs-omnicoreagent.omnirexfloralabs.com/docs/core-concepts/local-tools), [MCP](https://docs-omnicoreagent.omnirexfloralabs.com/docs/core-concepts/mcp) |
| **Code mode** | A `run_code` tool: the model writes a short Python program that calls your tools, loops and computes, run in [Monty](https://github.com/pydantic/monty) — every call inside it governed and traced, and a call that needs approval pauses the program itself. | [Code mode](https://docs-omnicoreagent.omnirexfloralabs.com/docs/core-concepts/code-mode) |
| **Governance** | A policy — allow, ask, deny — over every capability the agent has: each tool, each MCP server, the sandbox, the network, delegation, background runs. `ask` pauses the run for a person. Shell commands can be matched by prefix rules you write (ask before `git push`, refuse `rm`); with such rules, a command they cannot read in full is never allowed by a rule: it is asked about (refused in `strict`). Hashed, so it cannot widen at runtime. | [Security model](https://docs-omnicoreagent.omnirexfloralabs.com/docs/core-concepts/security-model), [Policies](https://docs-omnicoreagent.omnirexfloralabs.com/docs/core-concepts/policies), [Approvals](https://docs-omnicoreagent.omnirexfloralabs.com/docs/core-concepts/approvals) |
| **Execution** | An `execute` tool whose commands run in a sandbox — Docker, E2B, Modal, Daytona, Vercel, your own, or `local` where a container is already the boundary — with no network unless the policy allows it, none of your process's keys and tokens, and the workspace bridged in and out. The sandbox is the boundary: a manifest setting the chosen provider does not enforce is refused (when the agent is built, for a built-in provider), never approved and then ignored; `local` is not a sandbox. A sandbox that dies is reported and replaced. | [Execution](https://docs-omnicoreagent.omnirexfloralabs.com/docs/core-concepts/execution), [Providers](https://docs-omnicoreagent.omnirexfloralabs.com/docs/how-to-guides/sandbox-providers) |
| **Durable runs** | Every run has a record: its step, its tool calls, its approvals. A run pauses for an approval or a top-up and resumes where it stopped; with a durable memory store, a run whose process died continues from its checkpoint; a call that was interrupted is never silently repeated unless its tool was idempotent when it was made and still is. | [Durable runs](https://docs-omnicoreagent.omnirexfloralabs.com/docs/core-concepts/durable-runs) |
| **Budgets** | Limits in dollars, tokens, calls, sandbox seconds, per request, session, agent, or application, per day or month; each model call is priced and held before it is made; a run that runs out waits for a person. | [Budgets](https://docs-omnicoreagent.omnirexfloralabs.com/docs/core-concepts/budgets) |
| **Memory and reflection** | Session memory in memory, Redis, Postgres/SQL, or MongoDB; governed operational workspace memory (`MEMORY.md`, `memory/*.md`) with OWASP ASI06 write & injection protection; automatic midnight `ReflectionWorker` consolidation behind developer approval; large tool outputs offloaded to workspace files. | [Memory](https://docs-omnicoreagent.omnirexfloralabs.com/docs/core-concepts/memory), [Workspace memory](https://docs-omnicoreagent.omnirexfloralabs.com/docs/core-concepts/workspace-memory), [Context](https://docs-omnicoreagent.omnirexfloralabs.com/docs/core-concepts/context-engineering), [Stores and scale](https://docs-omnicoreagent.omnirexfloralabs.com/docs/how-to-guides/stores-and-scale) |
| **Sub-agents** | Workers spawned by the lead, each with its own trace linked to the parent's, spending the lead's one budget. With worker profiles the lead picks the kind of worker for each task: its model, reasoning effort, tools and narrower rules. A worker's approval or budget request pauses the lead. | [Sub-agents](https://docs-omnicoreagent.omnirexfloralabs.com/docs/core-concepts/sub-agents) |
| **Background work** | Scheduled, manual, and event-driven (`RedisStreamTrigger` + DLQ) tasks with a durable task store (Redis, MongoDB, SQL), idempotent event deduplication, leases, retries, and recovery after a restart. | [Background agents](https://docs-omnicoreagent.omnirexfloralabs.com/docs/core-concepts/background-agents) |
| **Telemetry** | One trace per run, readable end to end — every model call, tool call, sandbox command, approval and budget decision — complete by default (`capture: "default"` leaves model prompts out), personal data redacted from the record (never from the run); exported to OTLP, LangSmith, Opik or JSONL. | [Read a run](https://docs-omnicoreagent.omnirexfloralabs.com/docs/how-to-guides/read-a-run), [Telemetry](https://docs-omnicoreagent.omnirexfloralabs.com/docs/how-to-guides/observability), [Privacy](https://docs-omnicoreagent.omnirexfloralabs.com/docs/core-concepts/privacy) |
| **Serving** | `omniserve run --agent agent.py`: REST and SSE for runs, approvals, budgets, background tasks, traces; auth, rate limits, Prometheus metrics; an admission limit per process, replicas behind a load balancer on one shared store, and runs a dead process left behind resumed by the server; your own pages beside the API. | [OmniServe](https://docs-omnicoreagent.omnirexfloralabs.com/docs/how-to-guides/omniserve) |

A governed agent, in one config:

```python
agent = OmniCoreAgent(
    name="steward",
    system_instruction="...",
    model_config={"provider": "openai", "model": "gpt-5.6-terra"},
    mcp_tools=[{"name": "github", "transport_type": "streamable_http", "url": "https://api.githubcopilot.com/mcp/",
                "headers": {"Authorization": "Bearer ..."}}],
    agent_config={
        "governance_config": {
            "enabled": True,
            "policy": {"name": "steward", "mode": "strict", "rules": {
                "allow": [{"rule_id": "read", "capability": "tool.mcp.call",
                           "target": {"mcp_server": "github", "tool_name": "get_file_contents"}},
                          {"rule_id": "sandbox", "capability": "sandbox.execute"},
                          {"rule_id": "commands", "capability": "process.exec",
                           "constraints": {"sandbox_required": True}},
                          # The manifest asks for the network; a strict policy must allow it.
                          {"rule_id": "network", "capability": "sandbox.network.configure"}],
                "ask":   [{"rule_id": "pr", "capability": "tool.mcp.call",
                           "target": {"mcp_server": "github", "tool_name": "create_pull_request"}}],
                "deny":  [{"rule_id": "merge", "capability": "tool.mcp.call",
                           "target": {"mcp_server": "github", "tool_name": "merge_pull_request"}}],
            }},
            "budgets": {"application_id": "steward",
                        "application": [{"meter": "model_cost_usd", "limit": 5.0, "window": "day"}],
                        "request": [{"meter": "model_cost_usd", "limit": 1.0}]},
            "sandbox_config": {"provider": "e2b"},
            "sandbox_manifest": {"network_policy": {"default": "allow"}},
        },
    },
    telemetry_config={"capture": "full"},
)
```

## Proof, not a feature list

The runtime is proved by running real, difficult work on it and hurting it from
the outside. A **repository steward** for this repository — a background agent
on a server that reproduces failing tests in a sandbox, fixes them behind a
person's approval, opens pull requests that link their own trace, triages its
own failures into work, and runs on a schedule — is its first application
([`apps/steward/`](./apps/steward)). Trials on Harbor are the second: tasks
built so they can only be passed through the thing they prove, and tasks built
to go wrong, each checked by reading how the trial ended, not only its reward.
A **support desk** ([`apps/support_desk/`](./apps/support_desk)) is the third: a
crowd of customers asking for refunds a person approves, ramped to 100
concurrent users, soaked for 30 minutes, and hurt in 11 ways (the server and its
database killed mid-refund, the model provider failing), with every refund
counted once. What broke along the way — **69 findings**, each with what
happened, why, and what fixed it — is the
[production proving write-up](./engineering/validation/production-proving.md).

How this compares with the OpenAI Agents SDK, LangGraph, Pydantic AI, the
Claude Agent SDK and CrewAI — including where they are stronger — is
[capability by capability, each cell sourced](https://docs-omnicoreagent.omnirexfloralabs.com/docs/comparison).

## Install only what you use

```bash
pip install "omnicoreagent[serve]"        # OmniServe REST/SSE
pip install "omnicoreagent[docker]"       # Docker sandboxes; e2b, modal, daytona, vercel likewise
pip install "omnicoreagent[redis]"        # Redis memory and task store; postgres, mongodb likewise
pip install "omnicoreagent[events]"       # Redis Streams event triggers, consumer groups, and DLQ
pip install "omnicoreagent[s3]"           # S3 / R2 workspace storage
pip install "omnicoreagent[tokenizer]"    # token-exact context and budget estimates
pip install "omnicoreagent[otel]"         # OTLP export; langsmith, opik likewise
pip install "omnicoreagent[codemode]"     # code mode, in Monty
pip install "omnicoreagent[harbor]"       # Harbor and Terminal-Bench trials
pip install "omnicoreagent[all]"          # every extra above except harbor
```

## Using an AI coding agent?

Point it at [`AGENTS.md`](./AGENTS.md) — a map of this repository for agents:
what lives where, how to run the tests, and which page explains which part.
The docs serve `llms.txt`, copy-as-markdown and an MCP server for the same
reason ([use the docs with AI tools](https://docs-omnicoreagent.omnirexfloralabs.com/docs/getting-started/use-docs-with-ai-tools)).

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

See [CONTRIBUTING.md](CONTRIBUTING.md). Design notes and plans live in
[`engineering/`](./engineering).

## License and author

MIT — see [LICENSE](LICENSE). Built by [Abiola Adeshina](https://github.com/Abiorh001)
([@abiorhmangana](https://x.com/abiorhmangana)).
Built on [LiteLLM](https://github.com/BerriAI/litellm), [FastAPI](https://fastapi.tiangolo.com/) and [Pydantic](https://docs.pydantic.dev/).
