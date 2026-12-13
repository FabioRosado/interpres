from __future__ import annotations

import copy
import tempfile
import unittest
from pathlib import Path

from interpres.config import PipelineConfig, load_config
from interpres.editorial import (
    EditorialMemoryIndex,
    EditorialRevisionConflict,
    EditorialRevisionError,
    EditorialRevisionStore,
    text_digest,
)
from interpres.pipeline import EvidenceFirstPipeline
from interpres.prompts import (
    budgeted_adjudicator_prompt,
    prosecutor_prompt,
)
from interpres.schemas import adjudication_schema
from tests.test_pipeline import FakeLexicon, FakeProvider


def pipeline_chunk() -> dict:
    return {
        "chunk_id": "book01-test",
        "id": "book01-test",
        "book": 1,
        "target_latin": "non venit",
        "context_before": "",
        "context_after": "",
        "source_fingerprint": "abc",
        "source": {"pages": ["0001A"], "source_unit_ids": ["u1"]},
        "source_spans": [
            {
                "role": "target",
                "source_unit_id": "u1",
                "page": "0001A",
                "clean_start": 0,
                "clean_end": 9,
            }
        ],
        "page_markers": [{"page": "0001A", "raw": "[page 0001A]"}],
        "source_units": [{"source_unit_id": "u1", "text": "non venit"}],
        "annotations": [],
    }


class EditorialRevisionStoreTest(unittest.TestCase):
    @staticmethod
    def machine() -> dict:
        final = "He did not come."
        return {
            "final_status": "accepted",
            "final_draft": final,
            "final_draft_digest": text_digest(final),
            "pipeline_version": "fixture",
            "prompt_version": "fixture-prompt",
            "source_fingerprint": "fixture-source",
        }

    @staticmethod
    def issues() -> list[dict]:
        return [
            {
                "issue_id": "prosecutor:negation-1",
                "origin": "prosecutor",
                "type": "negation",
                "latin": "non venit",
                "source_unit_ids": ["u1"],
            }
        ]

    def payload(self, *, state: str, base_revision_id=None, reusable=False) -> dict:
        return {
            "state": state,
            "translation": "He certainly did not come.",
            "base_revision_id": base_revision_id,
            "machine_final_digest": self.machine()["final_draft_digest"],
            "issue_resolutions": [
                {
                    "issue_id": "prosecutor:negation-1",
                    "outcome": "resolved",
                    "note": "Project rendering approved by the editor.",
                    "reusable": reusable,
                    "approved_english": "did not come" if reusable else "",
                }
            ],
        }

    def test_each_save_creates_a_new_file_and_never_rewrites_prior_revision(self):
        with tempfile.TemporaryDirectory() as directory:
            store = EditorialRevisionStore(Path(directory))
            first = store.save(
                book=1,
                chunk_id="book01-test",
                payload=self.payload(state="draft"),
                machine=self.machine(),
                issues=self.issues(),
            )
            paths = sorted(Path(directory).rglob("revision-*.json"))
            self.assertEqual(len(paths), 1)
            first_bytes = paths[0].read_bytes()
            second = store.save(
                book=1,
                chunk_id="book01-test",
                payload=self.payload(
                    state="approved", base_revision_id=first["revision_id"]
                ),
                machine=self.machine(),
                issues=self.issues(),
            )
            paths = sorted(Path(directory).rglob("revision-*.json"))
            self.assertEqual(len(paths), 2)
            self.assertEqual(paths[0].read_bytes(), first_bytes)
            self.assertNotEqual(first["revision_id"], second["revision_id"])
            self.assertEqual(second["revision_number"], 2)

    def test_stale_editorial_base_and_changed_machine_final_fail_closed(self):
        with tempfile.TemporaryDirectory() as directory:
            store = EditorialRevisionStore(Path(directory))
            first = store.save(
                book=1,
                chunk_id="book01-test",
                payload=self.payload(state="draft"),
                machine=self.machine(),
                issues=self.issues(),
            )
            with self.assertRaises(EditorialRevisionConflict):
                store.save(
                    book=1,
                    chunk_id="book01-test",
                    payload=self.payload(state="draft", base_revision_id=None),
                    machine=self.machine(),
                    issues=self.issues(),
                )
            changed = self.payload(
                state="draft", base_revision_id=first["revision_id"]
            )
            changed["machine_final_digest"] = "stale-machine"
            with self.assertRaises(EditorialRevisionConflict):
                store.save(
                    book=1,
                    chunk_id="book01-test",
                    payload=changed,
                    machine=self.machine(),
                    issues=self.issues(),
                )

    def test_issue_change_classification_persists_and_history_counts_mixed_edits(self):
        with tempfile.TemporaryDirectory() as directory:
            store = EditorialRevisionStore(Path(directory))
            payload = self.payload(state="draft")
            payload["issue_resolutions"][0]["change_classification"] = "both"
            payload["issue_resolutions"].append(
                {
                    "issue_id": "human_review:readability-1",
                    "outcome": "resolved",
                    "note": "Smooth the English without changing the Latin meaning.",
                    "reusable": False,
                    "approved_english": "",
                    "change_classification": "readability_improvement",
                }
            )
            issues = self.issues() + [
                {
                    "issue_id": "human_review:readability-1",
                    "origin": "human_review",
                    "type": "readability",
                    "latin": "non venit",
                    "source_unit_ids": ["u1"],
                }
            ]
            revision = store.save(
                book=1,
                chunk_id="book01-test",
                payload=payload,
                machine=self.machine(),
                issues=issues,
            )

            classifications = {
                item["issue_id"]: item["change_classification"]
                for item in revision["editorial"]["issue_resolutions"]
            }
            self.assertEqual(
                classifications,
                {
                    "prosecutor:negation-1": "both",
                    "human_review:readability-1": "readability_improvement",
                },
            )
            history = store.state(
                1,
                "book01-test",
                machine_final_digest=self.machine()["final_draft_digest"],
            )["history"][0]
            self.assertEqual(history["change_classification_counts"]["both"], 1)
            self.assertEqual(
                history["change_classification_counts"]["readability_improvement"],
                1,
            )
            self.assertEqual(history["change_classification_counts"]["unclassified"], 0)

    def test_missing_legacy_classification_is_unclassified_and_invalid_values_fail(self):
        with tempfile.TemporaryDirectory() as directory:
            store = EditorialRevisionStore(Path(directory))
            payload = self.payload(state="draft")
            revision = store.save(
                book=1,
                chunk_id="book01-test",
                payload=payload,
                machine=self.machine(),
                issues=self.issues(),
            )
            self.assertEqual(
                revision["editorial"]["issue_resolutions"][0]["change_classification"],
                "unclassified",
            )

            invalid_payload = self.payload(state="draft")
            invalid_payload["issue_resolutions"][0]["change_classification"] = [
                "translation_correction"
            ]
            with self.assertRaisesRegex(EditorialRevisionError, "Invalid change classification"):
                store.save(
                    book=1,
                    chunk_id="book01-invalid",
                    payload=invalid_payload,
                    machine=self.machine(),
                    issues=self.issues(),
                )

            non_edit_payload = self.payload(state="draft")
            non_edit_payload["issue_resolutions"][0]["outcome"] = "accepted_as_is"
            non_edit_payload["issue_resolutions"][0][
                "change_classification"
            ] = "translation_correction"
            with self.assertRaisesRegex(
                EditorialRevisionError, "Change classifications require a resolved issue"
            ):
                store.save(
                    book=1,
                    chunk_id="book01-non-edit-classification",
                    payload=non_edit_payload,
                    machine=self.machine(),
                    issues=self.issues(),
                )

            legacy_import = copy.deepcopy(revision)
            legacy_import["revision_id"] = "editorial-legacy-import"
            legacy_import["editorial"]["issue_resolutions"][0].pop(
                "change_classification"
            )
            target = EditorialRevisionStore(Path(directory) / "imported")
            imported = target.import_revisions([legacy_import])
            self.assertEqual(imported["imported"], 1)
            loaded = target.latest(1, "book01-test")
            self.assertNotIn(
                "change_classification",
                loaded["editorial"]["issue_resolutions"][0],
            )

            # Legacy imported records remain readable even if they contain a
            # classification on a non-edit outcome; history must not count it.
            mislabeled_legacy = copy.deepcopy(revision)
            mislabeled_legacy["revision_id"] = "editorial-legacy-non-edit"
            resolution = mislabeled_legacy["editorial"]["issue_resolutions"][0]
            resolution["outcome"] = "accepted_as_is"
            resolution["change_classification"] = "translation_correction"
            legacy_target = EditorialRevisionStore(Path(directory) / "legacy")
            self.assertEqual(legacy_target.import_revisions([mislabeled_legacy])["imported"], 1)
            history = legacy_target.state(
                1,
                "book01-test",
                machine_final_digest=self.machine()["final_draft_digest"],
            )["history"][0]
            self.assertEqual(history["change_classification_counts"]["unclassified"], 1)
            self.assertEqual(history["change_classification_counts"]["translation_correction"], 0)

    def test_import_rejects_invalid_classification_without_partial_import(self):
        with tempfile.TemporaryDirectory() as directory:
            source = EditorialRevisionStore(Path(directory) / "source")
            revision = source.save(
                book=1,
                chunk_id="book01-test",
                payload=self.payload(state="approved"),
                machine=self.machine(),
                issues=self.issues(),
            )
            valid = copy.deepcopy(revision)
            valid["revision_id"] = "editorial-valid-import"
            invalid = copy.deepcopy(revision)
            invalid["revision_id"] = "editorial-invalid-import"
            invalid["editorial"]["issue_resolutions"][0]["change_classification"] = "style_only"
            target = EditorialRevisionStore(Path(directory) / "target")
            with self.assertRaisesRegex(EditorialRevisionError, "Invalid change classification"):
                target.import_revisions([valid, invalid])
            self.assertEqual(target.all_revisions(), [])

    def test_legacy_non_edit_classification_is_cleared_on_resolved_save_and_reload(self):
        with tempfile.TemporaryDirectory() as directory:
            store = EditorialRevisionStore(Path(directory))
            original = store.save(
                book=1,
                chunk_id="book01-legacy-transition",
                payload=self.payload(state="draft"),
                machine=self.machine(),
                issues=self.issues(),
            )
            legacy = copy.deepcopy(original)
            legacy["revision_id"] = "editorial-legacy-transition"
            legacy["editorial"]["issue_resolutions"][0]["outcome"] = "accepted_as_is"
            legacy["editorial"]["issue_resolutions"][0][
                "change_classification"
            ] = "translation_correction"
            store = EditorialRevisionStore(Path(directory) / "legacy-import")
            store.import_revisions([legacy])

            latest = store.latest(1, "book01-legacy-transition")
            payload = self.payload(
                state="draft", base_revision_id=latest["revision_id"]
            )
            payload["issue_resolutions"][0]["change_classification"] = "unclassified"
            saved = store.save(
                book=1,
                chunk_id="book01-legacy-transition",
                payload=payload,
                machine=self.machine(),
                issues=self.issues(),
            )

            reloaded = store.latest(1, "book01-legacy-transition")
            resolution = reloaded["editorial"]["issue_resolutions"][0]
            self.assertEqual(resolution["outcome"], "resolved")
            self.assertEqual(resolution["change_classification"], "unclassified")
            self.assertEqual(saved["revision_id"], reloaded["revision_id"])

    def test_only_approved_opt_in_resolution_enters_editorial_memory(self):
        with tempfile.TemporaryDirectory() as directory:
            store = EditorialRevisionStore(Path(directory))
            draft = store.save(
                book=1,
                chunk_id="book01-test",
                payload=self.payload(state="draft", reusable=True),
                machine=self.machine(),
                issues=self.issues(),
            )
            memory = EditorialMemoryIndex(Path(directory))
            self.assertEqual(memory.match("Et non venit ad eos."), [])
            store.save(
                book=1,
                chunk_id="book01-test",
                payload=self.payload(
                    state="approved",
                    base_revision_id=draft["revision_id"],
                    reusable=True,
                ),
                machine=self.machine(),
                issues=self.issues(),
            )
            matches = memory.match("Et non venit ad eos.")
            self.assertEqual(len(matches), 1)
            self.assertEqual(matches[0]["approved_english"], "did not come")
            self.assertEqual(matches[0]["evidence_class"], "editorial_precedent")
            self.assertIn("not lexical", matches[0]["limits"])
            self.assertEqual(memory.match("nonn venit ad eos"), [])

    def test_export_import_package_is_append_only_and_deduplicated(self):
        with tempfile.TemporaryDirectory() as source, tempfile.TemporaryDirectory() as target:
            source_store = EditorialRevisionStore(Path(source))
            revision = source_store.save(
                book=1,
                chunk_id="book01-test",
                payload=self.payload(state="approved", reusable=True),
                machine=self.machine(),
                issues=self.issues(),
            )
            package = source_store.export_package(book=1)
            self.assertEqual(package["revision_count"], 1)
            target_store = EditorialRevisionStore(Path(target))

            first = target_store.import_package(package, book=1)
            second = target_store.import_package(package, book=1)

            self.assertEqual(first["imported"], 1)
            self.assertEqual(first["skipped"], 0)
            self.assertEqual(second["imported"], 0)
            self.assertEqual(second["skipped"], 1)
            self.assertEqual(
                target_store.latest(1, "book01-test")["revision_id"],
                revision["revision_id"],
            )
            self.assertEqual(
                EditorialMemoryIndex(Path(target)).match("Et non venit ad eos.")[0][
                    "approved_english"
                ],
                "did not come",
            )


class EditorialPipelineIntegrationTest(unittest.TestCase):
    def test_editorial_precedent_is_visible_to_reviewers_with_correct_limits(self):
        chunk = pipeline_chunk()
        precedent = {
            "precedent_id": "precedent-fixture",
            "evidence_class": "editorial_precedent",
            "latin": "non venit",
            "approved_english": "did not come",
            "limits": "Human-approved project wording; not lexical proof.",
        }
        checks = {
            "summary": {},
            "findings": [],
            "limits": "fixture",
            "editorial_precedents": [precedent],
            "editorial_precedent_policy": {
                "role": "human_approved_project_consistency",
                "not_source_evidence": True,
            },
        }
        structural = {
            "sentences": [
                {
                    "latin": "non venit",
                    "main_verbs": [],
                    "subject": {},
                    "alternatives": [],
                }
            ],
            "intrinsic_ambiguity": [],
            "context_dependent": [],
            "unverified_analyses": [],
        }
        prosecutor = prosecutor_prompt(
            chunk,
            structural,
            {"flags": []},
            checks,
            "He did not come.",
            "He has not come.",
        )
        self.assertIn("precedent-fixture", prosecutor)
        self.assertIn("not lexical proof", prosecutor)
        adjudicator = budgeted_adjudicator_prompt(
            chunk,
            "He did not come.",
            "He has not come.",
            structural,
            {"flags": []},
            checks,
            {"status": "no_issue_found", "challenges": []},
            [],
            response_schema=adjudication_schema(),
            budget={
                "max_prompt_utf8_bytes": 45_000,
                "max_request_utf8_bytes": 52_000,
                "max_estimated_prompt_tokens": 15_000,
                "estimator_bytes_per_token": 3.0,
            },
        )
        self.assertTrue(adjudicator.fits)
        self.assertIn("precedent-fixture", adjudicator.prompt or "")
        self.assertIn("never overrule", adjudicator.prompt or "")

    def test_approved_precedent_invalidates_checks_not_blind_witnesses(self):
        with tempfile.TemporaryDirectory() as directory:
            base = load_config()
            data = copy.deepcopy(base.data)
            data.setdefault("evidence", {})
            data["evidence"]["prosecutor_research_rounds"] = 0
            data["evidence"]["adjudicator_research_rounds"] = 0
            data["paths"]["cache"] = str(Path(directory) / "cache")
            data["paths"]["concordance"] = str(
                Path(directory) / "missing-concordance.jsonl"
            )
            data["paths"]["retrieval_index"] = str(
                Path(directory) / "missing-retrieval-index.json"
            )
            data["paths"]["editorial_reviews"] = str(
                Path(directory) / "editorial-reviews"
            )
            config = PipelineConfig(path=base.path, root=base.root, data=data)
            provider = FakeProvider()
            chunk = pipeline_chunk()
            first_pipeline = EvidenceFirstPipeline(
                config, lexicon=FakeLexicon(), provider=provider
            )
            first = first_pipeline.run_chunk(
                chunk, through="deterministic_checks"
            )
            first_checks = first["records"]["deterministic_checks"]
            self.assertEqual(first_checks["output"]["editorial_precedents"], [])
            calls_after_first = list(provider.calls)

            machine = {
                "final_status": "accepted",
                "final_draft": "He did not come.",
                "final_draft_digest": text_digest("He did not come."),
            }
            EditorialRevisionStore(config.path_value("editorial_reviews")).save(
                book=1,
                chunk_id="book01-prior",
                payload={
                    "state": "approved",
                    "translation": "He did not come.",
                    "base_revision_id": None,
                    "machine_final_digest": machine["final_draft_digest"],
                    "issue_resolutions": [
                        {
                            "issue_id": "human_review:negation",
                            "outcome": "resolved",
                            "note": "Approved project wording.",
                            "reusable": True,
                            "approved_english": "did not come",
                        }
                    ],
                },
                machine=machine,
                issues=[
                    {
                        "issue_id": "human_review:negation",
                        "origin": "human_review",
                        "type": "negation",
                        "latin": "non venit",
                        "source_unit_ids": ["prior-u1"],
                    }
                ],
            )

            second_pipeline = EvidenceFirstPipeline(
                config, lexicon=FakeLexicon(), provider=provider
            )
            second = second_pipeline.run_chunk(
                chunk, through="deterministic_checks"
            )
            second_checks = second["records"]["deterministic_checks"]
            self.assertNotEqual(first_checks["cache_key"], second_checks["cache_key"])
            self.assertEqual(len(second_checks["output"]["editorial_precedents"]), 1)
            self.assertEqual(provider.calls, calls_after_first)


if __name__ == "__main__":
    unittest.main()
