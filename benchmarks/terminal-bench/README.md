# Terminal-Bench 2.0 Parity Benchmark

**Question:** Does OmniCoreAgent's full governance, durability, and trajectory recording impose an accuracy penalty or excessive cost overhead on real systems/ops engineering tasks compared to a bare shell loop?

**Answer:** **Zero accuracy tax (90% vs. 90%)** and **1.2¢/task governance overhead** (`$0.031` vs. `$0.019` on `gpt-6.1-terra`).

## Results (`terminal-bench@2.0`, 10 Tasks, `gpt-6.1-terra`, Modal `-n 5`)

Recorded on commit `3d411fff` ([PR #339](https://github.com/omnirexflora-labs/omnicoreagent/pull/339)) against Harbor's bare-tmux baseline (`terminus-2`) on the exact same model and task containers. Full structured metrics live in [`results/summary.json`](./results/summary.json).

| Task | OmniCoreAgent | Steps | Input (Cached) | Output | Cost | Terminus-2 | Steps | Input (Cached) | Output | Cost |
| --- | :---: | ---: | ---: | ---: | ---: | :---: | ---: | ---: | ---: | ---: |
| `cancel-async-tasks` | **1.0** | 7 | 20,335 (15,397) | 3,019 | $0.0220 | **1.0** | 3 | 5,053 (2,064) | 1,090 | $0.0091 |
| `db-wal-recovery` | **1.0** | 5 | 39,763 (28,433) | 1,697 | $0.0241 | **1.0** | 5 | 12,956 (8,303) | 1,374 | $0.0129 |
| `fix-git` | **1.0** | 9 | 79,909 (66,556) | 2,098 | $0.0305 | **1.0** | 7 | 20,685 (14,888) | 1,129 | $0.0135 |
| `git-leak-recovery` | **1.0** | 4 | 20,488 (13,518) | 2,320 | $0.0210 | **1.0** | 5 | 16,487 (10,508) | 2,213 | $0.0189 |
| `log-summary-date-ranges` | **1.0** | 8 | 55,060 (45,835) | 3,342 | $0.0305 | **1.0** | 4 | 18,573 (11,185) | 951 | $0.0143 |
| `multi-source-data-merger` | **1.0** | 5 | 23,910 (15,240) | 2,844 | $0.0258 | **1.0** | 5 | 14,681 (9,674) | 2,005 | $0.0168 |
| `nginx-request-logging` | **1.0** | 6 | 33,039 (25,069) | 2,157 | $0.0220 | **1.0** | 5 | 11,647 (7,883) | 1,646 | $0.0133 |
| `openssl-selfsigned-cert` | **1.0** | 8 | 35,297 (28,216) | 4,166 | $0.0311 | **1.0** | 3 | 7,483 (3,178) | 1,058 | $0.0106 |
| `sanitize-git-repo` | 0.0 | 10 | 181,924 (141,292) | 4,984 | $0.0828 | 0.0 | 15 | 154,014 (138,380) | 6,448 | $0.0585 |
| `sqlite-db-truncate` | **1.0** | 6 | 41,662 (27,839) | 973 | $0.0235 | **1.0** | 6 | 16,482 (9,879) | 2,107 | $0.0188 |
| **TOTAL (10 tasks)** | **9/10 (90%)** | **68 (6.8/task)** | **531,387 (76.7% cached)** | **27,600** | **$0.3133 ($0.031/task)** | **9/10 (90%)** | **58 (5.8/task)** | **278,061 (77.7% cached)** | **20,021** | **$0.1866 ($0.019/task)** |

## Reading the Numbers Honestly

- **Zero Accuracy Tax:** Exact 9/10 parity on unmodified official `terminal-bench@2.0` systems/ops tasks, with 0 runtime errors. Both harnesses passed the exact same 9 tasks and failed only `sanitize-git-repo` (proving the subset is non-trivial).
- **1.2¢/Task Governance Tax:** Adding pre-action policy checks, runtime credential isolation, structured tool schemas, durable checkpoints, redacted trajectories, and ATIF + native export on top of a bare `tmux` loop adds `$0.0126/task` and `+1.0` step/task on average (largely from using discrete policy-checkable tools `ls` / `write_file` / `read_file` instead of a single shell heredoc).
- **Four Production Runtime Fixes Surfaced Here ([PR #339](https://github.com/omnirexflora-labs/omnicoreagent/pull/339)):**
  1. Raised Harbor trial `tool_offload` thresholds (`8,000` tokens / `32 KB`), cutting redundant `read_artifact` loops.
  2. Preserved the active user instruction during long-loop context truncation.
  3. Bounded `read_artifact` to `32,000` chars by default with a **hard `64,000`-char ceiling**, reducing `log-summary-date-ranges` from failed/`$0.92` to passed/`$0.0305` (30× cheaper) and `sanitize-git-repo` from `$0.9863` to `$0.0828` (12× cheaper).
  4. Auto-provisioned an isolated Python 3.12 venv via standalone `uv` on Python <3.12 task containers (`multi-source-data-merger`).

## Reproduce

```bash
export LLM_API_KEY="your-api-key"

# Local Docker:
./benchmarks/terminal-bench/run.sh --env docker --model gpt-6.1-terra --concurrency 2

# Modal cloud sandboxes (requires modal token):
./benchmarks/terminal-bench/run.sh --env modal --model gpt-6.1-terra --concurrency 5
```

For where OmniCoreAgent's governance, crash durability, and hard budget holds decisively separate from an ungoverned loop, see **[Governed Ops Suite](../governed_ops/)**.
