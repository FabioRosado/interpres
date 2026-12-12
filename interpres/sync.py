from __future__ import annotations

import json
import shutil
import subprocess
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from .cache import canonical_digest
from .config import PipelineConfig
from .editorial import EditorialRevisionError, EditorialRevisionStore
from .review_artifacts import (
    ReviewArtifactBundleStore,
    ReviewArtifactIntegrityError,
)


class SyncIntegrityError(EditorialRevisionError):
    """Raised when synchronized state violates append-only identity guarantees."""


@dataclass
class AutomergeProjectSync:
    """Bounded, offline-safe bridge to the local Automerge repository runtime."""

    project_id: str
    storage_dir: Path
    blob_storage_dir: Path | None = None
    websocket_url: str | None = None
    blob_url: str | None = None
    timeout_ms: int = 750
    node_executable: str = "node"
    project_manifest: dict[str, Any] | None = None
    runtime_path: Path = field(
        default_factory=lambda: Path(__file__).with_name("sync_runtime") / "sync.mjs"
    )
    last_status: dict[str, Any] = field(default_factory=dict, init=False)

    @classmethod
    def from_config(cls, config: PipelineConfig) -> AutomergeProjectSync | None:
        settings = config.sync
        if not settings["enabled"]:
            return None
        storage = Path(str(settings["storage_path"]))
        if not storage.is_absolute():
            storage = config.root / storage
        blob_storage = Path(str(settings["blob_storage_path"]))
        if not blob_storage.is_absolute():
            blob_storage = config.root / blob_storage
        return cls(
            project_id=config.project_id,
            storage_dir=storage,
            blob_storage_dir=blob_storage,
            websocket_url=settings.get("websocket_url"),
            blob_url=settings.get("blob_url"),
            timeout_ms=int(float(settings.get("connect_timeout_seconds", 0.75)) * 1000),
            node_executable=str(settings.get("node_executable") or "node"),
            project_manifest={
                "project": config.project,
                "pipeline": {
                    "version": config.pipeline_version,
                    "schema_version": config.schema_version,
                    "prompt_version": config.prompt_version,
                },
                "source": {
                    "format": config.source_format,
                    "metadata": config.section("source").get("metadata", {}),
                },
            },
        )

    @staticmethod
    def _record(revision: dict[str, Any]) -> dict[str, str]:
        canonical = json.dumps(
            revision,
            ensure_ascii=False,
            sort_keys=True,
            separators=(",", ":"),
        )
        return {
            "revision_id": str(revision.get("revision_id") or ""),
            "content_digest": canonical_digest(revision),
            "canonical_json": canonical,
        }

    def _run(
        self,
        revisions: list[dict[str, Any]],
        *,
        incoming_documents: list[str] | None = None,
        use_network: bool = True,
        review_artifacts: list[dict[str, str]] | None = None,
        artifact_prefix: str | None = None,
    ) -> dict[str, Any]:
        executable = shutil.which(self.node_executable)
        if not executable:
            raise RuntimeError(
                f"Node.js executable {self.node_executable!r} was not found; "
                "Automerge sync is unavailable"
            )
        if not self.runtime_path.is_file():
            raise RuntimeError(f"Automerge runtime is missing: {self.runtime_path}")
        payload = {
            "project_id": self.project_id,
            "storage_dir": str(self.storage_dir),
            "timeout_ms": self.timeout_ms,
            "websocket_url": self.websocket_url if use_network else None,
            "blob_url": self.blob_url if use_network else None,
            "blob_storage_dir": (
                str(self.blob_storage_dir) if self.blob_storage_dir is not None else None
            ),
            "review_artifacts": review_artifacts or [],
            "artifact_prefix": artifact_prefix,
            "revisions": [self._record(item) for item in revisions],
            "incoming_documents": incoming_documents or [],
            "project_manifest": (
                {
                    "content_digest": canonical_digest(self.project_manifest),
                    "canonical_json": json.dumps(
                        self.project_manifest,
                        ensure_ascii=False,
                        sort_keys=True,
                        separators=(",", ":"),
                    ),
                }
                if self.project_manifest is not None
                else None
            ),
        }
        completed = subprocess.run(
            [executable, str(self.runtime_path)],
            input=json.dumps(payload, ensure_ascii=False),
            text=True,
            capture_output=True,
            timeout=max(10.0, self.timeout_ms / 1000 + 8.0),
            check=False,
        )
        if completed.returncode:
            message = completed.stderr.strip() or "Automerge runtime failed"
            raise RuntimeError(message)
        result = json.loads(completed.stdout)
        if result.get("project_id") != self.project_id:
            raise SyncIntegrityError("Synchronized Automerge document has the wrong project ID")
        if int(result.get("schema_version", 0)) != 1:
            raise SyncIntegrityError("Unsupported Interpres Automerge document schema")
        return result

    @staticmethod
    def _decode_records(raw_records: Any) -> list[dict[str, Any]]:
        if not isinstance(raw_records, list):
            raise SyncIntegrityError("Automerge revision registry is malformed")
        revisions: list[dict[str, Any]] = []
        by_id: dict[str, str] = {}
        for raw in raw_records:
            if not isinstance(raw, str):
                raise SyncIntegrityError("Automerge revision record must be canonical JSON")
            try:
                revision = json.loads(raw)
            except json.JSONDecodeError as exc:
                raise SyncIntegrityError("Automerge revision record contains invalid JSON") from exc
            if not isinstance(revision, dict):
                raise SyncIntegrityError("Automerge revision record must decode to an object")
            revision_id = str(revision.get("revision_id") or "")
            digest = canonical_digest(revision)
            existing = by_id.get(revision_id)
            if existing is not None and existing != digest:
                raise SyncIntegrityError(
                    f"Editorial revision {revision_id!r} has conflicting synchronized content"
                )
            by_id[revision_id] = digest
            revisions.append(revision)
        return revisions

    def sync_once(
        self,
        store: EditorialRevisionStore,
        *,
        config: PipelineConfig | None = None,
        book: int = 1,
        profile: str = "production",
    ) -> dict[str, Any]:
        """Exchange current state and materialize remote revisions into local files.

        Ordinary connectivity/runtime failures are reported in ``last_status`` and do
        not prevent local reads or writes. Integrity failures are raised explicitly.
        """

        try:
            bundle_store = None
            review_artifacts: list[dict[str, str]] = []
            artifact_prefix = None
            if config is not None and self.blob_storage_dir is not None:
                bundle_store = ReviewArtifactBundleStore(config, self.blob_storage_dir)
                review_artifacts = bundle_store.collect(book=book, profile=profile)
                artifact_prefix = bundle_store.artifact_prefix(book, profile)
            result = self._run(
                store.all_revisions(),
                review_artifacts=review_artifacts,
                artifact_prefix=artifact_prefix,
            )
            revisions = self._decode_records(result.get("revision_records"))
            imported = store.import_revisions(revisions)
            materialized: dict[str, int] = {}
            if bundle_store is not None:
                available = result.get("available_artifacts", [])
                if not isinstance(available, list):
                    raise SyncIntegrityError("Automerge artifact registry is malformed")
                materialized = bundle_store.materialize(
                    available,
                    book=book,
                    profile=profile,
                )
            self.last_status = {
                "enabled": True,
                "online": bool(result.get("network_connected")),
                "document_url": result.get("document_url"),
                "heads": result.get("heads", []),
                "published_review_bundles": len(review_artifacts),
                "artifact_errors": result.get("artifact_errors", []),
                **imported,
                **materialized,
            }
        except SyncIntegrityError:
            raise
        except ReviewArtifactIntegrityError as exc:
            raise SyncIntegrityError(str(exc)) from exc
        except EditorialRevisionError as exc:
            raise SyncIntegrityError(str(exc)) from exc
        except (OSError, RuntimeError, subprocess.SubprocessError, json.JSONDecodeError) as exc:
            self.last_status = {
                "enabled": True,
                "online": False,
                "error": str(exc),
            }
        return dict(self.last_status)

    def export_document(self, store: EditorialRevisionStore) -> str:
        return str(self._run(store.all_revisions(), use_network=False)["document"])

    def merge_document(
        self, store: EditorialRevisionStore, document: str
    ) -> dict[str, Any]:
        result = self._run(
            store.all_revisions(),
            incoming_documents=[document],
            use_network=False,
        )
        revisions = self._decode_records(result.get("revision_records"))
        try:
            imported = store.import_revisions(revisions)
        except EditorialRevisionError as exc:
            raise SyncIntegrityError(str(exc)) from exc
        return {**result, **imported}
