"""Run one blind local verifier probe and append its raw response and telemetry.

Example: .venv/bin/python projects/cassian-institutes/benchmark/probe_verifier.py \
    --chapter 18 --model qwen3:14b --draft original_final
"""

from __future__ import annotations

import argparse
import json
import re
import sys
import time
from dataclasses import replace
from pathlib import Path

ROOT = Path(__file__).resolve().parents[3]
HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(ROOT))

from interpres.cache import canonical_digest
from interpres.config import load_config
from interpres.providers import ModelProvider
from interpres.schemas import parse_json_response
from interpres.semantic_review import VERIFICATION_SCHEMA, validate_verification, verification_prompt
from interpres.source import load_chunks, split_sentences


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--chapter", type=int, required=True)
    parser.add_argument("--model", required=True)
    parser.add_argument("--thinking", action="store_true")
    parser.add_argument("--draft", choices=["original_final", "context_a"], default="original_final")
    parser.add_argument("--sentence", type=int, help="1-based aligned sentence probe")
    args = parser.parse_args()
    if args.chapter not in range(1, 24):
        parser.error("chapter must be 1–23")

    config = load_config(ROOT / "projects/cassian-institutes/pipeline.yaml")
    chunk = load_chunks(config, 6)[args.chapter - 1]
    source = HERE / ("original-pipeline-output.jsonl" if args.draft == "original_final" else "context-witness-a.jsonl")
    rows = {item["chapter"]: item for item in map(json.loads, source.read_text().splitlines())}
    english = rows[args.chapter]["finalize"]["output"] if args.draft == "original_final" else rows[args.chapter]["translation"]
    if args.sentence:
        latin_sentences = [item[2] for item in split_sentences(chunk["target_latin"])]
        english_sentences = re.split(r"(?<=[.!?])\s+(?=[A-Z])", english.strip())
        if len(latin_sentences) != len(english_sentences):
            parser.error(f"sentence alignment unavailable: {len(latin_sentences)} Latin, {len(english_sentences)} English")
        index = args.sentence - 1
        if index not in range(len(latin_sentences)):
            parser.error("sentence number out of range")
        chunk = {**chunk, "target_latin": latin_sentences[index], "source_text": latin_sentences[index],
                 "context_before": latin_sentences[index - 1] if index else "",
                 "context_after": latin_sentences[index + 1] if index + 1 < len(latin_sentences) else ""}
        english = english_sentences[index]
    spec = replace(config.model("semantic_verifier"), model=args.model, thinking=args.thinking)
    prompt = verification_prompt(chunk, english)
    started = time.perf_counter()
    result = {
        "chapter": args.chapter,
        "draft": args.draft,
        "sentence": args.sentence,
        "source_fingerprint": chunk["source_fingerprint"],
        "english_digest": canonical_digest(english),
        "prompt_digest": canonical_digest(prompt),
        "model": spec.cache_identity(),
    }
    try:
        response = ModelProvider(config).chat(
            spec, prompt, json_mode=True, response_schema=VERIFICATION_SCHEMA
        )
        result.update({"raw_response": response.content, "provider_attempts": response.attempts})
        try:
            result["validated"] = validate_verification(
                parse_json_response(response.content), chunk["target_latin"], english
            )
            result["status"] = "valid_output"
        except (ValueError, TypeError) as exc:
            result["status"] = "invalid_output"
            result["error"] = f"{type(exc).__name__}: {exc}"
    except Exception as exc:
        result["status"] = "provider_failure"
        result["error"] = f"{type(exc).__name__}: {exc}"
    result["elapsed_seconds"] = round(time.perf_counter() - started, 3)
    with (HERE / "verifier-probes.jsonl").open("a", encoding="utf-8") as handle:
        handle.write(json.dumps(result, ensure_ascii=False) + "\n")
    print(json.dumps({key: result.get(key) for key in (
        "chapter", "draft", "model", "status", "error", "elapsed_seconds",
    )}, ensure_ascii=False))


if __name__ == "__main__":
    main()
