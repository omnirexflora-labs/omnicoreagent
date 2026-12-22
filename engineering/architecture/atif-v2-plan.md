# ATIF v2.0 Native Trajectory, Streaming, WAL & Harbor Integration Plan

Status: Approved for implementation (`feat/atif-v2`).
Scope: Pure ATIF v2.0 cutover across core telemetry, durable WAL crash-recovery lineage, Redis Streams live publishing, delayed `record_outcome` extension rows, `atif.adapters` plugin registration, and Harbor `0.31.0` integration. No ATIF v1.x backward compatibility is retained.

## Why This Architecture

ATIF v2.0 (`https://atif.dev/schema/v2.0/`, co-developed by Harbor and Google for Harbor `0.31+`, Google Agent Command Center `agents-cli ui`, Arize Phoenix, NVIDIA NeMo, and RL training loops) maps 1-to-1 onto OmniCoreAgent's runtime primitives:

- **Reuse the official `atif==2.0.0` SDK directly** (`EventWriter`, `StreamConsolidator` / `consolidate()`, `BuiltinActionNormalizer` + `ActionNormalizerChain`, `BlobStore`, `Validator` / `validate()`, `atif.v2` Pydantic models, `atif.adapters` plugin entry point) instead of re-implementing schema boilerplate.
- **Keep OmniCoreAgent's WAL (`run_states` in SQL/Redis/MongoDB) as the execution source of truth** and join WAL ground truth into ATIF v2.0 so crash-resume segments become linked `parent_reason="continuation"` trajectories, retry attempts become `parent_reason="retry"`, and any side effect recorded by the WAL before a hard `SIGKILL` is never silently missing even if telemetry buffers were lost.
- **Register `"omnicoreagent"` under `[project.entry-points."atif.adapters"]`** so `atif`, `harbor 0.31.0` (`harbor run --agent omnicoreagent.harbor:OmniCoreAgentHarbor --atif-version 2`), and Google Agent Command Center automatically discover and convert OmniCoreAgent runs without upstream patches.

## Extension Namespaces (Strict Reverse-DNS per ATIF v2.0)

- `com.omnicoreagent.wal` — per-action and per-trajectory WAL durability facts (`wal_state`, `wal_outcome`, `idempotent`, `arguments_digest`, `recovered_outcome`, `run_id`, `attempt`, `wal_reconciled`).
- `com.omnicoreagent.governance` — policy enforcement metadata (`policy_hash`, `capability`, `matched_rule_ids`, `effect`, `reason_code`, `approval_id`).
- `com.omnicoreagent.outcome` — appendable `ExtensionRecord` rows emitted whenever `agent.record_outcome()` fires (`schema_version`, `outcome_id`, `source`, `reward`, `label`, `detail`, `recorded_at`), never mutating the immutable trajectory.

## Canonical Action Mapping

Chained via `ActionNormalizerChain([OmniCoreAgentActionNormalizer(), BuiltinActionNormalizer()])`:

| OmniCoreAgent Tool | ATIF v2.0 `Action.canonical.type` | Notes |
| --- | --- | --- |
| `execute` | `shell_command` | command, cwd, exit_code |
| `run_code` (Monty) | `script_exec` | inner calls (`call_id.1`, `.2`, ...) emitted as linked `Action`s with `parent_action_id` |
| `read_file`, `read_artifact`, `tail_artifact` | `file_read` | path/artifact URI |
| `write_file`, `edit_file`, `insert_file` | `file_write` | path |
| `glob`, `grep`, `search_artifact` | `file_search` | pattern/query |
| `ls`, `list_artifacts` | `file_list` | path |
| `move_file` | `file_move` | source/dest |
| `delete_file`, `clear_files` | `file_delete` | path |
| `spawn_subagents`, `delegate_*` | `subagent` | child trajectory linked via `parent_trajectory_id`, `parent_action_id`, `parent_reason="subagent"` |
| `read_skill_file` | `skill_reference` | skill name & file path |
| `run_skill_script` | `skill_script` | skill name & script |
| `tools_retriever` | `resource_discovery` | query |
| MCP tools (`provider="mcp"`) | `mcp_tool` | server + tool provenance + `AgentMetadata.mcp_servers` |

## Native ATIF v2.0 Fields Populated

- `Action.approval` (`ApprovalInfo`) from governance policy/human approvals (`approved` / `rejected` / `timeout`, `authority`: `user` / `policy`, `reviewer`, `reason`, `decision_time`).
- `Trajectory.environments[].sandbox` (`SandboxMetadata`) from sandbox provider/manifest (`type`, `image`, `network_restricted`, `filesystem_restricted`, `writable_roots`, `approval_mode`).
- `Step.compaction` (`CompactionInfo`) from `context_compression` events (`trigger`, `summary`, `tokens_before`, `tokens_after`).
- `StepMetrics` / `FinalMetrics`: `input_tokens`, `output_tokens`, `cache_read_tokens`, `reasoning_tokens`, `cost_usd`, `cost_source`, `retry_count`, `duration_ms`, `prompt_token_ids`, `completion_token_ids`, `logprobs`.
- `BlobReference` (SHA-256) via `LocalAtifBlobStore` whenever a tool output exceeds the 16 KiB inline limit (`16_384` bytes), keeping a 16 KiB inline preview + content-addressed blob.

## Units of Work

1. **Dependencies & Vendored Official Schemas**
   - `pyproject.toml`: `pydantic[email]>=2.14.0`, `atif[pydantic]>=2.0.0,<2.1` in core deps, `harbor>=0.31.0` in `[harbor]`, `[project.entry-points."atif.adapters"]` -> `omnicoreagent`.
   - Vendor `atif-record.schema.json`, `canonical-actions.schema.json`, `common-defs.schema.json` in `tests/fixtures/atif_v2/`.
2. **Core ATIF v2.0 Package (`src/omnicoreagent/core/telemetry/atif/`)**
   - `blobs.py` — `LocalAtifBlobStore(atif.BlobStore)` + 16 KiB preview & `BlobReference` helper.
   - `normalizer.py` — `OmniCoreAgentActionNormalizer` + `build_omnicoreagent_normalizer()`.
   - `outcomes.py` — `build_outcome_extension_record()` + `append_outcome_extension()`.
   - `translator.py` — WAL + multi-segment `TelemetryTrace` + subagents -> ATIF v2.0 `EventRecord`/`ExtensionRecord` stream + `consolidate_to_atif_v2()` delegating to `atif.consolidate()`.
   - `stream.py` — live `AtifEventStreamSink` (`atif.EventWriter` -> `.atif-e.jsonl`) + optional `RedisAtifStreamPublisher` (`omnicoreagent[events]` -> Redis Streams `omnicoreagent:atif:events`).
   - `exporter.py` — `AtifTelemetryExporter(TelemetryExporter)` wired into `build_telemetry_exporter` (`kind="atif"`), plus `record_outcome()` integration.
   - `adapter.py` — `OmniCoreAgentAtifAdapter(FilesystemSessionMixin)` registered under `entry-points."atif.adapters"`.
3. **Pure ATIF v2.0 Cutover for Harbor `0.31.0` & Headless CLI**
   - Remove `ATIF-v1.8` generation from `src/omnicoreagent/harbor/trial.py` and `agent.py`.
   - Implement `OmniCoreAgentHarbor.remote_session_logs_dir` and native ATIF v2.0 output (`trajectory.atif-e.jsonl` + `trajectory.atif.jsonl`).
   - Update `src/omnicoreagent/cli/headless.py` to emit native ATIF v2.0 files alongside `result.json` + native session record.
4. **Tests & Dual Schema Validation**
   - `tests/test_atif_v2.py`: validates every emitted `.atif-e.jsonl` and `.atif.jsonl` against both `atif.validate()` (0 errors) and vendored official JSON Schema 2020-12 files; covers WAL crash/resume lineage, `code_mode` child actions, subagents, approvals, sandboxes, compaction, 16 KiB blobs, delayed `record_outcome`, `atif.adapters` plugin discovery, and Redis Streams ATIF publishing.
   - Update `tests/test_harbor_trial.py` for pure ATIF v2.0 and `AgentFactory.native_atif_versions()` -> `"2"`.
5. **Docs & Full Verification**
   - Update `docs/` for ATIF v2.0, `AtifTelemetryExporter`, Redis ATIF streaming, and Harbor `0.31.0`.
   - Run full `ruff check` + CI pytest suite + live end-to-end verification (`gpt-6.1-terra` + PostgreSQL 16 + Redis 7 + external Streamable HTTP MCPs + real `SIGKILL` + `code_mode` + delayed `record_outcome` + `atif validate` + `atif inspect`).
