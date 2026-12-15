#!/usr/bin/env bash
set -euo pipefail

# Reproducible runner: 10 official terminal-bench@2.0 tasks on the same model
# comparing OmniCoreAgent vs Harbor's bare tmux baseline (terminus-2).
#
# Usage:
#   export LLM_API_KEY="your-api-key"
#   ./benchmarks/terminal-bench/run.sh --env docker --model gpt-6.1-terra
#   ./benchmarks/terminal-bench/run.sh --env modal  --model gpt-6.1-terra --concurrency 5

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
ENV_BACKEND="docker"
MODEL="gpt-6.1-terra"
CONCURRENCY="2"
OUT_DIR="${SCRIPT_DIR}/runs"

while [[ $# -gt 0 ]]; do
  case "$1" in
    --env)         ENV_BACKEND="$2"; shift 2 ;;
    --model)       MODEL="$2"; shift 2 ;;
    --concurrency) CONCURRENCY="$2"; shift 2 ;;
    --out)         OUT_DIR="$2"; shift 2 ;;
    *) echo "Unknown flag: $1" >&2; exit 2 ;;
  esac
done

if [[ -z "${LLM_API_KEY:-}" ]]; then
  echo "Error: export LLM_API_KEY before running." >&2
  exit 1
fi

mapfile -t TASKS < "${SCRIPT_DIR}/tasks.txt"
TASK_FLAGS=()
for t in "${TASKS[@]}"; do
  [[ -n "$t" ]] && TASK_FLAGS+=(-i "$t")
done

mkdir -p "$OUT_DIR"

echo "==> Running OmniCoreAgent on ${#TASKS[@]} terminal-bench@2.0 tasks (model=${MODEL}, env=${ENV_BACKEND})"
uv run --no-sync omnicoreagent harbor run \
  -d terminal-bench@2.0 \
  -m "$MODEL" \
  -e "$ENV_BACKEND" \
  -n "$CONCURRENCY" \
  --agent-setup-timeout-multiplier 2.0 \
  "${TASK_FLAGS[@]}" \
  -o "$OUT_DIR" \
  --job-name "omnicoreagent-tb2-10"

echo "==> Running Terminus-2 baseline on ${#TASKS[@]} terminal-bench@2.0 tasks (model=${MODEL}, env=${ENV_BACKEND})"
OPENAI_API_KEY="$LLM_API_KEY" uv run --no-sync harbor run \
  -d terminal-bench@2.0 \
  -a terminus-2 \
  -m "openai/${MODEL}" \
  -e "$ENV_BACKEND" \
  -n "$CONCURRENCY" \
  "${TASK_FLAGS[@]}" \
  -o "$OUT_DIR" \
  --job-name "terminus2-tb2-10"

echo "==> Done. Inspect results:"
echo "    uv run --no-sync omnicoreagent harbor results ${OUT_DIR}/omnicoreagent-tb2-10"
echo "    uv run --no-sync omnicoreagent harbor results ${OUT_DIR}/terminus2-tb2-10"
