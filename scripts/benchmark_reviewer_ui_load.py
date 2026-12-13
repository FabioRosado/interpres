from __future__ import annotations

import argparse
import json
import statistics
import sys
import time
from pathlib import Path
from typing import Any
from unittest.mock import patch

import yaml

REPOSITORY_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPOSITORY_ROOT))
sys.path.insert(0, str(REPOSITORY_ROOT / "interpres"))

from interpres.config import PipelineConfig
from interpres.review import ReviewRepository
from interpres.review_server import ReviewProjectCatalog


def timed(action: Any) -> tuple[Any, float, int]:
    started = time.perf_counter()
    value = action()
    elapsed_ms = (time.perf_counter() - started) * 1000
    response_bytes = len(json.dumps(value, ensure_ascii=False, default=str).encode("utf-8"))
    return value, elapsed_ms, response_bytes


def main() -> None:
    parser = argparse.ArgumentParser(
        description="Measure the read-only reviewer data path with local sync disabled in memory."
    )
    parser.add_argument(
        "--config",
        type=Path,
        default=Path("projects/chrysostom-homilies/pipeline.yaml"),
    )
    parser.add_argument("--runs", type=int, default=5)
    args = parser.parse_args()
    if args.runs < 1:
        parser.error("--runs must be at least 1")

    config_path = args.config.resolve()
    with config_path.open("r", encoding="utf-8") as handle:
        config_data = yaml.safe_load(handle)
    config = PipelineConfig(path=config_path, root=config_path.parent, data=config_data)
    # ReviewRepository.sync_now() sees this in-memory override and returns without
    # opening the configured Automerge transport or touching local sync storage.
    config.data["sync"] = {"enabled": False}
    # Global catalog discovery uses load_config for sibling projects. Suppress
    # its optional .env loading because environment values are irrelevant here.
    with patch("interpres.config.load_env_file", return_value=[]):
        catalog = ReviewProjectCatalog(config)
    project_payload, catalog_ms, catalog_bytes = timed(catalog.to_api)
    repository = catalog.repository(config.project_id, book=1, profile="production")
    chunks_path = repository.chunks_path
    if not chunks_path.is_file():
        raise SystemExit(f"Book 1 chunk artifact not found: {chunks_path}")

    samples: list[dict[str, float | int]] = []
    for _ in range(args.runs):
        overview, overview_ms, overview_bytes = timed(repository.list_chunks)
        if not overview["chunks"]:
            raise SystemExit("Book 1 overview returned no chunks")
        first_id = str(overview["chunks"][0]["chunk_id"])
        detail, detail_ms, detail_bytes = timed(lambda: repository.get_chunk(first_id))
        if detail is None:
            raise SystemExit(f"First listed chunk has no detail: {first_id}")
        samples.append(
            {
                "overview_ms": round(overview_ms, 3),
                "overview_json_bytes": overview_bytes,
                "detail_ms": round(detail_ms, 3),
                "detail_json_bytes": detail_bytes,
            }
        )

    cache_records, cache_errors = repository._records_by_chunk()
    medians = {
        key: round(statistics.median(sample[key] for sample in samples), 3)
        for key in samples[0]
    }
    print(
        json.dumps(
            {
                "sync": "disabled in memory; no Automerge connection or local sync writes",
                "project": config.project_id,
                "book": 1,
                "catalog_ms": round(catalog_ms, 3),
                "catalog_json_bytes": catalog_bytes,
                "chunk_count": len(overview["chunks"]),
                "chunk_artifact_bytes": chunks_path.stat().st_size,
                "stage_cache_records_read": sum(len(records) for records in cache_records.values()),
                "stage_cache_errors": len(cache_errors),
                "first_chunk_id": first_id,
                "runs": samples,
                "median": medians,
                "initial_catalog_overview_detail_median_ms": round(
                    catalog_ms + medians["overview_ms"] + medians["detail_ms"], 3
                ),
            },
            indent=2,
            ensure_ascii=False,
        )
    )


if __name__ == "__main__":
    main()
