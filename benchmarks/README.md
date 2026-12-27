# OmniCoreAgent Benchmarks

| Benchmark | What it measures | Result |
| --- | --- | --- |
| **[Crash after an approved payment](./crash_after_approval.py)** | Does an approved payment run twice when the process is killed right after it? | One payment in 30 of 30 crash runs. If the model asks to pay again, the run waits for a person, with or without an approval rule. (On 0.8.0 and earlier, without a rule: two payments in 10 of 10.) |
| **[Terminal-Bench 2.0](./terminal-bench/)** (10 official ops tasks, run with Harbor) | Do policies, checkpoints and trace recording lower accuracy on ordinary engineering tasks? | 9 of 10 passed, the same as Harbor's `terminus-2` on the same model (`gpt-6.1-terra`). It cost about 1.3 cents more per task ($0.031 against $0.019), on one run of each task. |

## Reproducing

```bash
pip install "omnicoreagent[postgres]"
python benchmarks/crash_after_approval.py        # no API key; Linux or macOS
```

Terminal-Bench needs Docker or Modal, and an `LLM_API_KEY` in your environment or `.env`. See [`terminal-bench/README.md`](./terminal-bench/README.md).
