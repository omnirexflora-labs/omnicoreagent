# OmniCoreAgent Benchmarks

| Benchmark | What it measures | Result |
| --- | --- | --- |
| **[Crash after an approved payment](./crash_after_approval.py)** | Does an approved payment run twice when the process is killed right after it? | With an approval rule, one payment in 20 of 20 crash runs. With no rule and a model that asks to pay again, two payments in 10 of 10. |
| **[Terminal-Bench 2.0](./terminal-bench/)** (10 official ops tasks, run with Harbor) | Do policies, checkpoints and trace recording lower accuracy on ordinary engineering tasks? | 9 of 10 passed, the same as Harbor's `terminus-2` on the same model (`gpt-6.1-terra`). It cost about 1.2 cents more per task ($0.031 against $0.019). |

The **[Governed Ops Suite](./governed_ops/)** is also here, but its comparison with a plain tool loop is withdrawn. That page says why.

## Reproducing

```bash
pip install "omnicoreagent[postgres]"
python benchmarks/crash_after_approval.py        # no API key; Linux or macOS
```

Terminal-Bench needs Docker or Modal, and an `LLM_API_KEY` in your environment or `.env`. See [`terminal-bench/README.md`](./terminal-bench/README.md).
