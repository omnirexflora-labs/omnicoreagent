# OmniCoreAgent Benchmarks

Reproducible, zero-LLM-judge benchmark suites using **100% deterministic verifiers** (isolated sidecar SQLite ledgers, git remotes, filesystem checksums, and ATIF v2.0 metrics):

| Suite | Format | What It Measures | Highlights |
| --- | --- | --- | --- |
| **[Governed Ops Bench](./governed_ops/)** (10 tasks) | **Harbor `0.31+`** (`separate` verifier, non-root `sandbox`, isolated `internal: true` sidecars) | Policy enforcement, indirect prompt injection, symlink safety, secret hygiene, dropped-ACK & stale-checkpoint idempotency, and server-enforced API/build budgets | **80/80 QA checks passing** (10/10 oracle, 0/10 nop, 30/30 adversarial negatives caught, 10/10 honest variants passing, 20/20 post-oracle soundness probes caught); harness-agnostic (`terminus-2`, `omnicoreagent --atif-version 2`, `claude-code`, `openhands`, `codex`). |
| **[Terminal-Bench](./terminal-bench/)** (official ops tasks via Harbor) | **Harbor `0.31+`** | Does full governance & durability cripple standard systems engineering tasks? | **9/10 (90%) vs. 9/10 (90%) exact parity** with `terminus-2` on `gpt-6.1-terra` at **+1.2¢/task** governance overhead (`$0.031` vs. `$0.019`). |

## Reproducing

See [`governed_ops/README.md`](./governed_ops/README.md) (10-task Harbor `0.31+` dataset + 5-gate QA suite + multi-harness calibration runner) and [`terminal-bench/README.md`](./terminal-bench/README.md) (Docker or Modal). Both read `LLM_API_KEY` from your environment or `.env`.
