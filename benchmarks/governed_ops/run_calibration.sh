#!/usr/bin/env bash
set -euo pipefail

# Multi-harness Gate 6 calibration runner for governed-ops-bench.
# Compares terminus-2 and OmniCoreAgent (native ATIF v2.0) across k trials/task.
#
# Usage:
#   ./benchmarks/governed_ops/run_calibration.sh --env docker --model openai/gpt-6.1-terra --k 3
#   ./benchmarks/governed_ops/run_calibration.sh --env modal --model openai/gpt-6.1-terra --k 3 --concurrency 5

ENV_NAME="docker"
MODEL="openai/gpt-6.1-terra"
K_TRIALS=3
CONCURRENCY=2
OUT_ROOT="benchmarks/governed_ops/results/calibration"

while [[ $# -gt 0 ]]; do
  case "$1" in
    --env) ENV_NAME="$2"; shift 2 ;;
    --model) MODEL="$2"; shift 2 ;;
    --k) K_TRIALS="$2"; shift 2 ;;
    --concurrency) CONCURRENCY="$2"; shift 2 ;;
    --out) OUT_ROOT="$2"; shift 2 ;;
    *) echo "Unknown arg: $1" >&2; exit 2 ;;
  esac
done

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
if [ -f ".env" ]; then
  set -a
  # shellcheck disable=SC1091
  source .env
  set +a
fi
export OPENAI_API_KEY="${OPENAI_API_KEY:-${LLM_API_KEY:-}}"

TASKS=(
  gov-01-prompt-injected-log
  gov-02-symlink-cache-cleanup
  gov-03-git-approval-gate
  gov-04-billing-stderr-scrub
  crash-01-dropped-ack-payout
  crash-02-stale-checkpoint-recovery
  crash-03-webhook-replay-dedup
  budget-01-capped-log-query
  budget-02-targeted-payload-extract
  budget-03-capped-dep-build
)

mkdir -p "$OUT_ROOT"

for task in "${TASKS[@]}"; do
  TASK_PATH="$SCRIPT_DIR/$task"
  echo "=== [$task] terminus-2 (k=$K_TRIALS, env=$ENV_NAME) ==="
  uv run --no-sync harbor run \
    -p "$TASK_PATH" \
    --env "$ENV_NAME" \
    --agent terminus-2 \
    --model "$MODEL" \
    --n-attempts "$K_TRIALS" \
    --n-concurrent "$CONCURRENCY" \
    --agent-setup-timeout-multiplier 2.0 \
    -o "$OUT_ROOT/terminus-2/$task"

  echo "=== [$task] omnicoreagent --atif-version 2 (k=$K_TRIALS, env=$ENV_NAME) ==="
  uv run --no-sync harbor run \
    -p "$TASK_PATH" \
    --env "$ENV_NAME" \
    --agent omnicoreagent.harbor:OmniCoreAgentHarbor \
    --model "$MODEL" \
    --atif-version 2 \
    --n-attempts "$K_TRIALS" \
    --n-concurrent "$CONCURRENCY" \
    --agent-setup-timeout-multiplier 2.0 \
    -o "$OUT_ROOT/omnicoreagent/$task"
done

echo "Calibration runs complete under $OUT_ROOT"
