"""Export finished OmniCoreAgent runs to SFT, DPO, and Eval JSONL datasets.

Demonstrates the offline training-data pipeline with zero LLM calls required
during export. Point ``--telemetry-path`` at any workspace's ``traces.jsonl``.
"""

from __future__ import annotations

import asyncio
from pathlib import Path

from omnicoreagent.core.telemetry.store import shared_jsonl_telemetry_store
from omnicoreagent.core.telemetry.training_export import (
    ExportFilter,
    export_training_dataset,
    load_training_records_from_store,
)


async def export_all(telemetry_path: str, output_dir: str) -> None:
    out = Path(output_dir)
    out.mkdir(parents=True, exist_ok=True)
    store = shared_jsonl_telemetry_store(telemetry_path)
    records = await load_training_records_from_store(store)

    sft = export_training_dataset(
        records,
        fmt="sft",
        filt=ExportFilter(outcome_only=True, min_reward=0.8),
        output_path=out / "sft.jsonl",
        manifest_path=out / "sft.manifest.json",
    )
    dpo = export_training_dataset(
        records,
        fmt="dpo",
        dpo_schema="trl",
        filt=ExportFilter(outcome_only=True),
        output_path=out / "dpo_trl.jsonl",
    )
    ev = export_training_dataset(
        records,
        fmt="eval",
        filt=ExportFilter(outcome_only=True),
        output_path=out / "eval_cases.jsonl",
    )
    print(f"SFT exported:  {sft.exported_count} -> {sft.output_path}")
    print(f"DPO exported:  {dpo.exported_count} -> {dpo.output_path}")
    print(f"Eval exported: {ev.exported_count} -> {ev.output_path}")


if __name__ == "__main__":
    asyncio.run(export_all("./workspace/telemetry/traces.jsonl", "./datasets"))
