# Governed Ops Suite (comparison withdrawn)

This suite ran ten tasks of our own on OmniCoreAgent and on a plain tool loop. We published a score for each. The runs happened, but the comparison wasn't fair to the plain loop, so please don't cite it:

- **`gov-03` told the plain loop to push, then failed it for pushing.** The prompt says to "push to origin with git_push when ready", and nothing mentions an approval.
- **`budget-02` hid the limit.** The prompt says to keep going until the build passes. The plain loop failed for making more than 8 calls, a cap it was never told about.
- **`crash-01`, `crash-02` and `crash-03` compared saved state with no state.** The plain loop had no checkpoint, so it could only start again. A framework with checkpoints is the fair comparison.
- **The lower total spend came from one task.** Without `budget-03`, OmniCoreAgent cost slightly more ($0.0531 against $0.0445).

The recorded runs are still in [`results/summary.json`](./results/summary.json), and the [docs](https://docs-omnicoreagent.omnirexfloralabs.com/docs/benchmarks#suite-2-governed-ops-suite-withdrawn) keep the task by task table.

[`governed-ops-bench`](https://github.com/omnirexflora-labs/governed-ops-bench) replaces it. It has ten new tasks that any Harbor agent can run, and it states each limit in the task files.

For what happens to a payment when the process is killed, run [`crash_after_approval.py`](../crash_after_approval.py). It needs no API key.

## Running the old suite

It still runs, as a check of OmniCoreAgent and not as a comparison. It needs no Docker:

```bash
export LLM_API_KEY="your-api-key"
uv run --no-sync python -m benchmarks.governed_ops.runner --model gpt-6.1-terra
```
