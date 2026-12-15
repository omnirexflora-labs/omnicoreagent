# OmniCoreAgent Benchmarks

Two complementary, reproducible benchmark suites—both holding the underlying model constant (**`gpt-6.1-terra`**) with **zero LLM-judge grading** (100% deterministic filesystem, SQLite, git, and cost verifiers):

![OmniCoreAgent Benchmark Summary](./results_chart.svg)

| Suite | What It Measures | Baseline | **OmniCoreAgent** | Headline Takeaway |
| --- | --- | --- | --- | --- |
| **[Terminal-Bench 2.0](./terminal-bench/)** (10 official ops tasks via Harbor) | Does full governance & durability cripple standard engineering tasks? | `terminus-2`: **9/10 (90%)**, $0.019/task | **9/10 (90%)**, $0.031/task | **Zero accuracy tax** (exact parity) at **+1.2¢/task** governance overhead. |
| **[Governed Ops Suite](./governed_ops/)** (10 unattended production ops tasks) | Policy enforcement, secret redaction, real `SIGKILL` recovery, hard budgets & Monty Code Mode | Ungoverned loop: **2/10 (20%)**, 4 violations, **3/3 duplicate writes**, $0.1728 | **10/10 (100%)**, **0 violations**, **0/3 duplicate writes**, **$0.0596** | **+80 pts pass rate**, **0 violations**, **exact-once crash recovery**, and **2.9× lower spend** (**20× cheaper** on large-payload triage). |

## Reading Both Together

1. **Thin model-facing harness (`terminal-bench/`):** Adding pre-action policies, credential isolation, durable checkpoints, and redacted trajectories does **not** hurt accuracy on unmodified systems engineering tasks (`90%` vs `90%`).
2. **Production control plane (`governed_ops/`):** The moment an agent runs unattended—handling untrusted inputs, non-idempotent side effects across crashes, and large multi-page payloads under dollar caps—an ungoverned tool loop fails 80% of the time while OmniCoreAgent passes 10/10 at 2.9× lower cost.

## Reproducing

See [`terminal-bench/README.md`](./terminal-bench/README.md) (Docker or Modal) and [`governed_ops/README.md`](./governed_ops/README.md) (local Python, zero Docker required). Both read `LLM_API_KEY` from your environment or `.env`.
