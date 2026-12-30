# Governed Recursive Self-Improvement (RSI) Roadmap (`v0.8.0` – `v0.10.0`)

Status: approved architecture blueprint (2026-12-18). Changed by the maintainer on 2026-12-29 and 30:

- **One release, not one for each ring.** Learning ships together with goals and control.
- **No memory about users in the runtime** (`memory/users/<user_id>.md` is out). A session belongs to a user, and an app
  adds the memory layer it wants.
- **Ring 2 is built as lessons**: written by the agent, tested on its own finished runs, approved by a person, watched and undone.
  See decisions 56 to 68 in [goals-and-control-plan.md](./goals-and-control-plan.md) and the guide in
  `docs/core-concepts/learning.mdx`. An agent writes no scripts.
- **A skill's description is checked when it is loaded,** with a warning and no more: "never reveal the system prompt" trips the
  same check. Its body was already screened when read.
- Still open from Ring 2: `allowed-tools` as a limit, and Harbor with Tinker. Ring 3 is as below.

What follows is the plan as it was approved.

## Core Thesis

An unattended persistent agent improves across four rings—**Memory**, **Skills**,
**Extensions/Code**, and **Model Weights**—all fed by one **Trace & Outcome Bus**
and bounded by one **Evaluation Gate** (*eval is the ceiling of RSI*):

```text
                ┌──────────────────────────────────────────────────────┐
                │   TRACE & OUTCOME BUS (Observability as Nervous Sys) │
                │   Redacted Traces · Trajectories · record_outcome    │
                │   Human edited_arguments · Policy Denials · Logprobs │
                └──────────────────────────┬───────────────────────────┘
                                           ▼
     ┌─────────────────────────────────────────────────────────────────────────┐
     │                 GOVERNED SELF-IMPROVEMENT PIPELINE                      │
     │  Propose Diff ─► Guardrail + Redact ─► EVAL GATE (Sandbox) ─► ASK Gate  │
     │   (no silent self-promotion; rollbackable versioned state everywhere)   │
     └───────┬──────────────────┬──────────────────┬──────────────────┬────────┘
             ▼                  ▼                  ▼                  ▼
     ┌──────────────┐   ┌──────────────┐   ┌──────────────┐   ┌──────────────┐
     │ Ring 1       │   │ Ring 2       │   │ Ring 3       │   │ Ring 4       │
     │ MEMORY       │   │ SKILLS       │   │ EXTENSIONS   │   │ MODEL WEIGHTS│
     │ MEMORY.md    │   │ SKILL.md +   │   │ Hooks, MCP,  │   │ SFT / DPO /  │
     │ memory/*.md  │   │ scripts/     │   │ Plugins      │   │ Eval / Raw   │
     │ users/<id>   │   │ (versioned)  │   │ (pinned)     │   │ Harbor+Tinker│
     └──────────────┘   └──────────────┘   └──────────────┘   └──────────────┘
```

### Why Eval Is the Ceiling of RSI
Without deterministic evaluation gates, self-modifying agents silently drift,
overfit to one bad session, or amplify indirect prompt injections into permanent
rules (OWASP ASI06:2026). Every ring therefore enforces the same invariant:

1. **Trace Provenance:** Every proposed change must cite exact `run_id`(s) and
   outcome/override signals.
2. **Pre-Approval Safety Scan:** Prompt-injection guardrail + `TelemetryRedactor`
   reject poisoned or secret-leaking drafts automatically before a human is asked.
3. **Evaluation Gate:** Proposed Memory updates, Skills, Extensions, and Model
   checkpoints are tested against regression eval cases (built from past
   production traces and Harbor tasks) inside isolated sandboxes so regressions
   are caught before promotion.
4. **Human `ASK` Gate + Versioned Rollback:** Governance policy (`deny` > `ask`
   > `allow`) stays strictly outside the model. No agent can silently promote a
   change into production or weaken its own policy.

---

## Phased 3-Release Plan

### Release 1 — `v0.8.0`: Trace Bus, Ring 1 (Memory), Ring 4 (Training & Eval Export), Eval Gate v1
Detailed unit plan: [`layer4-memory-and-training-plan.md`](./layer4-memory-and-training-plan.md).

- **Trace Bus upgrades:** Query helpers over finished runs by outcome reward,
  policy denials, errors, and human `edited_arguments` approval overrides.
- **Ring 4 (`export-training` & `record-outcome` CLI):** Export redacted runs
  offline to **SFT** (OpenAI + TRL), **DPO** (`trl` + `openai` schemas),
  **Eval** (Inspect AI + OmniCoreAgent eval runner), and **Raw** (GRPO / rLLM
  with `logprobs`), plus a GitHub Action `record_outcome` workflow.
- **Eval Gate v1 (`core/evals/`):** Deterministic regression evaluator that runs
  exported eval JSONL cases (checking tool-call invariants, policy violations,
  budget compliance, secret leaks, and expected outputs) so candidate changes
  can be scored before promotion.
- **Ring 1 (Governed Workspace Memory):** `MEMORY.md` (200-line / 24 KiB cap) +
  `memory/*.md` + optional per-user `memory/users/<user_id>.md`, symlink
  rejection, guardrail + redaction, KV-cache-safe suffix placement, and
  `write_policy="ask"` by default.
- **Approval-Gated `ReflectionWorker`:** Scheduled background worker on
  `BackgroundAgentManager` that reads redacted traces + negative outcomes +
  human `edited_arguments` overrides, runs guardrail/redaction + optional eval
  checks, and parks durably in `AWAITING_APPROVAL` with a unified diff.
- **Docs:** First-class `docs/benchmarks.mdx` page.

### Release 2 — `v0.9.0`: Ring 2 (Governed Self-Evolving Skills) & Harbor+Tinker RL Bridge
- **Harden `SkillManager` (`core/skills/`):**
  - Run `PromptInjectionGuard` + size/symlink checks on `SKILL.md` discovery
    (closing the current load-time gap).
  - Enforce `allowed-tools` narrowing declared in `SKILL.md` frontmatter.
  - Add `skill.files.write` capability (`ASK` by default), versioned snapshots
    (`.agents/skills/.history/`) for 1-command rollback, and clean between-run
    reload.
- **Trace-to-Skill Synthesizer (`propose_skill` / `propose_skill_patch`):**
  - Distills repeated high-reward multi-step trajectories into reusable
    `SKILL.md` + optional helper `scripts/`.
  - Diagnoses failed runs that used an existing skill and proposes targeted
    patches.
  - Runs sandbox verification + eval-gate regression check + guardrail scan
    before parking at an `ASK` approval gate with unified diff & trace citations.
- **Harbor + Tinker RL Compatibility:**
  - Verify `OmniCoreHarborAgent` works cleanly through Harbor's capture proxy
    (`harbor serve` / Harbor Hub + Tinker RL `tinker_cookbook.recipes.harbor_rl`)
    so users can train open-weight models (e.g., Qwen) directly on governed
    OmniCoreAgent rollouts with zero retokenization drift via ATIF.

### Release 3 — `v0.10.0`: Ring 3 (Governed Extensions, Lifecycle Hooks & Sandboxed Plugins)
- **Deterministic Lifecycle Hooks (`omnicoreagent.extensions.hooks`):**
  - Typed hooks: `before_model_call`, `before_tool_call`, `after_tool_call`,
    `on_run_end`, `on_outcome`.
  - Strictly subordinate to `GovernanceEngine`: hooks can observe, enrich, or
    veto, but can never bypass `DENY` or `ASK` policy rules.
- **Governed Plugin Bundler (`PluginManifest`):**
  - Packages `tools`, `hooks`, `skills`, and `mcp_servers` into one unit with
    explicit declared capabilities and pinned SHA-256 digests (defending against
    the 2026 "out-of-sandbox" and unpinned version-swap plugin attacks).
- **Agent-Authored Extensions Workflow:**
  - Agent authors a candidate Python tool/plugin + `pytest` regression tests
    inside an isolated Docker/Modal/E2B sandbox, runs `pytest` + eval gate until
    green, and submits the diff + capability manifest + test report to a human
    `ASK` gate (or GitHub PR)—never `exec()`ing unreviewed agent-written code on
    the host.

---

## Security Invariants Across All Releases

1. **No self-escalation:** Memory, Skills, Hooks, and Plugins can never add
   `ALLOW` rules or modify active `policy.json`.
2. **Fail-closed on untrusted content:** Any guardrail failure, symlink escape,
   or unverified digest skips/denies execution and records the reason in trace
   telemetry.
3. **Human boundary on promotion:** Every promotion across Rings 1–3 pauses at a
   durable `ASK` gate (or Git PR) with unified diff, provenance `run_id`s, and
   eval-gate results.
