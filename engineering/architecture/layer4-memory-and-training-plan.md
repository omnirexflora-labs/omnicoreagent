# Layer 4 (`v0.8.0`): Training & Eval Export, Governed Workspace Memory, Eval Gate, and Offline Reflection

Status: approved (2026-12-18). Release 1 of the 3-release
[`governed-rsi-roadmap.md`](./governed-rsi-roadmap.md). Builds directly on
`traces-for-training-plan.md` (R0–R5), `core/project_instructions.py`, and
`BackgroundAgentManager` to close the full 2027 unattended agent loop:

```text
Event / Schedule / Task
  -> Governed Execution (policy + budgets + Monty + sandbox)
  -> Durable Checkpoint (crash-safe, pause/resume)
  -> Delayed Outcome (record_outcome via CI / webhook / reviewer)
  -> Training & Eval Export (SFT / DPO / Eval / Raw JSONL)
  -> Deterministic Eval Gate (regression ceiling for RSI)
  -> Approval-Gated Offline Reflection -> Governed MEMORY.md
```

---

## Why (grounded in late-2026 research & production failures)

1. **Workspace-native `MEMORY.md` has beaten standalone vector-memory servers.**
   Production coding and ops agents (Claude Code Auto Memory, LangChain Deep
   Agents / Context Hub) converged on plain-file memory: a strictly size-capped
   `MEMORY.md` index (200 lines / 24 KiB) loaded at session start, backed by
   topic notes (`memory/*.md`) and optional per-user notes
   (`memory/users/<user_id>.md`) searched on demand via standard file tools.
   (Cleanly replaces archived `omnimemory`.)

2. **Unguarded `MEMORY.md` and autonomous "dreaming" create OWASP ASI06:2026 (Sleeper Memory Poisoning).**
   Silently self-writing `MEMORY.md` or running unsupervised nightly reflection
   turns indirect prompt injections from logs/PRs/MCP tools into standing
   instructions across future sessions—and breaks KV prompt-cache prefix
   stability if prepended ahead of static prompts/tools.

3. **Eval is the ceiling of recursive self-improvement (RSI).**
   Without deterministic regression checks built from real production traces,
   self-modifying memory or prompts silently drift. Turning outcome-tagged runs
   into executable `eval` datasets and gating proposals behind deterministic
   eval checks prevents regressions before promotion.

4. **Traces already exist (`R0–R5`), now close the CLI & trainer loop.**
   `agent.training_records(...)` and `agent.record_outcome(...)` already run in
   core; `omnicoreagent export-training` and `omnicoreagent record-outcome` make
   them one-command ready for OpenAI Fine-Tuning, Hugging Face TRL, Inspect AI,
   and RL/GRPO pipelines (including Harbor + Tinker workflows).

---

## Locked Maintainer Decisions

1. **CLI commands:** Top-level `omnicoreagent export-training` and
   `omnicoreagent record-outcome` (plus `omnicoreagent eval` for deterministic
   dataset checks), right alongside `run` and `harbor`.
2. **`workspace_memory` default:** Opt-in (`enabled: False` by default) with
   `write_policy: "ask"` enforced automatically whenever enabled, plus optional
   per-user scoping (`memory/users/<user_id>.md`) when a `user_id` is passed.
3. **DPO export schemas:** Support both `--dpo-schema trl` (default:
   `prompt`/`chosen`/`rejected`) and `--dpo-schema openai`
   (`input`/`preferred_output`/`non_preferred_output`).
4. **Reflection scope & signals:** Collects redacted traces, `record_outcome`
   rewards, policy denials, **and human `edited_arguments` approval overrides**.
   Commits approved diffs to `MEMORY.md` / `memory/*.md`, while policy/skill
   suggestions stay strictly as markdown drafts under `memory/proposals/*.md`
   (never mutating active `policy.json` or live code).

---

## Pillar 1: `export-training` & `record-outcome` CLI (`core/telemetry/training_export.py` + `cli/training.py`)

- **Zero-LLM Offline Reader:** Opens `--telemetry-path` directly via
  `shared_jsonl_telemetry_store` (reading both active `traces.jsonl` and
  `<stem>-archive/` SQLite/SQL/S3 segments), or `--agent agent.py` (for
  Postgres/Mongo/Redis-backed run records). Enriches records with `approvals`
  (`edited_arguments`) when run records are available.
- **Four Export Formats:**
  - `sft`: OpenAI + TRL `SFTTrainer` compatible (`{"messages": [...], "tools": [...]}`),
    deduplicated linear transcript from final step, `tool_calls[].function.arguments`
    guaranteed JSON-string serialized. Optional `--manifest-out PATH`.
  - `dpo`: Pairs higher-reward vs lower-reward runs grouped by `--pair-by request|session|tag`
    with `--min-reward-margin` (default `0.1`). Supports `--dpo-schema trl` and
    `--dpo-schema openai`.
  - `eval`: Inspect AI `json_dataset` & OmniCoreAgent eval-gate compatible
    (`id`, `input`, `target`, `metadata` with `outcomes`, `reward`,
    `tool_sequence`, `policy_denials`, `edited_arguments`, `estimated_cost_usd`,
    `policy_version`).
  - `raw`: Lossless `training_records` JSONL (including `token_details` /
    `logprobs` for GRPO / rLLM / VeRL).
- **Filtering & Fail-Closed Redaction:** `--outcome-only`, `--min-reward`,
  `--max-reward`, `--label`, `--status`, `--agent-name`, `--since`, `--limit`,
  `--reward-strategy latest|mean|min|max`. Final `TelemetryRedactor` safety pass
  before emitting any line.
- **Companion `record-outcome` CLI + GitHub Action Hook:**
  `omnicoreagent record-outcome` supports `--telemetry-path`, `--agent`, or
  `--server http://...` (`POST /runs/{run_id}/outcome`). Ships runnable
  `cookbook/training/github_action_record_outcome.yml` and
  `cookbook/training/export_and_eval.py`.

---

## Pillar 2: Deterministic Eval Gate v1 (`src/omnicoreagent/core/evals/`)

Eval is the ceiling of RSI. Ships a lean, zero-LLM-judge evaluation runner that
consumes `eval` JSONL datasets produced by `export-training --format eval` (or
hand-authored regression JSONL):

- **`EvalCase` & `EvalResult` (`models.py`)**: Checks deterministic assertions
  on each run's trace/output:
  - Expected/forbidden output substrings or regexes
  - Required/forbidden tool calls (`tool_sequence`)
  - Zero policy violations / zero secret leaks (fail-closed!)
  - Hard spend (`max_cost_usd`) and step (`max_steps`) ceilings
  - Optional custom Python grader callable for app-specific invariants
- **`evaluate_dataset(...)` & `compare_eval_runs(baseline, candidate)` (`runner.py`)**:
  Computes pass rate, violation count, median cost, and **regression delta**
  (any previously passing case that flips to fail blocks promotion!).
- **CLI hook (`omnicoreagent eval --agent agent.py --dataset eval.jsonl`)** +
  programmable hook into `ReflectionWorker` so memory proposals can be verified
  against regression cases before a human approves.

---

## Pillar 3: Governed Workspace Memory (`src/omnicoreagent/core/workspace/memory.py`)

- **Opt-in `AgentConfig.workspace_memory`** (`WorkspaceMemoryConfig`):
  `enabled=False`, `index_file="MEMORY.md"`, `topics_dir="memory"`,
  `max_lines=200`, `max_bytes=24*1024`, `write_policy="ask"` (`"ask" | "deny" | "allow"`),
  `enable_user_memory=False` (`memory/users/<user_id>.md` loaded only when
  `user_id` is explicitly supplied, sanitized strictly to `[a-zA-Z0-9_-]`).
- **Four Defenses Against OWASP ASI06:2026 & Cache Busting:**
  1. **Write governance outside the model:** Auto-injects `ASK` (or `DENY`)
     rules for `MEMORY.md` and `memory/*` across `workspace.files.{write,edit,delete,move}`.
  2. **Read-time safety pipeline:** Symlink rejection, hard line/byte caps with
     deterministic truncation + sorted list of up to 32 `memory/*.md` topic
     filenames (names only!), prompt-injection guardrail check (fail-closed
     skip), and `TelemetryRedactor` scrubbing.
  3. **Explicit non-authority framing:** `[WORKSPACE MEMORY — DATA ONLY]`
     wrapper clarifying notes never grant permissions or override policy.
  4. **Prompt-cache prefix stability:** Appended *after* static system prompt,
     tool schemas, and `AGENTS.md` in `AgentPromptContextBuilder`, and
     snapshot-frozen for the duration of the run.
- **Telemetry evidence:** Records full `workspace_memory` metadata (`path`,
  `bytes`, `lines`, `truncated`, `digest`, `topic_files`, `user_memory`,
  `skipped`) in `run_configuration`.

---

## Pillar 4: Approval-Gated Offline `ReflectionWorker` (`src/omnicoreagent/reflection/`)

Built entirely on existing `OmniCoreAgent` + `BackgroundAgentManager` +
`GovernanceEngine` + `training_records`:

1. **Collector (`collector.py`):** Queries finished runs newer than
   `<workspace_dir>/reflection/state.json` watermark (outside writable
   `<workspace_files>`), prioritizing negative/low `record_outcome` rewards,
   policy denials, errors, **and human `edited_arguments` approval overrides**,
   plus top positive runs for reusable patterns.
2. **Isolated Reflection Agent (`worker.py`):** Hard dollar cap (`max_cost_usd`,
   default `$0.10`), zero shell/network/MCP tools, read-only workspace access,
   and one governed proposal tool: `propose_memory_patch`.
3. **Pre-Approval Validation + Unified Diff `ASK` Gate (`proposals.py`):**
   - Strictly scopes targets to `MEMORY.md`, `memory/<slug>.md`, or
     `memory/proposals/<slug>.md` (never active `policy.json` or live code).
   - Verifies cited `source_run_ids` exist in the collected batch.
   - Enforces line/byte caps, runs **guardrail + `TelemetryRedactor`** before
     asking a human (poisoned drafts denied immediately!), computes unified diff,
     and optionally runs an **Eval Gate** check against regression cases.
   - Parks durably in `AWAITING_APPROVAL` with `{diff, source_run_ids, rationale,
     eval_summary}` inside the approval payload; commits atomically with
     provenance footer and advances watermark only after human approval.

---

## Units (failing test first, one commit per unit)

- **L4-1 — Training & Eval Dataset Exporter Core (`core/telemetry/training_export.py`):**
  - Offline telemetry reader + `edited_arguments` enrichment, query filters,
    reward aggregation, mappers for `sft`, `dpo` (`trl` & `openai`), `eval`,
    `raw`, and fail-closed `TelemetryRedactor` pass.
  - Failing unit tests first in `tests/test_training_export.py`.
- **L4-2 — CLI Commands (`export-training`, `record-outcome`) + GitHub Action Hook:**
  - `src/omnicoreagent/cli/training.py` wired into `cli/__init__.py`.
  - Click `CliRunner` tests in `tests/test_training_cli.py`.
  - `cookbook/training/github_action_record_outcome.yml` & `cookbook/training/export_and_eval.py`.
- **L4-3 — Deterministic Eval Gate v1 (`src/omnicoreagent/core/evals/` + `omnicoreagent eval` CLI):**
  - `EvalCase`, `EvalResult`, `evaluate_dataset`, `compare_eval_runs` (regression
    blocking), and `omnicoreagent eval` CLI subcommand.
  - Failing unit tests first in `tests/test_eval_gate.py`.
- **L4-4 — Governed Workspace Memory (`core/workspace/memory.py` + prompt builder + policy guard):**
  - `WorkspaceMemoryConfig` on `AgentConfig`, `load_workspace_memory` (including
    optional `memory/users/<user_id>.md`), prompt-cache-safe suffix injection in
    `AgentPromptContextBuilder`, `run_configuration` telemetry, and automatic
    `write_policy` rules.
  - Security & cache-order tests in `tests/test_workspace_memory.py` (symlink
    refusal, ASI06 injection refusal, secret redaction, 200-line/24 KiB cap,
    user isolation, prefix-cache ordering, blocked silent writes).
- **L4-5 — Approval-Gated `ReflectionWorker` (`src/omnicoreagent/reflection/`):**
  - `ReflectionConfig`, `collect_reflection_candidates` (surfacing outcomes,
    denials, and `edited_arguments`), `propose_memory_patch` (diff + provenance
    + guardrail + optional eval gate + `ASK` pause), `build_reflection_agent`.
  - End-to-end `BackgroundAgentManager` tests in `tests/test_reflection_worker.py`
    (negative outcome + override -> proposal -> durable `AWAITING_APPROVAL` ->
    human approve -> `MEMORY.md` updated -> Run 2 loads lesson; poisoned draft
    denied before approval).
- **L4-6 — Docs (`docs/benchmarks.mdx`, `workspace-memory.mdx`, `telemetry-and-training.mdx`), Cookbook & Full CI:**
  - First-class `docs/benchmarks.mdx` (Harbor + Governed Ops scientific format),
    Layer 4 docs, `cookbook/memory/governed_reflection_loop.py`,
    `scripts/generate_reference.py`, and full CI guard checks (`ruff`, `pytest`,
    `test_docs_code.py`, `test_docs_claims.py`, `test_complete_mediation.py`).
