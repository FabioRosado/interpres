from __future__ import annotations

import copy
import json
import tempfile
import unittest
from pathlib import Path

from interpres.checks import run_deterministic_checks
from interpres.config import PipelineConfig, load_config
from interpres.decision_router import (
    CAUSE_ADJUDICATOR_EDIT_SCOPE_FAILURE,
    CAUSE_INVALID_EXACT_EDIT,
    CAUSE_UNSUPPORTED_EVIDENCE_REFERENCE,
    EVALUATION_DOWNSTREAM_MODEL_FAILURE,
    EVALUATION_UNCLEAR,
    REASON_CONTEXT_INVALID,
    REASON_DETERMINISTIC_HIGH,
    REASON_DETERMINISTIC_REVIEW,
    REASON_PRE_PROSECUTOR_CLEAR,
    DeterministicDecisionRouter,
    LayaDecisionRouter,
    RoutingContext,
    RoutingDecision,
    actual_outcome_from_finalize,
    append_shadow_log,
    build_final_outcome_event,
    build_routing_decision_event,
    routing_context_from_records,
)
from interpres.pipeline import EvidenceFirstPipeline
from interpres.providers import ProviderResponse

PROJECT_CONFIG = (
    Path(__file__).resolve().parents[1]
    / "projects"
    / "chrysostom-homilies"
    / "pipeline.yaml"
)


class StubLexicon:
    backend_name = "stub"
    contract_version = "stub-v1"


class ShadowProvider:
    def __init__(self) -> None:
        self.calls: list[str] = []

    def chat(self, spec, prompt: str, *, json_mode: bool, response_schema=None):
        self.calls.append(spec.role)
        if spec.role == "witness_a":
            content = "He says that mercy endures."
        elif spec.role == "witness_b":
            content = "He says that mercy lasts."
        elif spec.role == "prosecutor":
            content = json.dumps(
                {
                    "status": "no_issue_found",
                    "summary": "No grounded issue found.",
                    "challenges": [],
                    "evidence_requests": [],
                }
            )
        elif spec.role == "adjudicator":
            content = json.dumps(
                {
                    "status": "accepted",
                    "base_witness": "a",
                    "edits": [],
                    "summary": "The first valid witness is conservative.",
                    "coverage": {
                        "all_clauses_accounted_for": True,
                        "omissions_corrected": [],
                    },
                    "findings": [],
                    "unresolved_issues": [],
                    "human_review_requests": [],
                    "evidence_requests": [],
                    "decision_basis": [],
                }
            )
        else:
            raise AssertionError(spec.role)
        return ProviderResponse(
            content=content,
            seconds=0.01,
            used_model=spec.cache_identity(),
            attempts=[
                {
                    "provider": "fake",
                    "outcome": "complete",
                    "done": True,
                    "done_reason": "stop",
                    "eval_count": 10,
                }
            ],
            fallback_used=False,
        )


class RecordingLowRouter:
    name = "recording-low"

    def __init__(self, provider: ShadowProvider) -> None:
        self.provider = provider
        self.contexts: list[RoutingContext] = []
        self.provider_calls_at_decision: list[list[str]] = []

    def decide(self, context: RoutingContext) -> RoutingDecision:
        self.contexts.append(context)
        self.provider_calls_at_decision.append(list(self.provider.calls))
        return RoutingDecision(
            risk="low",
            prosecutor_needed=False,
            research_needed=False,
            human_review_recommended=False,
            reason_codes=[REASON_PRE_PROSECUTOR_CLEAR],
            reasons=["test low decision"],
            router=self.name,
        )


class FailingRouter:
    name = "failing"

    def __init__(self) -> None:
        self.calls = 0

    def decide(self, context: RoutingContext) -> RoutingDecision:
        self.calls += 1
        raise RuntimeError("shadow-only failure")


class FakeLayaClient:
    def __init__(self) -> None:
        self.calls: list[dict] = []

    def predict(self, state, questions, *, model):
        self.calls.append({"state": state, "questions": questions, "model": model})
        return {
            "answers": {
                "risk": {
                    "choice": "medium",
                    "probabilities": {"low": 0.1, "medium": 0.8, "high": 0.1},
                    "confidence": 0.8,
                },
                "prosecutor_needed": {"noul": 0.9, "confidence": 0.9},
                "research_needed": {"noul": 0.2, "confidence": 0.8},
                "human_review_recommended": {"noul": 0.7, "confidence": 0.7},
            },
            "usage": {"input_tokens": 220, "output_tokens": 0},
            "routing": {"model": "english", "reason": "explicit model"},
        }


class DecisionRouterTest(unittest.TestCase):
    def _context(
        self,
        *,
        witness_gate: dict | None = None,
        findings: list[dict] | None = None,
    ) -> RoutingContext:
        return RoutingContext(
            project_id="chrysostom-homilies",
            task_type="modernization",
            source_language="historical_english",
            source_text="God hath made manifest both by His words and by His doings.",
            witness_a="God has made manifest both by His words and by His deeds.",
            witness_b="God has made manifest both by His words and by His deeds.",
            witness_gate=(
                witness_gate
                if witness_gate is not None
                else {
                    "quorum": "both_valid",
                    "mode": "normal",
                    "automatic_acceptance_allowed": True,
                    "valid_witnesses": ["witness_a", "witness_b"],
                    "invalid_witnesses": [],
                    "allowed_base_witnesses": ["a", "b"],
                }
            ),
            deterministic_checks={"findings": findings or []},
        )

    @staticmethod
    def _config(directory: str, *, enabled: bool = True) -> PipelineConfig:
        base = load_config(PROJECT_CONFIG)
        data = copy.deepcopy(base.data)
        root = Path(directory)
        data["paths"]["cache"] = str(root / "cache")
        data["paths"]["routing_shadow_log"] = str(root / "routing.jsonl")
        data["paths"]["editorial_reviews"] = str(root / "editorial" / "reviews")
        data["paths"]["concordance"] = str(root / "missing-concordance.jsonl")
        data["paths"]["retrieval_index"] = str(root / "missing-index.json")
        data["decision_router"]["shadow_enabled"] = enabled
        data["decision_router"].setdefault("laya", {})["enabled"] = False
        return PipelineConfig(path=base.path, root=base.root, data=data)

    @staticmethod
    def _chunk() -> dict:
        source = "He saith that mercy endureth."
        return {
            "chunk_id": "chrysostom-shadow-fixture",
            "source_fingerprint": "shadow-source-v1",
            "source_text": source,
            "target_latin": source,
            "task_type": "modernization",
            "project": {
                "id": "chrysostom-homilies",
                "task_type": "modernization",
                "source_language": "historical_english",
                "morphology_enabled": False,
                "structural_enabled": False,
            },
            "source": {"pages": [], "source_unit_ids": ["homily-1-p001"]},
            "source_units": [],
            "source_spans": [],
            "page_markers": [],
            "annotations": [],
            "context_before": "",
            "context_after": "",
        }

    def test_deterministic_router_low_only_when_quorum_and_checks_are_clear(self):
        decision = DeterministicDecisionRouter().decide(self._context())

        self.assertEqual(decision.risk, "low")
        self.assertEqual(decision.reason_codes, [REASON_PRE_PROSECUTOR_CLEAR])
        self.assertFalse(decision.prosecutor_needed)
        self.assertFalse(decision.research_needed)
        self.assertFalse(decision.human_review_recommended)

    def test_deterministic_router_fails_closed_on_missing_or_malformed_state(self):
        missing_gate = DeterministicDecisionRouter().decide(
            self._context(witness_gate={})
        )
        malformed = DeterministicDecisionRouter().decide(
            self._context(
                findings=[
                    {"check": "future_check", "status": "mystery", "severity": "low"}
                ]
            )
        )
        incomplete_gate = DeterministicDecisionRouter().decide(
            self._context(
                witness_gate={
                    "quorum": "both_valid",
                    "mode": "normal",
                    "automatic_acceptance_allowed": True,
                }
            )
        )

        self.assertEqual(missing_gate.risk, "high")
        self.assertEqual(malformed.risk, "high")
        self.assertEqual(incomplete_gate.risk, "high")
        self.assertEqual(malformed.reason_codes, [REASON_CONTEXT_INVALID])

    def test_deterministic_router_escalates_all_interesting_findings(self):
        high = DeterministicDecisionRouter().decide(
            self._context(
                findings=[
                    {
                        "check": "theological_terms",
                        "status": "failure",
                        "severity": "low",
                    }
                ]
            )
        )
        review = DeterministicDecisionRouter().decide(
            self._context(
                findings=[
                    {
                        "check": "archaic_residue",
                        "status": "warning",
                        "severity": "low",
                    }
                ]
            )
        )

        self.assertEqual(high.risk, "high")
        self.assertEqual(high.reason_codes, [REASON_DETERMINISTIC_HIGH])
        self.assertEqual(review.risk, "medium")
        self.assertEqual(review.reason_codes, [REASON_DETERMINISTIC_REVIEW])

    def test_corrected_outcome_is_conservatively_false_safe(self):
        decision = DeterministicDecisionRouter().decide(self._context())
        outcome = actual_outcome_from_finalize(
            {
                "final_status": "corrected",
                "decision": {
                    "status": "corrected",
                    "coverage": {"applied_edits": []},
                    "findings": [],
                    "evidence_validation": {"issues": []},
                },
                "human_review_requests": [],
                "unresolved_issues": [],
                "publication_eligible": True,
            }
        )
        event = build_final_outcome_event(
            run_id="run-1",
            unit_id="unit-1",
            decision=decision,
            outcome=outcome,
        )

        self.assertTrue(outcome["meaningful_correction"])
        self.assertTrue(event["comparison"]["false_safe"])

    def test_malformed_downstream_edit_is_not_labeled_as_router_miss(self):
        decision = DeterministicDecisionRouter().decide(self._context())
        outcome = actual_outcome_from_finalize(
            {
                "final_status": "human_review",
                "decision": {
                    "status": "human_review",
                    "coverage": {
                        "edit_application_mode": (
                            "invalid_exact_edit_human_review_fallback"
                        ),
                        "invalid_edit_error": "old text matched zero times",
                        "applied_edits": [],
                    },
                    "findings": [],
                    "evidence_validation": {"issues": []},
                },
                "human_review_requests": [{"issue": "Invalid exact edit."}],
                "unresolved_issues": [],
                "publication_eligible": False,
            },
            prosecutor_output={
                "challenges": [{"severity": "medium", "type": "archaic_residue"}]
            },
        )
        event = build_final_outcome_event(
            run_id="run-1",
            unit_id="unit-1",
            decision=decision,
            outcome=outcome,
        )

        self.assertIn(CAUSE_INVALID_EXACT_EDIT, outcome["review_cause_codes"])
        self.assertTrue(event["comparison"]["false_safe"])
        self.assertEqual(
            event["comparison"]["evaluation_classification"],
            EVALUATION_DOWNSTREAM_MODEL_FAILURE,
        )

    def test_unsupported_evidence_reference_is_structured_in_telemetry(self):
        outcome = actual_outcome_from_finalize(
            {
                "final_status": "human_review",
                "decision": {
                    "status": "human_review",
                    "coverage": {"applied_edits": []},
                    "findings": [],
                    "evidence_validation": {
                        "issues": [
                            {
                                "invalid_receipts": [
                                    {
                                        "evidence_id": "ev-1",
                                        "status": "unknown_evidence_id",
                                    }
                                ]
                            }
                        ]
                    },
                },
                "human_review_requests": [{"issue": "Unsupported evidence."}],
                "unresolved_issues": [],
                "publication_eligible": False,
            }
        )

        self.assertIn(
            CAUSE_UNSUPPORTED_EVIDENCE_REFERENCE,
            outcome["review_cause_codes"],
        )
        self.assertEqual(outcome["unsupported_evidence_reference_count"], 1)

    def test_adjudicator_scope_failure_is_not_a_genuine_router_miss(self):
        decision = DeterministicDecisionRouter().decide(self._context())
        outcome = actual_outcome_from_finalize(
            {
                "final_status": "human_review",
                "decision": {
                    "status": "human_review",
                    "coverage": {
                        "applied_edits": [
                            {"old": "modern text", "new": "archaic text"}
                        ]
                    },
                    "findings": [],
                    "evidence_validation": {"issues": []},
                },
                "final_checks": {
                    "findings": [
                        {
                            "check": "adjudicator_edit_scope",
                            "status": "warning",
                            "severity": "high",
                        }
                    ]
                },
                "human_review_requests": [{"issue": "Oversized edit."}],
                "unresolved_issues": [],
                "publication_eligible": False,
            }
        )
        event = build_final_outcome_event(
            run_id="run-1",
            unit_id="unit-1",
            decision=decision,
            outcome=outcome,
        )

        self.assertIn(
            CAUSE_ADJUDICATOR_EDIT_SCOPE_FAILURE,
            outcome["review_cause_codes"],
        )
        self.assertNotIn("high_severity_final_check", outcome["review_cause_codes"])
        self.assertTrue(event["comparison"]["false_safe"])
        self.assertEqual(
            event["comparison"]["evaluation_classification"],
            EVALUATION_UNCLEAR,
        )

    def test_real_archaic_residue_routes_medium_after_name_filtering(self):
        source = 'He says, “Thou knowest.” Where, O Death, is thy victory?'
        chunk = {
            "source_text": source,
            "target_latin": source,
            "task_type": "modernization",
            "project": {"task_type": "modernization"},
            "checks": {"archaic_residue_terms": ["thou", "thy"]},
            "source_spans": [],
            "page_markers": [],
            "source": {"pages": []},
            "annotations": [],
        }
        checks = run_deterministic_checks(
            chunk,
            'He says, “You know.” Where, O Death, is thy victory?',
            'He says, “You know.” Where, O Death, is your victory?',
        )
        context = self._context(findings=checks["findings"])
        decision = DeterministicDecisionRouter().decide(context)

        self.assertEqual(decision.risk, "medium")
        self.assertEqual(decision.reason_codes, [REASON_DETERMINISTIC_REVIEW])
        self.assertEqual(decision.raw["finding_codes"], ["archaic_residue"])

    def test_laya_router_maps_one_batched_call_to_advisory_decision(self):
        client = FakeLayaClient()
        router = LayaDecisionRouter(
            model="english",
            threshold=0.5,
            excerpt_chars=100,
            client=client,
        )
        context = self._context(
            findings=[
                {
                    "check": "archaic_residue",
                    "status": "warning",
                    "severity": "medium",
                }
            ]
        )
        decision = router.decide(context)

        self.assertEqual(len(client.calls), 1)
        self.assertEqual(
            set(client.calls[0]["questions"]),
            {
                "risk",
                "prosecutor_needed",
                "research_needed",
                "human_review_recommended",
            },
        )
        self.assertEqual(decision.router, "laya")
        self.assertEqual(decision.risk, "medium")
        self.assertTrue(decision.prosecutor_needed)
        self.assertFalse(decision.research_needed)
        self.assertTrue(decision.human_review_recommended)
        self.assertNotIn(context.source_text, json.dumps(decision.to_record()))
        self.assertLessEqual(
            len(client.calls[0]["state"]["source_excerpt"]),
            100,
        )

    def test_context_excludes_downstream_data_and_does_not_share_nested_objects(self):
        gate = {
            "quorum": "both_valid",
            "mode": "normal",
            "automatic_acceptance_allowed": True,
            "valid_witnesses": ["witness_a", "witness_b"],
            "invalid_witnesses": [],
            "allowed_base_witnesses": ["a", "b"],
            "prosecutor_output": "must-not-leak",
        }
        checks = {
            "findings": [
                {
                    "check": "archaic_residue",
                    "status": "pass",
                    "severity": "low",
                    "adjudicator_output": "must-not-leak",
                    "evidence": {"final_outcome": "must-not-leak"},
                }
            ],
            "research_output": "must-not-leak",
        }
        records = {
            "witness_a": {"output": {"translation": "Modern A."}},
            "witness_b": {"output": {"translation": "Modern B."}},
            "witness_gate": {"output": gate},
            "deterministic_checks": {"output": checks},
            "prosecutor_initial": {"output": {"secret": "must-not-leak"}},
            "research_prosecutor": {"output": {"secret": "must-not-leak"}},
            "adjudicator": {"output": {"secret": "must-not-leak"}},
            "finalize": {"output": {"secret": "must-not-leak"}},
        }
        context = routing_context_from_records(
            chunk={
                "chunk_id": "chunk-1",
                "source_fingerprint": "abc",
                "source_text": "Historical source.",
                "annotations": [{"type": "note", "final_outcome": "must-not-leak"}],
                "source": {"source_unit_ids": ["unit-1"]},
                "project": {
                    "id": "chrysostom-homilies",
                    "task_type": "modernization",
                    "source_language": "historical_english",
                },
            },
            records=records,
        )
        gate["quorum"] = "mutated"
        checks["findings"][0]["status"] = "failure"
        serialized = json.dumps(context.to_record())

        self.assertNotIn("must-not-leak", serialized)
        self.assertEqual(context.witness_gate["quorum"], "both_valid")
        self.assertEqual(
            context.deterministic_checks["findings"][0]["status"], "pass"
        )

    def test_shadow_events_correlate_without_full_text_duplication(self):
        context = self._context()
        decision = DeterministicDecisionRouter().decide(context)
        first = build_routing_decision_event(
            run_id="run-1",
            unit_id="unit-1",
            context=context,
            decision=decision,
        )
        second = build_final_outcome_event(
            run_id="run-1",
            unit_id="unit-1",
            decision=decision,
            outcome={"required_review": False, "meaningful_correction": False},
        )

        self.assertEqual(
            (first["run_id"], first["unit_id"]),
            (second["run_id"], second["unit_id"]),
        )
        serialized = json.dumps(first)
        self.assertNotIn(context.source_text, serialized)
        self.assertNotIn(context.witness_a, serialized)
        self.assertEqual(first["context"]["source"]["chars"], len(context.source_text))

    def test_append_shadow_log_writes_append_only_events(self):
        context = self._context()
        decision = DeterministicDecisionRouter().decide(context)
        events = [
            build_routing_decision_event(
                run_id="run-1",
                unit_id="unit-1",
                context=context,
                decision=decision,
            ),
            build_final_outcome_event(
                run_id="run-1",
                unit_id="unit-1",
                decision=decision,
                outcome={"required_review": False, "meaningful_correction": False},
            ),
        ]

        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "router-shadow.jsonl"
            for event in events:
                append_shadow_log(path, event)
            saved = [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines()]

        self.assertEqual([item["event"] for item in saved], ["routing_decision", "final_outcome"])

    def test_shadow_router_runs_between_checks_and_prosecutor_and_low_skips_nothing(self):
        with tempfile.TemporaryDirectory() as directory:
            config = self._config(directory)
            provider = ShadowProvider()
            router = RecordingLowRouter(provider)
            result = EvidenceFirstPipeline(
                config,
                lexicon=StubLexicon(),
                provider=provider,
                decision_router=router,
            ).run_chunk(self._chunk())

            events = [
                json.loads(line)
                for line in config.path_value("routing_shadow_log")
                .read_text(encoding="utf-8")
                .splitlines()
            ]

        self.assertEqual(len(router.contexts), 1)
        self.assertGreater(
            len(router.contexts[0].deterministic_checks["findings"]),
            0,
        )
        self.assertEqual(
            router.provider_calls_at_decision,
            [["witness_a", "witness_b"]],
        )
        self.assertIn("prosecutor", provider.calls)
        self.assertIn("adjudicator", provider.calls)
        self.assertEqual(result["records"]["prosecutor_initial"]["status"], "complete")
        self.assertEqual(result["records"]["adjudicator"]["status"], "complete")
        self.assertEqual([item["event"] for item in events], ["routing_decision", "final_outcome"])
        self.assertEqual(
            (events[0]["run_id"], events[0]["unit_id"]),
            (events[1]["run_id"], events[1]["unit_id"]),
        )

    def test_two_shadow_routers_are_attributed_and_skip_no_stages(self):
        with tempfile.TemporaryDirectory() as directory:
            config = self._config(directory)
            provider = ShadowProvider()
            deterministic = RecordingLowRouter(provider)
            laya = LayaDecisionRouter(client=FakeLayaClient())
            result = EvidenceFirstPipeline(
                config,
                lexicon=StubLexicon(),
                provider=provider,
                decision_routers=[deterministic, laya],
            ).run_chunk(self._chunk())
            events = [
                json.loads(line)
                for line in config.path_value("routing_shadow_log")
                .read_text(encoding="utf-8")
                .splitlines()
            ]

        self.assertEqual(
            [(item["event"], item["router"]) for item in events],
            [
                ("routing_decision", "recording-low"),
                ("routing_decision", "laya"),
                ("final_outcome", "recording-low"),
                ("final_outcome", "laya"),
            ],
        )
        self.assertEqual(result["records"]["prosecutor_initial"]["status"], "complete")
        self.assertEqual(result["records"]["adjudicator"]["status"], "complete")
        self.assertEqual(
            provider.calls,
            ["witness_a", "witness_b", "prosecutor", "adjudicator"],
        )

    def test_router_failure_does_not_affect_normal_pipeline(self):
        with tempfile.TemporaryDirectory() as directory:
            config = self._config(directory)
            provider = ShadowProvider()
            router = FailingRouter()
            result = EvidenceFirstPipeline(
                config,
                lexicon=StubLexicon(),
                provider=provider,
                decision_router=router,
            ).run_chunk(self._chunk())
            events = [
                json.loads(line)
                for line in config.path_value("routing_shadow_log")
                .read_text(encoding="utf-8")
                .splitlines()
            ]

        self.assertEqual(router.calls, 1)
        self.assertEqual(
            [(item["event"], item["router"]) for item in events],
            [("routing_error", "failing")],
        )
        self.assertEqual(events[0]["error"]["type"], "RuntimeError")
        self.assertEqual(result["status"], "accepted")
        self.assertIn("prosecutor", provider.calls)
        self.assertIn("adjudicator", provider.calls)
        self.assertIn("finalize", result["records"])

    def test_one_router_failure_does_not_suppress_another_router(self):
        with tempfile.TemporaryDirectory() as directory:
            config = self._config(directory)
            provider = ShadowProvider()
            working = RecordingLowRouter(provider)
            failing = FailingRouter()
            result = EvidenceFirstPipeline(
                config,
                lexicon=StubLexicon(),
                provider=provider,
                decision_routers=[working, failing],
            ).run_chunk(self._chunk())
            events = [
                json.loads(line)
                for line in config.path_value("routing_shadow_log")
                .read_text(encoding="utf-8")
                .splitlines()
            ]

        self.assertEqual(
            [(item["event"], item["router"]) for item in events],
            [
                ("routing_decision", "recording-low"),
                ("routing_error", "failing"),
                ("final_outcome", "recording-low"),
            ],
        )
        self.assertEqual(failing.calls, 1)
        self.assertEqual(result["status"], "accepted")
        self.assertIn("prosecutor", provider.calls)
        self.assertIn("adjudicator", provider.calls)

    def test_disabled_shadow_routing_preserves_existing_behavior(self):
        with tempfile.TemporaryDirectory() as directory:
            config = self._config(directory, enabled=False)
            provider = ShadowProvider()
            router = RecordingLowRouter(provider)
            result = EvidenceFirstPipeline(
                config,
                lexicon=StubLexicon(),
                provider=provider,
                decision_router=router,
            ).run_chunk(self._chunk())

            log_exists = config.path_value("routing_shadow_log").exists()

        self.assertEqual(router.contexts, [])
        self.assertFalse(log_exists)
        self.assertEqual(result["status"], "accepted")
        self.assertEqual(
            provider.calls,
            ["witness_a", "witness_b", "prosecutor", "adjudicator"],
        )


if __name__ == "__main__":
    unittest.main()
