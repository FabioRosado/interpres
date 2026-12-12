from __future__ import annotations

import copy
import json
import os
import shutil
import socket
import subprocess
import tempfile
import time
import unittest
from pathlib import Path

from interpres.cache import StageCache
from interpres.config import PipelineConfig, load_config
from interpres.editorial import (
    EditorialRevisionError,
    EditorialRevisionStore,
    text_digest,
)
from interpres.review import ReviewRepository
from interpres.sync import AutomergeProjectSync, SyncIntegrityError
from tests.test_review import fixture_audit

RUNTIME = Path(__file__).parents[1] / "interpres" / "sync_runtime" / "sync.mjs"
NODE_MODULES = RUNTIME.parent / "node_modules"


@unittest.skipUnless(
    shutil.which("node") and NODE_MODULES.is_dir(),
    "Automerge runtime requires Node and npm install in interpres/sync_runtime",
)
class AutomergeProjectSyncTest(unittest.TestCase):
    project_id = "interpres-sync-test"

    @staticmethod
    def machine() -> dict:
        final = "My heart grew hot. He did not come."
        return {
            "final_status": "corrected",
            "final_draft": final,
            "final_draft_digest": text_digest(final),
            "pipeline_version": "fixture",
            "prompt_version": "fixture-prompt",
            "source_fingerprint": "fixture-source",
        }

    def save(
        self,
        store: EditorialRevisionStore,
        chunk_id: str,
        *,
        parent_ids: list[str] | None = None,
        translation: str | None = None,
    ) -> dict:
        parents = parent_ids or []
        return store.save(
            book=1,
            chunk_id=chunk_id,
            payload={
                "state": "approved",
                "translation": translation or f"Reviewed {chunk_id}",
                "base_revision_id": parents[0] if len(parents) == 1 else None,
                "parent_revision_ids": parents,
                "machine_final_digest": self.machine()["final_draft_digest"],
                "issue_resolutions": [],
            },
            machine=self.machine(),
            issues=[],
        )

    def device(self, root: Path, name: str) -> tuple[EditorialRevisionStore, AutomergeProjectSync]:
        store = EditorialRevisionStore(root / name / "editorial")
        sync = AutomergeProjectSync(
            project_id=self.project_id,
            storage_dir=root / name / "automerge",
            timeout_ms=75,
        )
        return store, sync

    @staticmethod
    def converge(
        store_a: EditorialRevisionStore,
        sync_a: AutomergeProjectSync,
        store_b: EditorialRevisionStore,
        sync_b: AutomergeProjectSync,
    ) -> None:
        sync_b.merge_document(store_b, sync_a.export_document(store_a))
        sync_a.merge_document(store_a, sync_b.export_document(store_b))
        sync_b.merge_document(store_b, sync_a.export_document(store_a))

    def config_with_chunks(self, root: Path, editorial_root: Path) -> PipelineConfig:
        base = load_config()
        data = copy.deepcopy(base.data)
        data["project"] = {"id": self.project_id, "title": "Sync fixture"}
        data["paths"]["artifacts"] = str(root / "artifacts")
        data["paths"]["cache"] = str(root / "cache")
        data["paths"]["editorial_reviews"] = str(editorial_root)
        data["sync"] = {"enabled": False, "transport": "automerge"}
        config = PipelineConfig(path=root / "pipeline.yaml", root=root, data=data)

        chunks = []
        cache = StageCache(config.path_value("cache"))
        for number in range(1, 6):
            chunk_id = f"book01-chunk-{number}"
            audit = copy.deepcopy(fixture_audit("corrected"))
            audit["chunk_id"] = chunk_id
            chunk = {
                "chunk_id": chunk_id,
                "book": 1,
                "source": audit["source"],
                "source_units": audit["source_units"],
                "page_markers": audit["page_markers"],
                "target_latin": audit["target_latin"],
                "context_before": audit["context_before"],
                "context_after": audit["context_after"],
                "source_spans": audit["source_spans"],
                "annotations": audit["annotations"],
                "source_fingerprint": "fixture-source",
            }
            chunks.append(chunk)
            for stage_record in audit["stages"].values():
                stage_record["chunk_id"] = chunk_id
                cache.save(stage_record)
        chunks_path = config.path_value("artifacts") / "book01" / "chunks.jsonl"
        chunks_path.parent.mkdir(parents=True, exist_ok=True)
        chunks_path.write_text(
            "".join(json.dumps(item) + "\n" for item in chunks),
            encoding="utf-8",
        )
        return config

    def test_bidirectional_convergence_and_continue(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            store_a, sync_a = self.device(root, "device-a")
            store_b, sync_b = self.device(root, "device-b")
            for number in range(1, 4):
                self.save(store_a, f"book01-chunk-{number}")

            self.converge(store_a, sync_a, store_b, sync_b)
            config_b = self.config_with_chunks(root / "review-b", store_b.root)
            self.assertEqual(
                ReviewRepository(config_b).next_reviewable_chunk()["next_chunk_id"],
                "book01-chunk-4",
            )

            self.save(store_b, "book01-chunk-4")
            self.converge(store_a, sync_a, store_b, sync_b)
            config_a = self.config_with_chunks(root / "review-a", store_a.root)
            self.assertEqual(
                ReviewRepository(config_a).next_reviewable_chunk()["next_chunk_id"],
                "book01-chunk-5",
            )

    def test_offline_concurrent_heads_survive_and_reconcile(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            store_a, sync_a = self.device(root, "device-a")
            store_b, sync_b = self.device(root, "device-b")
            base = self.save(store_a, "book01-chunk-1")
            self.converge(store_a, sync_a, store_b, sync_b)

            a2 = self.save(
                store_a,
                "book01-chunk-1",
                parent_ids=[base["revision_id"]],
                translation="Offline edit A",
            )
            b2 = self.save(
                store_b,
                "book01-chunk-1",
                parent_ids=[base["revision_id"]],
                translation="Offline edit B",
            )
            self.converge(store_a, sync_a, store_b, sync_b)

            for store in (store_a, store_b):
                state = store.state(
                    1,
                    "book01-chunk-1",
                    machine_final_digest=self.machine()["final_draft_digest"],
                )
                self.assertTrue(state["has_conflict"])
                self.assertEqual(
                    set(state["head_revision_ids"]),
                    {a2["revision_id"], b2["revision_id"]},
                )
                self.assertIsNone(state["latest"])

            resolution = self.save(
                store_a,
                "book01-chunk-1",
                parent_ids=[a2["revision_id"], b2["revision_id"]],
                translation="Human reconciliation",
            )
            self.converge(store_a, sync_a, store_b, sync_b)
            for store in (store_a, store_b):
                state = store.state(
                    1,
                    "book01-chunk-1",
                    machine_final_digest=self.machine()["final_draft_digest"],
                )
                self.assertFalse(state["has_conflict"])
                self.assertEqual(state["head_revision_ids"], [resolution["revision_id"]])

    def test_unavailable_server_does_not_block_local_editing(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            store, sync = self.device(root, "offline-device")
            sync.websocket_url = "ws://127.0.0.1:1"
            revision = self.save(store, "book01-chunk-1")
            status = sync.sync_once(store)
            self.assertFalse(status["online"])
            self.assertEqual(
                store.latest(1, "book01-chunk-1")["revision_id"],
                revision["revision_id"],
            )
            self.assertTrue(any(sync.storage_dir.rglob("*")))

    def test_websocket_server_transfers_state_between_local_repositories(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            with socket.socket() as probe:
                probe.bind(("127.0.0.1", 0))
                port = probe.getsockname()[1]
            environment = {
                **os.environ,
                "PORT": str(port),
                "DATA_DIR": str(root / "server"),
            }
            process = subprocess.Popen(
                [shutil.which("node") or "node", str(RUNTIME.with_name("server.mjs"))],
                cwd=RUNTIME.parent,
                env=environment,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
            )
            try:
                deadline = time.monotonic() + 8
                while time.monotonic() < deadline:
                    try:
                        with socket.create_connection(("127.0.0.1", port), timeout=0.1):
                            break
                    except OSError:
                        time.sleep(0.05)
                else:
                    self.fail("Local Automerge WebSocket server did not start")

                store_a, sync_a = self.device(root, "device-a")
                store_b, sync_b = self.device(root, "device-b")
                sync_a.websocket_url = f"ws://127.0.0.1:{port}"
                sync_b.websocket_url = f"ws://127.0.0.1:{port}"
                sync_a.timeout_ms = 600
                sync_b.timeout_ms = 600
                sync_a.blob_storage_dir = root / "device-a" / "review-blobs"
                sync_b.blob_storage_dir = root / "device-b" / "review-blobs"
                revision = self.save(store_a, "book01-chunk-1")

                config_a = self.config_with_chunks(root / "review-a", store_a.root)
                cache_a = StageCache(config_a.path_value("cache"))
                superseded = copy.deepcopy(
                    next(
                        record
                        for record in cache_a.inspect(chunk_id="book01-chunk-1")
                        if record["stage"] == "witness_a"
                    )
                )
                superseded["raw_response"] = "SUPERSEDED-ATTEMPT-MUST-STAY-LOCAL"
                superseded["finished_at"] = "2020-01-01T00:00:00Z"
                cache_a.save(superseded)
                unrelated = copy.deepcopy(superseded)
                unrelated["chunk_id"] = "unrelated-cache-only-chunk"
                unrelated["cache_key"] = "unrelated-cache-key"
                unrelated["raw_response"] = "UNRELATED-CACHE-MUST-STAY-LOCAL"
                cache_a.save(unrelated)

                config_b = self.config_with_chunks(root / "review-b", store_b.root)
                shutil.rmtree(config_b.path_value("artifacts"))
                shutil.rmtree(config_b.path_value("cache"))

                status_a = sync_a.sync_once(store_a, config=config_a)
                status_b = sync_b.sync_once(store_b, config=config_b)
                self.assertTrue(status_a["online"])
                self.assertTrue(status_b["online"])
                self.assertEqual(status_a["published_review_bundles"], 5)
                self.assertEqual(status_b["imported_review_chunks"], 5)
                self.assertGreater(status_b["imported_stage_records"], 0)
                self.assertEqual(status_a["artifact_errors"], [])
                self.assertEqual(status_b["artifact_errors"], [])
                self.assertEqual(
                    store_b.latest(1, "book01-chunk-1")["revision_id"],
                    revision["revision_id"],
                )
                view = ReviewRepository(config_b).get_chunk("book01-chunk-1")
                self.assertEqual(
                    view["machine"]["final_draft"],
                    self.machine()["final_draft"],
                )
                received_cache = json.dumps(
                    StageCache(config_b.path_value("cache")).inspect(include_attempts=True)
                )
                self.assertNotIn("SUPERSEDED-ATTEMPT-MUST-STAY-LOCAL", received_cache)
                self.assertNotIn("UNRELATED-CACHE-MUST-STAY-LOCAL", received_cache)
            finally:
                process.terminate()
                try:
                    process.wait(timeout=5)
                except subprocess.TimeoutExpired:
                    process.kill()
                    process.wait(timeout=5)

    def test_same_revision_id_with_different_content_is_integrity_error(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            store_a, sync_a = self.device(root, "device-a")
            store_b, sync_b = self.device(root, "device-b")
            original = self.save(store_a, "book01-chunk-1")
            altered = copy.deepcopy(original)
            altered["editorial"]["translation"] = "Tampered content"
            altered["editorial"]["translation_digest"] = text_digest("Tampered content")
            tampered_document = sync_b._run([altered], use_network=False)["document"]

            with self.assertRaises(SyncIntegrityError):
                sync_a.merge_document(store_a, tampered_document)
            self.assertEqual(store_a.latest(1, "book01-chunk-1"), original)

            with self.assertRaises(EditorialRevisionError):
                store_a.import_revisions([altered])
