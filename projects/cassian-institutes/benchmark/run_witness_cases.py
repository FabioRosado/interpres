"""Rerun the current corrected-source witness A prompt on complete chapters.

Example: .venv/bin/python projects/cassian-institutes/benchmark/run_witness_cases.py --split held_out
"""

from __future__ import annotations

import argparse
import json
import sys
import time
from datetime import datetime, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parents[3]
HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(ROOT))

from interpres.cache import canonical_digest
from interpres.config import load_config
from interpres.providers import ModelProvider
from interpres.source import load_chunks
from interpres.tasks import TaskProfile


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--split", choices=["development", "held_out"], required=True)
    parser.add_argument("--out", type=Path, help="JSONL output path; defaults to a new rerun file")
    args = parser.parse_args()

    cases = [json.loads(line) for line in (HERE / "semantic-cases.jsonl").read_text().splitlines()]
    chapters = sorted({item["chapter"] for item in cases if item["split"] == args.split})
    config = load_config(ROOT / "projects/cassian-institutes/pipeline.yaml")
    chunks = {}
    for chunk in load_chunks(config, 6):
        chapter = chunk["source_units"][0]["chapter_number"]
        if chapter in chunks:
            parser.error(f"chapter {chapter} has multiple chunks; complete-chapter probe unavailable")
        chunks[chapter] = chunk
    task = TaskProfile.from_config(config)
    spec = config.model("witness_a")
    provider = ModelProvider(config)
    output = args.out or HERE / f"context-witness-a-{args.split}-rerun.jsonl"
    if output.exists():
        parser.error(f"output already exists: {output}; use --out with a new path")

    with output.open("w", encoding="utf-8") as handle:
        for chapter in chapters:
            chunk = chunks[chapter]
            prompt = task.witness_prompt(chunk)
            started = time.perf_counter()
            response = provider.chat(spec, prompt, json_mode=False)
            record = {
                "chapter": chapter,
                "chunk_id": chunk["chunk_id"],
                "source_fingerprint": chunk["source_fingerprint"],
                "chapter_heading": chunk.get("chapter_heading"),
                "prompt_digest": canonical_digest(prompt),
                "model": spec.cache_identity(),
                "translation": response.content,
                "provider_attempts": response.attempts,
                "elapsed_seconds": round(time.perf_counter() - started, 3),
                "finished_at": datetime.now(timezone.utc).isoformat(),
            }
            handle.write(json.dumps(record, ensure_ascii=False) + "\n")
            handle.flush()
            print(f"Chapter {chapter}: {record['elapsed_seconds']} seconds", flush=True)


if __name__ == "__main__":
    main()
