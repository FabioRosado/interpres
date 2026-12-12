from __future__ import annotations

import json
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from .cache import StageCache, canonical_digest
from .config import PipelineConfig
from .pipeline import active_dependency_lineage

BUNDLE_SCHEMA_VERSION = 1


class ReviewArtifactIntegrityError(ValueError):
    """Raised when immutable review artifacts disagree at the same identity."""


def _canonical_bytes(value: Any) -> bytes:
    return json.dumps(
        value,
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
    ).encode("utf-8")


@dataclass
class ReviewArtifactBundleStore:
    """Publish and materialize the narrow immutable state needed by the reviewer."""

    config: PipelineConfig
    root: Path

    def _blob_path(self, digest: str) -> Path:
        return self.root / digest[:2] / f"{digest}.json"

    @staticmethod
    def artifact_prefix(book: int, profile: str) -> str:
        return f"review-bundle:book{book:02d}:{profile}:"

    def _read_chunks(self, book: int) -> list[dict[str, Any]]:
        path = self.config.path_value("artifacts") / f"book{book:02d}" / "chunks.jsonl"
        if not path.exists():
            return []
        chunks: list[dict[str, Any]] = []
        seen: dict[str, str] = {}
        with path.open("r", encoding="utf-8") as handle:
            for line_number, line in enumerate(handle, 1):
                if not line.strip():
                    continue
                try:
                    chunk = json.loads(line)
                except json.JSONDecodeError as exc:
                    raise ReviewArtifactIntegrityError(
                        f"Invalid chunk artifact at {path}:{line_number}"
                    ) from exc
                if not isinstance(chunk, dict) or not isinstance(chunk.get("chunk_id"), str):
                    raise ReviewArtifactIntegrityError(
                        f"Invalid chunk artifact at {path}:{line_number}"
                    )
                chunk_id = chunk["chunk_id"]
                digest = canonical_digest(chunk)
                if chunk_id in seen and seen[chunk_id] != digest:
                    raise ReviewArtifactIntegrityError(
                        f"Chunk {chunk_id!r} has conflicting local artifact content"
                    )
                seen[chunk_id] = digest
                chunks.append(chunk)
        return chunks

    @staticmethod
    def _belongs_to_source(record: dict[str, Any], fingerprint: Any) -> bool:
        material = record.get("cache_material")
        record_fingerprint = (
            material.get("source_fingerprint") if isinstance(material, dict) else None
        )
        return not (
            fingerprint
            and record_fingerprint
            and record_fingerprint != fingerprint
        )

    def collect(self, *, book: int, profile: str) -> list[dict[str, str]]:
        """Create immutable blobs for locally available review-ready chunks."""

        cache = StageCache(self.config.path_value("cache"))
        records_by_chunk: dict[str, list[dict[str, Any]]] = {}
        for record in cache.inspect(include_attempts=True):
            if record.get("status") == "cache_read_error":
                continue
            chunk_id = record.get("chunk_id")
            if isinstance(chunk_id, str):
                records_by_chunk.setdefault(chunk_id, []).append(record)

        descriptors: list[dict[str, str]] = []
        for chunk_position, chunk in enumerate(self._read_chunks(book)):
            chunk_id = chunk["chunk_id"]
            fingerprint = chunk.get("source_fingerprint")
            selected = [
                record
                for record in records_by_chunk.get(chunk_id, [])
                if self._belongs_to_source(record, fingerprint)
                and (
                    record.get("execution_profile", "production") == profile
                    or (
                        profile == "smoke"
                        and record.get("stage") == "morphology"
                        and not record.get("model")
                    )
                )
            ]
            active, missing, _lineage = active_dependency_lineage(selected)
            final_record = active.get("finalize")
            final_output = (
                final_record.get("output") if isinstance(final_record, dict) else None
            )
            if (
                missing
                or not isinstance(final_record, dict)
                or final_record.get("status") != "complete"
                or not isinstance(final_output, dict)
                or not isinstance(final_output.get("final_draft"), str)
                or not final_output["final_draft"].strip()
            ):
                continue

            stage_records = []
            for stage in sorted(active):
                record = dict(active[stage])
                # These fields are local inspection annotations, not pipeline state.
                record.pop("archived_attempt_path", None)
                record.pop("path", None)
                stage_records.append(record)
            bundle = {
                "bundle_schema_version": BUNDLE_SCHEMA_VERSION,
                "project_id": self.config.project_id,
                "book": book,
                "profile": profile,
                "chunk_position": chunk_position,
                "chunk": chunk,
                "stage_records": stage_records,
            }
            payload = _canonical_bytes(bundle)
            digest = canonical_digest(bundle)
            path = self._blob_path(digest)
            path.parent.mkdir(parents=True, exist_ok=True)
            if path.exists():
                if path.read_bytes() != payload:
                    raise ReviewArtifactIntegrityError(
                        f"Review artifact blob {digest} has conflicting local content"
                    )
            else:
                temporary = path.with_suffix(".json.tmp")
                temporary.write_bytes(payload)
                temporary.replace(path)
            descriptors.append(
                {
                    "key": f"{self.artifact_prefix(book, profile)}{chunk_id}:{digest}",
                    "digest": digest,
                    "path": str(path),
                }
            )
        return descriptors

    def materialize(
        self,
        artifacts: list[dict[str, Any]],
        *,
        book: int,
        profile: str,
    ) -> dict[str, int]:
        """Import verified bundle blobs into the normal artifacts and stage cache."""

        bundles_by_chunk: dict[str, tuple[str, dict[str, Any], bool]] = {}
        expected_prefix = self.artifact_prefix(book, profile)
        for descriptor in artifacts:
            if not isinstance(descriptor, dict):
                continue
            is_local = descriptor.get("local") is True
            key = str(descriptor.get("key") or "")
            digest = str(descriptor.get("digest") or "")
            path = Path(str(descriptor.get("path") or ""))
            if not key.startswith(expected_prefix) or len(digest) != 64 or not path.is_file():
                continue
            try:
                bundle = json.loads(path.read_text(encoding="utf-8"))
            except (OSError, json.JSONDecodeError) as exc:
                raise ReviewArtifactIntegrityError(
                    f"Review artifact blob {digest} is unreadable"
                ) from exc
            if not isinstance(bundle, dict) or canonical_digest(bundle) != digest:
                raise ReviewArtifactIntegrityError(
                    f"Review artifact blob {digest} failed its content digest"
                )
            chunk = bundle.get("chunk")
            if (
                bundle.get("bundle_schema_version") != BUNDLE_SCHEMA_VERSION
                or bundle.get("project_id") != self.config.project_id
                or bundle.get("book") != book
                or bundle.get("profile") != profile
                or not isinstance(bundle.get("chunk_position"), int)
                or bundle["chunk_position"] < 0
                or not isinstance(chunk, dict)
                or not isinstance(chunk.get("chunk_id"), str)
                or key != f"{expected_prefix}{chunk['chunk_id']}:{digest}"
                or not isinstance(bundle.get("stage_records"), list)
            ):
                raise ReviewArtifactIntegrityError(
                    f"Review artifact blob {digest} has invalid bundle metadata"
                )
            finalize = next(
                (
                    record
                    for record in bundle["stage_records"]
                    if isinstance(record, dict) and record.get("stage") == "finalize"
                ),
                {},
            )
            order = (str(finalize.get("finished_at") or ""), digest)
            existing_bundle = bundles_by_chunk.get(chunk["chunk_id"])
            if existing_bundle is None or order > (
                str(
                    next(
                        (
                            record
                            for record in existing_bundle[1]["stage_records"]
                            if isinstance(record, dict)
                            and record.get("stage") == "finalize"
                        ),
                        {},
                    ).get("finished_at")
                    or ""
                ),
                existing_bundle[0],
            ):
                bundles_by_chunk[chunk["chunk_id"]] = (digest, bundle, is_local)

        bundles = [(item[1], item[2]) for item in bundles_by_chunk.values()]

        chunks_path = self.config.path_value("artifacts") / f"book{book:02d}" / "chunks.jsonl"
        local_chunks = self._read_chunks(book)
        local_by_id = {item["chunk_id"]: canonical_digest(item) for item in local_chunks}
        imported_chunks = 0
        imported_records = 0
        cache = StageCache(self.config.path_value("cache"))

        for bundle, is_local in sorted(
            bundles, key=lambda item: item[0]["chunk_position"]
        ):
            if is_local:
                continue
            chunk = bundle["chunk"]
            chunk_id = chunk["chunk_id"]
            chunk_digest = canonical_digest(chunk)
            if chunk_id in local_by_id and local_by_id[chunk_id] != chunk_digest:
                raise ReviewArtifactIntegrityError(
                    f"Chunk {chunk_id!r} conflicts with synchronized immutable content"
                )
            if chunk_id not in local_by_id:
                local_chunks.append(chunk)
                local_by_id[chunk_id] = chunk_digest
                imported_chunks += 1

            for record in bundle["stage_records"]:
                if (
                    not isinstance(record, dict)
                    or record.get("chunk_id") != chunk_id
                    or not isinstance(record.get("stage"), str)
                    or not isinstance(record.get("cache_key"), str)
                ):
                    raise ReviewArtifactIntegrityError(
                        f"Review artifact for {chunk_id!r} contains an invalid stage record"
                    )
                existing = cache.load(record["stage"], chunk_id, record["cache_key"])
                if existing is not None:
                    if canonical_digest(existing) == canonical_digest(record):
                        continue
                    existing_time = str(existing.get("finished_at") or "")
                    incoming_time = str(record.get("finished_at") or "")
                    if existing_time == incoming_time:
                        raise ReviewArtifactIntegrityError(
                            f"Stage record {record['stage']}:{record['cache_key']} conflicts "
                            "with synchronized immutable content"
                        )
                    if existing_time > incoming_time:
                        continue
                    cache.save(record, preserve_existing=True)
                    imported_records += 1
                    continue
                cache.save(record, preserve_existing=False)
                imported_records += 1

        if imported_chunks:
            positions = {
                bundle["chunk"]["chunk_id"]: bundle["chunk_position"]
                for bundle, _is_local in bundles
            }
            original_positions = {
                chunk["chunk_id"]: index for index, chunk in enumerate(local_chunks)
            }
            local_chunks.sort(
                key=lambda chunk: (
                    positions.get(chunk["chunk_id"], len(local_chunks)),
                    original_positions[chunk["chunk_id"]],
                )
            )
            chunks_path.parent.mkdir(parents=True, exist_ok=True)
            temporary = chunks_path.with_suffix(".jsonl.tmp")
            temporary.write_text(
                "".join(
                    json.dumps(item, ensure_ascii=False, separators=(",", ":")) + "\n"
                    for item in local_chunks
                ),
                encoding="utf-8",
            )
            temporary.replace(chunks_path)
        return {
            "imported_review_chunks": imported_chunks,
            "imported_stage_records": imported_records,
            "available_review_bundles": len(bundles),
        }
