from __future__ import annotations

import copy
import json
import tempfile
import unittest
from pathlib import Path

from glossary import MorphologicalCandidate, Sense, WordAnalysis
from interpres.cache import canonical_digest, stage_record, utc_now
from interpres.config import PipelineConfig, load_config
from interpres.evidence import build_concordance, build_retrieval_index
from interpres.pipeline import EvidenceFirstPipeline
from interpres.prompts import (
    adjudicator_prompt,
    budgeted_adjudicator_prompt,
    budgeted_prosecutor_prompt,
    grounded_prosecutor_prompt,
    prosecutor_prompt,
    witness_prompt,
)
from interpres.providers import ProviderResponse
from interpres.schemas import adjudication_schema


class FakeLexicon:
    backend_name = "fake_lexicon"
    contract_version = "fake/v1"

    def analyze_word(self, word: str) -> WordAnalysis:
        return WordAnalysis(
            token=word,
            senses=[Sense(lemma=word, pos="x", gloss=word)],
            candidates=[MorphologicalCandidate(lemma=word, pos="x")],
            found=True,
        )


class FakeProvider:
    def __init__(self):
        self.calls: list[str] = []
        self.response_schemas: list[tuple[str, dict | None]] = []
        self.witness_number = 0

    def chat(
        self,
        spec,
        prompt: str,
        *,
        json_mode: bool,
        response_schema=None,
    ):
        self.calls.append(spec.role)
        self.response_schemas.append((spec.role, response_schema))
        if spec.role == "structural_parser":
            content = json.dumps(
                {
                    "sentences": [
                        {
                            "id": 1,
                            "verbs": [{"form": "venit", "lemma": "venio", "mood": "indicative", "tense": "perfect", "voice": "active"}],
                            "subject": {"text": "implicit", "uncertain": True},
                            "objects": [],
                            "clauses": [],
                            "attachments": [],
                            "referents": [],
                            "idioms": [],
                            "alternatives": [],
                        }
                    ],
                    "intrinsic": [],
                    "context": [],
                    "unverified": [],
                }
            )
        elif spec.role in {"witness_a", "witness_b"}:
            self.witness_number += 1
            # Each prompt contains source/context only. No other output leaks.
            self.assert_witness_blind(prompt)
            if json_mode or response_schema is not None:
                raise AssertionError(
                    "Production witnesses must use the plain-text v4 boundary"
                )
            content = (
                "He did not come."
                if spec.role == "witness_a"
                else "He has not come."
            )
        elif spec.role == "prosecutor":
            content = json.dumps({"status": "no_issue_found", "summary": "No grounded issue found.", "challenges": [], "evidence_requests": []})
        elif spec.role == "adjudicator":
            permitted_bases = (
                response_schema.get("properties", {})
                .get("base_witness", {})
                .get("enum", ["a", "b"])
                if isinstance(response_schema, dict)
                else ["a", "b"]
            )
            content = json.dumps(
                {
                    "status": "accepted",
                    "base_witness": permitted_bases[0],
                    "edits": [],
                    "summary": "Visible evidence converges without proving correctness.",
                    "coverage": {"all_clauses_accounted_for": True, "omissions_corrected": []},
                    "findings": [],
                    "unresolved_issues": [],
                    "human_review_requests": [],
                    "evidence_requests": [],
                    "decision_basis": [{"grade": "C", "claim": "Latin negation is represented", "evidence_ids": []}],
                }
            )
        else:
            raise AssertionError(spec.role)
        return ProviderResponse(content=content, seconds=0.01, used_model=spec.cache_identity(), attempts=[{"provider": "fake", "outcome": "complete", "done": True, "done_reason": "stop", "eval_count": 10}], fallback_used=False)

    @staticmethod
    def assert_witness_blind(prompt: str):
        for forbidden in ("WITNESS A", "WITNESS B", "PROSECUTOR REPORT", "BLIND STRUCTURAL PARSE"):
            if forbidden in prompt:
                raise AssertionError(f"Witness prompt leaked {forbidden}")


class QuorumProvider(FakeProvider):
    """Deterministic provider fixture for degraded/blocked quorum paths."""

    def __init__(self, invalid_witnesses: set[str]):
        super().__init__()
        self.invalid_witnesses = invalid_witnesses
        self.prompts: dict[str, list[str]] = {}

    def chat(
        self,
        spec,
        prompt: str,
        *,
        json_mode: bool,
        response_schema=None,
    ):
        self.prompts.setdefault(spec.role, []).append(prompt)
        if spec.role not in {"witness_a", "witness_b"}:
            return super().chat(
                spec,
                prompt,
                json_mode=json_mode,
                response_schema=response_schema,
            )
        self.calls.append(spec.role)
        self.response_schemas.append((spec.role, response_schema))
        self.assert_witness_blind(prompt)
        translation = (
            "He did not come."
            if spec.role == "witness_a"
            else "He has not come."
        )
        if spec.role in self.invalid_witnesses:
            translation = (
                "Here is the translation of the target Latin passage: "
                + translation
            )
        return ProviderResponse(
            content=translation,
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


class EvidenceRequestingProvider(FakeProvider):
    def __init__(self):
        super().__init__()
        self.prosecutor_calls = 0
        self.adjudicator_calls = 0
        self.grounded_prompts: list[str] = []
        self.grounded_requests: list[tuple[str, dict | None]] = []

    def chat(
        self,
        spec,
        prompt: str,
        *,
        json_mode: bool,
        response_schema=None,
    ):
        if spec.role not in {"prosecutor", "adjudicator"}:
            return super().chat(
                spec,
                prompt,
                json_mode=json_mode,
                response_schema=response_schema,
            )
        self.calls.append(spec.role)
        if spec.role == "prosecutor":
            self.prosecutor_calls += 1
            if "RETRIEVED EVIDENCE RECEIPTS" not in prompt:
                value = {
                    "status": "requires_evidence",
                    "summary": "The visible negation merits a corpus check.",
                    "challenges": [
                        {
                            "latin": "non venit",
                            "type": "internal_consistency",
                            "severity": "medium",
                            "witness_target": "both",
                            "claim": "Confirm the phrase rather than relying on agreement.",
                            "visible_basis": "Both witnesses preserve non.",
                            "requires_external_evidence": True,
                        }
                    ],
                    "evidence_requests": [
                        {
                            "kind": "jerome_phrase",
                            "query": "non venit",
                            "reason": "Find an inspectable Jerome occurrence.",
                        }
                    ],
                }
            else:
                self.grounded_prompts.append(prompt)
                self.grounded_requests.append((prompt, response_schema))
                value = {
                    "status": "grounded_challenge",
                    "summary": "The retrieved occurrence confirms inspectable usage.",
                    "challenges": [
                        {
                            "latin": "non venit",
                            "type": "internal_consistency",
                            "severity": "low",
                            "witness_target": "both",
                            "claim": "Negation is visibly represented.",
                            "visible_basis": "Retrieved receipt supports the phrase.",
                            "requires_external_evidence": False,
                        }
                    ],
                    "evidence_requests": [],
                }
        else:
            self.adjudicator_calls += 1
            value = {
                "status": "accepted",
                "base_witness": "a",
                "edits": [],
                "summary": "Visible evidence accounts for the negation.",
                "coverage": {
                    "all_clauses_accounted_for": True,
                    "omissions_corrected": [],
                },
                "findings": [],
                "unresolved_issues": [],
                "human_review_requests": [],
                "evidence_requests": (
                    [
                        {
                            "kind": "glossary",
                            "query": "venit",
                            "reason": "Confirm the deterministic lexical candidate.",
                        }
                    ]
                    if self.adjudicator_calls == 1
                    else []
                ),
                "decision_basis": [
                    {
                        "grade": "A",
                        "claim": "The deterministic evidence preserves non.",
                        "evidence_ids": [],
                    }
                ],
            }
        return ProviderResponse(
            content=json.dumps(value),
            seconds=0.01,
            used_model=spec.cache_identity(),
            attempts=[{"provider": "fake", "outcome": "complete"}],
            fallback_used=False,
        )


class FixedReceiptEvidenceService:
    """Test boundary for supplying deterministic retrieved receipts to the pipeline."""

    def __init__(self, receipts):
        self.receipts = receipts
        self.scripture = None

    def cache_identity(self):
        return {"fixture": "fixed-receipts-v1"}

    def execute_round(self, requests, *, requested_by, chunk):
        return {
            "requests": requests,
            "request_limit": len(requests),
            "executed_requests": requests,
            "omitted_requests_count": 0,
            "evidence": self.receipts,
        }


class EmptyGroundedRequestProvider(EvidenceRequestingProvider):
    def chat(self, spec, prompt: str, *, json_mode: bool, response_schema=None):
        if spec.role == "prosecutor" and "RETRIEVED EVIDENCE RECEIPTS" in prompt:
            self.calls.append(spec.role)
            self.prosecutor_calls += 1
            return ProviderResponse(
                content=json.dumps({
                    "status": "requires_evidence",
                    "summary": "The receipts do not settle the challenge.",
                    "challenges": [],
                    "evidence_requests": [],
                }),
                seconds=0.01,
                used_model=spec.cache_identity(),
                attempts=[{"provider": "fake", "outcome": "complete"}],
                fallback_used=False,
            )
        return super().chat(
            spec, prompt, json_mode=json_mode, response_schema=response_schema
        )


class MalformedGroundedRequestProvider(EmptyGroundedRequestProvider):
    def chat(self, spec, prompt: str, *, json_mode: bool, response_schema=None):
        if spec.role == "prosecutor" and "RETRIEVED EVIDENCE RECEIPTS" in prompt:
            self.calls.append(spec.role)
            self.prosecutor_calls += 1
            return ProviderResponse(
                content=json.dumps({
                    "status": "requires_evidence",
                    "summary": "A malformed request cannot be evaluated.",
                    "challenges": [],
                    "evidence_requests": [{"kind": "glossary"}],
                }),
                seconds=0.01,
                used_model=spec.cache_identity(),
                attempts=[{"provider": "fake", "outcome": "complete"}],
                fallback_used=False,
            )
        return EvidenceRequestingProvider.chat(
            self, spec, prompt, json_mode=json_mode, response_schema=response_schema
        )


class InvalidStructuralProvider(FakeProvider):
    def chat(
        self,
        spec,
        prompt: str,
        *,
        json_mode: bool,
        response_schema=None,
    ):
        if spec.role == "structural_parser":
            self.calls.append(spec.role)
            return ProviderResponse(
                content='{"sentences": [',
                seconds=0.01,
                used_model=spec.cache_identity(),
                attempts=[{"provider": "fake", "outcome": "complete"}],
                fallback_used=False,
            )
        return super().chat(
            spec,
            prompt,
            json_mode=json_mode,
            response_schema=response_schema,
        )


class InferenceOnlyHighAdjudicatorProvider(FakeProvider):
    def chat(
        self,
        spec,
        prompt: str,
        *,
        json_mode: bool,
        response_schema=None,
    ):
        if spec.role == "adjudicator":
            self.calls.append(spec.role)
            value = {
                "status": "corrected",
                "base_witness": "a",
                "edits": [],
                "summary": "A high-severity lexical conclusion based on inference.",
                "coverage": {
                    "all_clauses_accounted_for": True,
                    "omissions_corrected": [],
                },
                "findings": [
                    {
                        "latin": "non venit",
                        "english": "He did not come.",
                        "type": "lexical",
                        "severity": "high",
                        "resolution": "Retain the inferred wording.",
                        "reason": "Model inference only.",
                        "evidence_ids": [],
                    }
                ],
                "unresolved_issues": [],
                "human_review_requests": [],
                "evidence_requests": [],
                "decision_basis": [
                    {
                        "grade": "C",
                        "claim": "The visible wording suggests this reading.",
                        "evidence_ids": [],
                    }
                ],
            }
            return ProviderResponse(
                content=json.dumps(value),
                seconds=0.01,
                used_model=spec.cache_identity(),
                attempts=[{"provider": "fake", "outcome": "complete"}],
                fallback_used=False,
            )
        return super().chat(
            spec,
            prompt,
            json_mode=json_mode,
            response_schema=response_schema,
        )


class ObservedLimitTruncationProvider(FakeProvider):
    def chat(
        self,
        spec,
        prompt: str,
        *,
        json_mode: bool,
        response_schema=None,
    ):
        if spec.role == "structural_parser":
            self.calls.append(spec.role)
            fixture = (
                Path(__file__).parent
                / "fixtures"
                / "structural_qwen35_token_limit.txt"
            ).read_text(encoding="utf-8")
            return ProviderResponse(
                content=fixture,
                seconds=133.733,
                used_model=spec.cache_identity(),
                attempts=[
                    {
                        "provider": "ollama",
                        "model": "qwen3.5:9b",
                        "outcome": "complete",
                        "done_reason": "length",
                        "eval_count": 5200,
                    }
                ],
                fallback_used=False,
                metadata={"done_reason": "length", "eval_count": 5200},
            )
        return super().chat(
            spec,
            prompt,
            json_mode=json_mode,
            response_schema=response_schema,
        )


class ExplodingConcordance:
    def exact(self, query: str, *, normalized: bool, limit: int):
        raise OSError("fixture concordance read failure")

    def lemma(self, lemma: str, *, limit: int):
        raise OSError("fixture concordance read failure")


class PipelineVerticalTest(unittest.TestCase):
    @staticmethod
    def chunk():
        return {
            "chunk_id": "book01-test",
            "id": "book01-test",
            "book": 1,
            "target_latin": "non venit",
            "context_before": "",
            "context_after": "",
            "source_fingerprint": "abc",
            "source": {"pages": ["0001A"], "source_unit_ids": ["u1"]},
            "source_spans": [{"role": "target", "source_unit_id": "u1", "page": "0001A", "clean_start": 0, "clean_end": 9}],
            "page_markers": [{"page": "0001A", "raw": "[page 0001A]"}],
            "source_units": [{"source_unit_id": "u1", "text": "non venit"}],
            "annotations": [],
        }

    def test_unsupported_research_round_count_is_rejected_up_front(self):
        with tempfile.TemporaryDirectory() as directory:
            base = load_config()
            data = copy.deepcopy(base.data)
            data["paths"]["cache"] = str(Path(directory) / "cache")
            data["evidence"]["prosecutor_research_rounds"] = 2
            config = PipelineConfig(path=base.path, root=base.root, data=data)
            with self.assertRaisesRegex(ValueError, "supports only 0 or 1"):
                EvidenceFirstPipeline(
                    config,
                    lexicon=FakeLexicon(),
                    provider=FakeProvider(),
                )

    def test_structural_output_headroom_only_changes_large_production_input(self):
        config = load_config()
        pipeline = EvidenceFirstPipeline(
            config,
            lexicon=FakeLexicon(),
            provider=FakeProvider(),
        )
        small = self.chunk()
        large = self.chunk()
        large["target_latin"] = " ".join(
            f"Sententia {index}." for index in range(1, 13)
        )

        self.assertEqual(pipeline._structural_model(small).max_output_tokens, 5200)
        self.assertEqual(pipeline._structural_model(large).max_output_tokens, 7200)

        smoke = EvidenceFirstPipeline(
            config,
            lexicon=FakeLexicon(),
            provider=FakeProvider(),
            model_profile="smoke",
        )
        self.assertEqual(smoke._structural_model(large).max_output_tokens, 5200)

    def test_witness_output_preflight_fails_before_provider_call(self):
        with tempfile.TemporaryDirectory() as directory:
            base = load_config()
            data = copy.deepcopy(base.data)
            data["paths"]["cache"] = str(Path(directory) / "cache")
            data["models"]["witness_a"]["max_output_tokens"] = 100
            config = PipelineConfig(path=base.path, root=base.root, data=data)
            provider = FakeProvider()
            pipeline = EvidenceFirstPipeline(
                config,
                lexicon=FakeLexicon(),
                provider=provider,
            )

            result = pipeline.run_chunk(self.chunk(), through="witness_a")

            self.assertEqual(result["failed_stage"], "witness_a")
            self.assertNotIn("witness_a", provider.calls)
            failure = result["records"]["witness_a"]
            self.assertEqual(
                failure["error"]["category"], "witness_output_budget_exceeded"
            )
            self.assertFalse(failure["output"]["output_budget"]["proceed"])

    def test_adjudicator_prompt_keeps_witnesses_and_excludes_full_morphology(self):
        prompt = adjudicator_prompt(
            self.chunk(),
            "WITNESS_A_SENTINEL",
            "WITNESS_B_SENTINEL",
            {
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
            },
            {
                "flags": [
                    {
                        "token": "non",
                        "offset": 0,
                        "flag_type": "known_trap",
                        "senses": [],
                        "note": "relevant",
                    }
                ],
                "morphology": [
                    {"unbounded": "FULL_MORPHOLOGY_SENTINEL" * 10000}
                ],
            },
            {"summary": {}, "findings": [], "limits": "fixture"},
            {"challenges": [], "evidence_requests": []},
            [],
        )
        self.assertIn("WITNESS_A_SENTINEL", prompt)
        self.assertIn("WITNESS_B_SENTINEL", prompt)
        self.assertNotIn("FULL_MORPHOLOGY_SENTINEL", prompt)
        self.assertLess(len(prompt), 12000)

    def test_degraded_prompts_withhold_invalid_witness_and_constrain_base(self):
        gate = {
            "quorum": "single_valid_b",
            "mode": "degraded",
            "valid_witnesses": ["witness_b"],
            "invalid_witnesses": ["witness_a"],
            "allowed_base_witnesses": ["b"],
            "automatic_acceptance_allowed": False,
        }
        checks = {
            "summary": {},
            "findings": [
                {
                    "check": "known_translation_trap",
                    "status": "warning",
                    "evidence": {
                        "witness": "witness_b",
                        "matched_wrong_rendering": "lightning",
                    },
                },
                {
                    "check": "coverage_length_signal",
                    "status": "warning",
                    "evidence": {"witness": "witness_a"},
                },
            ],
        }
        prosecutor = prosecutor_prompt(
            self.chunk(),
            {"sentences": [], "intrinsic_ambiguity": [], "context_dependent": [], "unverified_analyses": []},
            {"flags": []},
            checks,
            "INVALID_A_SENTINEL",
            "VALID_B_LIGHTNING_SENTINEL",
            witness_gate=gate,
        )
        adjudicator = adjudicator_prompt(
            self.chunk(),
            "INVALID_A_SENTINEL",
            "VALID_B_LIGHTNING_SENTINEL",
            {"sentences": [], "intrinsic_ambiguity": [], "context_dependent": [], "unverified_analyses": []},
            {"flags": []},
            checks,
            {"challenges": [], "evidence_requests": []},
            [],
            witness_gate=gate,
        )
        for prompt in (prosecutor, adjudicator):
            self.assertNotIn("INVALID_A_SENTINEL", prompt)
            self.assertIn("VALID_B_LIGHTNING_SENTINEL", prompt)
            self.assertIn("not supplied as", prompt)
            self.assertIn("lightning", prompt)
        self.assertIn('"base_witness": "b"', adjudicator)

    def test_live_prosecutor_regression_compacts_input_and_bounds_output(self):
        chunk = self.chunk()
        chunk["target_latin"] = "electri esse in medio " + chunk["target_latin"]
        structural = {
            "sentences": [
                {
                    "latin": f"sententia {index}",
                    "main_verbs": [
                        {
                            "form": "est",
                            "lemma": "sum",
                            "mood": "indicative",
                            "tense": "present",
                            "voice": "active",
                            "basis": "blind structural model constrained by morphology",
                        }
                    ],
                    "subject": {
                        "text": "implicit",
                        "basis": "blind structural model",
                        "uncertain": False,
                    },
                    "objects": [],
                    "subordinate_clauses": [],
                    "attachments": [],
                    "referents": [],
                    "idioms": [],
                    "alternatives": [],
                }
                for index in range(25)
            ],
            "intrinsic_ambiguity": [],
            "context_dependent": [],
            "unverified_analyses": [],
        }
        flags = [
            {
                "token": f"forma{index}",
                "offset": index,
                "flag_type": "not_found",
                "senses": [],
                "note": "Not resolved by the deterministic backend.",
            }
            for index in range(96)
        ]
        flags.extend(
            {
                "token": f"trap{index}",
                "offset": index,
                "flag_type": "known_trap",
                "senses": [f"sense{index}"],
                "note": "A deterministic lexical trap.",
            }
            for index in range(25)
        )
        flags.append(
            {
                "token": "electri",
                "offset": 0,
                "flag_type": "known_trap",
                "senses": ["electrum"],
                "note": "Do not render as lightning.",
            }
        )
        checks = {
            "summary": {},
            "findings": [
                {
                    "finding_id": "trap-electri",
                    "check": "known_translation_trap",
                    "status": "warning",
                    "severity": "high",
                    "message": "Witness B renders electri as lightning.",
                    "evidence": {
                        "source_phrase": "electri",
                        "matched_wrong_rendering": "lightning",
                        "witness": "witness_b",
                    },
                }
            ],
        }
        result = budgeted_prosecutor_prompt(
            chunk,
            structural,
            {"flags": flags},
            checks,
            "INVALID_A_SENTINEL",
            "VALID_B_LIGHTNING_SENTINEL",
            max_evidence_requests=6,
            budget={
                "max_prompt_utf8_bytes": 44_000,
                "max_request_utf8_bytes": 44_000,
                "max_estimated_prompt_tokens": 16_000,
                "estimator_bytes_per_token": 2.75,
            },
            witness_gate={
                "mode": "degraded",
                "quorum": "single_valid_b",
                "valid_witnesses": ["witness_b"],
                "invalid_witnesses": ["witness_a"],
                "allowed_base_witnesses": ["b"],
            },
        )
        self.assertTrue(result.fits, result.receipt)
        prompt = result.prompt or ""
        self.assertIn(chunk["target_latin"], prompt)
        self.assertIn("VALID_B_LIGHTNING_SENTINEL", prompt)
        self.assertNotIn("INVALID_A_SENTINEL", prompt)
        self.assertIn("lightning", prompt)
        self.assertIn("electri", prompt)
        self.assertIn("trap24", prompt)
        self.assertNotIn('"latin":"sententia 0"', prompt)
        self.assertGreater(result.receipt["filtered"]["lexical_flags"], 60)
        self.assertLess(
            result.receipt["final"]["prompt_utf8_bytes"],
            result.receipt["historical_unbounded"]["prompt_utf8_bytes"],
        )
        self.assertLessEqual(result.receipt["final"]["prompt_utf8_bytes"], 44_000)
        self.assertLessEqual(result.receipt["final"]["estimated_prompt_tokens"], 16_000)
        self.assertEqual(
            sum(result.receipt["component_utf8_bytes"].values()),
            result.receipt["final"]["prompt_utf8_bytes"],
        )

    def test_prosecutor_budget_fails_closed_before_provider_call(self):
        with tempfile.TemporaryDirectory() as directory:
            base = load_config()
            data = copy.deepcopy(base.data)
            data.setdefault("evidence", {})
            data["evidence"]["prosecutor_research_rounds"] = 0
            data["evidence"]["adjudicator_research_rounds"] = 0
            data["paths"]["cache"] = str(Path(directory) / "cache")
            data["paths"]["concordance"] = str(Path(directory) / "missing.jsonl")
            data["prosecutor_input_budget"] = {
                "max_prompt_utf8_bytes": 500,
                "max_request_utf8_bytes": 500,
                "max_estimated_prompt_tokens": 100,
                "estimator_bytes_per_token": 2.75,
            }
            config = PipelineConfig(path=base.path, root=base.root, data=data)
            provider = FakeProvider()
            result = EvidenceFirstPipeline(
                config, lexicon=FakeLexicon(), provider=provider
            ).run_chunk(self.chunk(), through="prosecutor_initial")
            self.assertEqual(result["failed_stage"], "prosecutor_initial")
            failed = result["records"]["prosecutor_initial"]
            self.assertEqual(
                failed["error"]["category"], "prosecutor_input_budget_exceeded"
            )
            self.assertFalse(failed["output"]["input_budget"]["fits"])
            self.assertNotIn("prosecutor", provider.calls)
            self.assertEqual(failed["provider_attempts"], [])

    def test_adjudicator_budget_compacts_lower_priority_material_and_preserves_core(self):
        challenge_claim = "Witness A reverses the decisive Latin polarity."
        decisive_text = (
            "concaluit cor meum means the heart grew hot; "
            + ("decisive source wording " * 38)
        )
        structural = {
            "sentences": [
                {
                    "latin": "concaluit cor meum " + ("structura " * 500),
                    "main_verbs": [
                        {
                            "form": "concaluit",
                            "lemma": "concaleo",
                            "mood": "indicative",
                            "tense": "perfect",
                            "voice": "active",
                        }
                    ],
                    "subject": {"text": "cor"},
                    "alternatives": [],
                }
                for _ in range(12)
            ],
            "intrinsic_ambiguity": [],
            "context_dependent": [],
            "unverified_analyses": [],
        }
        prosecutor = {
            "status": "grounded_challenge",
            "summary": "A high-severity objection survives grounding.",
            "challenges": [
                {
                    "latin": "concaluit cor meum",
                    "type": "lexical",
                    "severity": "high",
                    "witness_target": "witness_a",
                    "claim": challenge_claim,
                    "visible_basis": "Receipt ev-decisive confirms the source reading.",
                    "requires_external_evidence": False,
                }
            ],
            "evidence_requests": [],
        }
        evidence = [
            {
                "evidence_id": "ev-decisive",
                "request": {
                    "kind": "jerome_phrase",
                    "query": "concaluit cor meum",
                    "reason": "Resolve the polarity.",
                },
                "status": "found",
                "evidence_class": "retrieved_evidence",
                "results": [
                    {
                        "text": decisive_text,
                        "provenance": {
                            "source_unit_id": "u1",
                            "page": "0001A",
                        },
                    }
                ],
            }
        ]
        result = budgeted_adjudicator_prompt(
            self.chunk(),
            "WITNESS_A_COMPLETE",
            "WITNESS_B_COMPLETE",
            structural,
            {"flags": [], "morphology": []},
            {
                "summary": {"warning": 1},
                "findings": [
                    {
                        "check": "known_translation_trap",
                        "status": "warning",
                        "severity": "high",
                        "message": "Polarity reversal",
                        "evidence": {
                            "source_phrase": "concaluit cor meum",
                            "witness": "witness_a",
                        },
                    }
                ],
                "limits": "deterministic signals only",
            },
            prosecutor,
            evidence,
            response_schema=adjudication_schema(),
            budget={
                "max_prompt_utf8_bytes": 16000,
                "max_request_utf8_bytes": 20000,
                "max_estimated_prompt_tokens": 5400,
                "estimator_bytes_per_token": 3.0,
            },
        )
        self.assertTrue(result.fits)
        self.assertIsNotNone(result.prompt)
        prompt = result.prompt or ""
        for mandatory in (
            self.chunk()["target_latin"],
            "WITNESS_A_COMPLETE",
            "WITNESS_B_COMPLETE",
            challenge_claim,
            "ev-decisive",
            decisive_text,
        ):
            self.assertIn(mandatory, prompt)
        self.assertIn(
            "structural_uncertainty_and_challenged_verbs_only",
            result.receipt["compaction_steps"],
        )
        self.assertLessEqual(
            result.receipt["final"]["estimated_prompt_tokens"], 5400
        )

    def test_adjudicator_dense_json_regression_preserves_live_mandatory_core(self):
        chunk = self.chunk()
        chunk["target_latin"] = " ".join(["latinum"] * 275)
        challenges = []
        evidence = []
        for index in range(9):
            evidence_id = f"ev-live-{index}"
            challenges.append(
                {
                    "latin": f"latinum {index}",
                    "type": "lexical",
                    "severity": "high" if index < 3 else "medium",
                    "witness_target": "both",
                    "claim": f"MANDATORY_CLAIM_{index} " + ("substantive objection " * 18),
                    "visible_basis": f"Receipt {evidence_id} " + ("visible grounded basis " * 22),
                    "requires_external_evidence": False,
                }
            )
            if index < 3:
                evidence.append(
                    {
                        "evidence_id": evidence_id,
                        "request": {
                            "kind": "jerome_phrase",
                            "query": f"latinum {index}",
                            "reason": "Resolve a high-severity objection.",
                        },
                        "status": "found",
                        "evidence_class": "retrieved_evidence",
                        "results": [
                            {
                                "text": f"DECISIVE_TEXT_{index} "
                                + ("source wording " * 480),
                                "provenance": {"source_unit_id": f"u{index}"},
                            }
                        ],
                    }
                )
        checks = {
            "summary": {"warning": 6},
            "findings": [
                {
                    "check": "known_translation_trap",
                    "status": "warning",
                    "severity": "high",
                    "message": f"Mandatory deterministic finding {index}",
                    "evidence": {
                        "source_phrase": f"latinum {index}",
                        "expected": "required rendering",
                        "witness": "both",
                    },
                }
                for index in range(6)
            ],
            "limits": "fixture",
        }
        result = budgeted_adjudicator_prompt(
            chunk,
            " ".join(["WITNESS_A_COMPLETE"] * 115),
            " ".join(["WITNESS_B_COMPLETE"] * 115),
            {
                "sentences": [],
                "intrinsic_ambiguity": [],
                "context_dependent": [],
                "unverified_analyses": [],
            },
            {"flags": []},
            checks,
            {
                "status": "grounded_challenge",
                "summary": "Verbose live-style challenge set.",
                "challenges": challenges,
                "evidence_requests": [],
            },
            evidence,
            response_schema=adjudication_schema(),
            budget={
                "max_prompt_utf8_bytes": 55000,
                "max_request_utf8_bytes": 62000,
                "max_estimated_prompt_tokens": 18000,
                "estimator_bytes_per_token": 3.0,
            },
        )
        self.assertTrue(result.fits, result.receipt)
        self.assertEqual(
            result.receipt["serialization"],
            "pretty_json",
            result.receipt,
        )
        self.assertNotIn(
            "dense_json_encoding_without_semantic_loss",
            result.receipt["compaction_steps"],
        )
        prompt = result.prompt or ""
        for index in range(9):
            self.assertIn(f"MANDATORY_CLAIM_{index}", prompt)
        for index in range(3):
            self.assertIn(f"DECISIVE_TEXT_{index}", prompt)

    def test_failed_adjudicator_raw_response_is_revalidated_without_provider(self):
        raw = json.dumps(
            {
                "status": "corrected",
                "base_witness": "b",
                "edits": [
                    {
                        "old": "despised and contemptuous",
                        "new": "despised and contemptible",
                        "reason": "Correct the adjective.",
                        "evidence_ids": [],
                    },
                    {
                        "old": "is despised and contemptuous by all heretics",
                        "new": "is spurned and despised by all heretics",
                        "reason": "Restore the passive sense.",
                        "evidence_ids": [],
                    },
                ],
                "summary": "Observed overlapping-edit response.",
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
        recovered = EvidenceFirstPipeline._recover_adjudication_output(
            {
                "status": "failed",
                "raw_response": raw,
                "model": {"model": "fixture"},
                "provider_attempts": [{"outcome": "complete"}],
                "error": {"category": "invalid_model_output"},
            },
            "Unused witness.",
            (
                "The name is despised and contemptuous. The Creator is despised "
                "and contemptuous by all heretics."
            ),
        )
        self.assertIsNotNone(recovered)
        output, recovered_raw, _, attempts, provenance = recovered or (None,) * 5
        self.assertEqual(recovered_raw, raw)
        self.assertEqual(attempts, [{"outcome": "complete"}])
        self.assertEqual(
            output["coverage"]["edit_application_mode"],
            "specificity_fallback",
        )
        self.assertFalse(provenance[0]["provider_called"])

    def test_inference_only_high_severity_adjudication_forces_human_review(self):
        with tempfile.TemporaryDirectory() as directory:
            base = load_config()
            data = copy.deepcopy(base.data)
            data.setdefault("evidence", {})
            data["evidence"]["prosecutor_research_rounds"] = 0
            data["evidence"]["adjudicator_research_rounds"] = 0
            data["paths"]["cache"] = str(Path(directory) / "cache")
            data["paths"]["concordance"] = str(Path(directory) / "missing.jsonl")
            config = PipelineConfig(path=base.path, root=base.root, data=data)
            pipeline = EvidenceFirstPipeline(
                config,
                lexicon=FakeLexicon(),
                provider=InferenceOnlyHighAdjudicatorProvider(),
            )

            result = pipeline.run_chunk(self.chunk())

            self.assertEqual(result["status"], "human_review")
            final = result["records"]["finalize"]["output"]
            self.assertTrue(
                any(
                    "lacks either a" in item.get("issue", "")
                    for item in final["human_review_requests"]
                )
            )

    def test_observed_chunk5_proposal_fails_closed_without_mutating_it(self):
        latin = (
            "electri esse in medio venti vel spiritus Ergo hoc sentiendum quod "
            "in medio ignis et tormentorum Dei electri similitudo sit quod est "
            "auro argentoque pretiosius ut post judicium atque tormenta quae "
            "patientibus tristia videntur et dura pretiosior electri fulgor "
            "appareat dum providentia Dei omnia gubernantur et quae putatur "
            "poena medicina est"
        )
        old = " ".join(f"english{index}" for index in range(73))
        decision = {
            "status": "corrected",
            "final_draft": latin + ". And the four living creatures appeared.",
            "summary": "Observed live proposal.",
            "coverage": {
                "all_clauses_accounted_for": True,
                "omissions_corrected": [],
                "base_witness": "b",
                "applied_edits": [
                    {
                        "old": old,
                        "new": latin,
                        "reason": "Restore an alleged omission.",
                        "evidence_ids": [],
                    }
                ],
            },
            "findings": [
                {
                    "latin": "electri",
                    "english": "electrum",
                    "severity": "high",
                    "resolution": "Use electrum.",
                    "evidence_ids": ["ev-observed-no-hit"],
                }
            ],
            "unresolved_issues": [{"latin": "electri"}],
            "human_review_requests": [],
            "evidence_requests": [],
            "decision_basis": [
                {
                    "grade": "B",
                    "claim": "The receipt proves electrum.",
                    "evidence_ids": ["ev-observed-no-hit"],
                }
            ],
        }
        original = copy.deepcopy(decision)
        output = EvidenceFirstPipeline._finalize_output(
            {**self.chunk(), "target_latin": latin},
            decision,
            [
                {
                    "evidence_id": "ev-observed-no-hit",
                    "status": "no_evidence_found",
                    "evidence_class": "retrieved_evidence",
                    "results": [],
                }
            ],
            [],
        )
        self.assertEqual(decision, original)
        self.assertEqual(output["final_status"], "human_review")
        checks = {
            item["check"]: item
            for item in output["final_checks"]["findings"]
        }
        self.assertEqual(checks["source_latin_copy"]["severity"], "high")
        self.assertEqual(checks["adjudicator_edit_scope"]["severity"], "high")
        self.assertTrue(output["decision"]["evidence_validation"]["issues"])

    def test_adjudicator_budget_fails_closed_before_provider_call(self):
        with tempfile.TemporaryDirectory() as directory:
            base = load_config()
            data = copy.deepcopy(base.data)
            data.setdefault("evidence", {})
            data["evidence"]["prosecutor_research_rounds"] = 0
            data["evidence"]["adjudicator_research_rounds"] = 0
            data["paths"]["cache"] = str(Path(directory) / "cache")
            data["paths"]["concordance"] = str(Path(directory) / "missing.jsonl")
            data["adjudicator_input_budget"] = {
                "max_prompt_utf8_bytes": 500,
                "max_request_utf8_bytes": 1000,
                "max_estimated_prompt_tokens": 100,
                "estimator_bytes_per_token": 3.0,
            }
            config = PipelineConfig(path=base.path, root=base.root, data=data)
            provider = FakeProvider()
            pipeline = EvidenceFirstPipeline(
                config,
                lexicon=FakeLexicon(),
                provider=provider,
            )
            result = pipeline.run_chunk(self.chunk())
            self.assertEqual(result["status"], "incomplete")
            self.assertEqual(result["failed_stage"], "adjudicator_initial")
            failed = result["records"]["adjudicator_initial"]
            self.assertEqual(
                failed["error"]["category"],
                "adjudicator_input_budget_exceeded",
            )
            self.assertFalse(failed["output"]["input_budget"]["fits"])
            self.assertNotIn("adjudicator", provider.calls)
            self.assertEqual(failed["provider_attempts"], [])

    def test_complete_chunk_and_cached_resume_without_live_models(self):
        with tempfile.TemporaryDirectory() as directory:
            base = load_config()
            data = copy.deepcopy(base.data)
            data.setdefault("evidence", {})
            data["evidence"]["prosecutor_research_rounds"] = 0
            data["evidence"]["adjudicator_research_rounds"] = 0
            data["paths"]["cache"] = str(Path(directory) / "cache")
            data["paths"]["concordance"] = str(Path(directory) / "missing-concordance.jsonl")
            config = PipelineConfig(path=base.path, root=base.root, data=data)
            provider = FakeProvider()
            pipeline = EvidenceFirstPipeline(config, lexicon=FakeLexicon(), provider=provider)
            chunk = self.chunk()
            first = pipeline.run_chunk(chunk)
            self.assertEqual(first["status"], "accepted")
            self.assertEqual(first["completed_stages"], [
                "morphology", "structural_parse", "witness_a", "witness_b", "witness_a_validation", "witness_b_validation", "witness_gate", "deterministic_checks", "prosecutor_initial", "research_prosecutor", "prosecutor_grounded", "adjudicator_initial", "research_adjudicator", "adjudicator", "finalize"
            ])
            call_count = len(provider.calls)
            second = pipeline.run_chunk(chunk)
            self.assertEqual(second["status"], "accepted")
            self.assertEqual(len(provider.calls), call_count)
            audit = pipeline.assemble_audit(chunk)
            self.assertEqual(audit["final_status"], "accepted")
            self.assertEqual(audit["execution_profile"], "production")
            self.assertEqual(audit["final_draft"], "He did not come.")
            self.assertEqual(audit["stages"]["structural_parse"]["output"]["sentences"][0]["latin"], "non venit")
            witness_inputs = audit["stages"]["witness_a"]["cache_material"][
                "inputs"
            ]
            self.assertIn("<TARGET_LATIN", witness_inputs["request_prompt"])
            self.assertIsNone(witness_inputs["request_schema"])
            self.assertEqual(
                witness_inputs["response_contract"], "witness_plain_v4"
            )
            self.assertEqual(witness_inputs["request_context_before"], "")
            self.assertEqual(witness_inputs["request_context_after"], "")
            self.assertNotIn(
                "READ_ONLY_CONTEXT", witness_inputs["request_prompt"]
            )
            self.assertTrue(witness_inputs["output_budget"]["proceed"])
            prosecutor_inputs = audit["stages"]["prosecutor_initial"][
                "cache_material"
            ]["inputs"]
            prosecutor_request = prosecutor_inputs["request_prompt"]
            self.assertIsInstance(prosecutor_request, str)
            self.assertIn(chunk["target_latin"], prosecutor_request)
            self.assertIn("He did not come.", prosecutor_request)
            self.assertIn("He has not come.", prosecutor_request)
            self.assertEqual(
                prosecutor_inputs["prompt_digest"],
                canonical_digest(prosecutor_request),
            )
            self.assertEqual(
                prosecutor_inputs["input_budget"]["final"][
                    "prompt_utf8_bytes"
                ],
                len(prosecutor_request.encode("utf-8")),
            )
            self.assertTrue(prosecutor_inputs["input_budget"]["fits"])
            self.assertIn("response_schema_digest", prosecutor_inputs)
            prosecutor_schemas = [
                schema
                for role, schema in provider.response_schemas
                if role == "prosecutor"
            ]
            self.assertEqual(len(prosecutor_schemas), 1)
            self.assertEqual(
                set(prosecutor_schemas[0]["required"]),
                {"status", "summary", "challenges", "evidence_requests"},
            )
            adjudicator_schemas = [
                schema
                for role, schema in provider.response_schemas
                if role == "adjudicator"
            ]
            self.assertEqual(len(adjudicator_schemas), 1)
            self.assertEqual(
                set(adjudicator_schemas[0]["required"]),
                {
                    "status",
                    "base_witness",
                    "edits",
                    "summary",
                    "coverage",
                    "findings",
                    "unresolved_issues",
                    "human_review_requests",
                    "evidence_requests",
                    "decision_basis",
                },
            )
            self.assertEqual(
                adjudicator_schemas[0]["properties"]["base_witness"]["enum"],
                ["a", "b"],
            )

            call_count = len(provider.calls)
            refinalized = pipeline.refinalize_chunk(chunk, force=True)
            self.assertEqual(refinalized["status"], "accepted")
            self.assertFalse(refinalized["provider_called"])
            self.assertEqual(len(provider.calls), call_count)
            latest_finalize = pipeline.cache.inspect(
                chunk_id=chunk["chunk_id"], stage="finalize"
            )[0]
            self.assertFalse(
                latest_finalize["provenance"][0]["provider_called"]
            )

    def test_each_single_valid_quorum_continues_but_is_sticky_human_review(self):
        cases = (
            ({"witness_a"}, "single_valid_b", "b"),
            ({"witness_b"}, "single_valid_a", "a"),
        )
        for invalid, expected_quorum, expected_base in cases:
            with self.subTest(quorum=expected_quorum), tempfile.TemporaryDirectory() as directory:
                base = load_config()
                data = copy.deepcopy(base.data)
                data.setdefault("evidence", {})
                data["evidence"]["prosecutor_research_rounds"] = 0
                data["evidence"]["adjudicator_research_rounds"] = 0
                data["paths"]["cache"] = str(Path(directory) / "cache")
                data["paths"]["concordance"] = str(
                    Path(directory) / "missing.jsonl"
                )
                config = PipelineConfig(path=base.path, root=base.root, data=data)
                provider = QuorumProvider(invalid)
                pipeline = EvidenceFirstPipeline(
                    config, lexicon=FakeLexicon(), provider=provider
                )

                result = pipeline.run_chunk(self.chunk())

                self.assertEqual(result["status"], "human_review")
                gate = result["records"]["witness_gate"]["output"]
                self.assertEqual(gate["quorum"], expected_quorum)
                self.assertEqual(
                    gate["allowed_base_witnesses"], [expected_base]
                )
                self.assertFalse(gate["automatic_acceptance_allowed"])
                final = result["records"]["finalize"]["output"]
                self.assertEqual(
                    final["decision"]["coverage"]["base_witness"],
                    expected_base,
                )
                self.assertFalse(final["automatic_acceptance_allowed"])
                self.assertFalse(final["publication_eligible"])
                audit = pipeline.assemble_audit(self.chunk())
                self.assertEqual(
                    audit["witness_quorum"]["quorum"], expected_quorum
                )
                self.assertFalse(audit["automatic_acceptance_allowed"])
                self.assertEqual(audit["final_status"], "human_review")
                gate_key = result["records"]["witness_gate"]["cache_key"]
                for stage in (
                    "deterministic_checks",
                    "prosecutor_initial",
                    "adjudicator_initial",
                    "finalize",
                ):
                    dependency_keys = {
                        dependency["cache_key"]
                        for dependency in result["records"][stage][
                            "cache_material"
                        ]["dependencies"]
                    }
                    self.assertIn(gate_key, dependency_keys)
                invalid_name = next(iter(invalid))
                invalid_raw = result["records"][invalid_name]["raw_response"]
                self.assertIn("Here is the translation", invalid_raw)
                for role in ("prosecutor", "adjudicator"):
                    self.assertTrue(provider.prompts.get(role))
                    self.assertTrue(
                        all(
                            invalid_raw not in prompt
                            for prompt in provider.prompts[role]
                        )
                    )

                call_count = len(provider.calls)
                refinalized = pipeline.refinalize_chunk(
                    self.chunk(), force=True
                )
                self.assertEqual(refinalized["status"], "human_review")
                self.assertFalse(refinalized["provider_called"])
                self.assertEqual(len(provider.calls), call_count)

    def test_both_invalid_quorum_stops_before_prosecution(self):
        with tempfile.TemporaryDirectory() as directory:
            base = load_config()
            data = copy.deepcopy(base.data)
            data["paths"]["cache"] = str(Path(directory) / "cache")
            data["paths"]["concordance"] = str(Path(directory) / "missing.jsonl")
            config = PipelineConfig(path=base.path, root=base.root, data=data)
            provider = QuorumProvider({"witness_a", "witness_b"})
            result = EvidenceFirstPipeline(
                config, lexicon=FakeLexicon(), provider=provider
            ).run_chunk(self.chunk())

            self.assertEqual(result["status"], "incomplete")
            self.assertEqual(result["failed_stage"], "witness_gate")
            gate = result["records"]["witness_gate"]["output"]
            self.assertEqual(gate["quorum"], "both_invalid")
            self.assertFalse(gate["proceed"])
            self.assertNotIn("prosecutor", provider.calls)
            self.assertNotIn("adjudicator", provider.calls)
            self.assertNotIn("research_prosecutor", result["records"])
            self.assertNotIn("research_adjudicator", result["records"])
            self.assertIn("Here is the translation", result["records"]["witness_a"]["raw_response"])
            self.assertIn("Here is the translation", result["records"]["witness_b"]["raw_response"])

    def test_finalizer_rejects_malicious_invalid_base_and_evidence_claim(self):
        decision = {
            "status": "accepted",
            "final_draft": "INVALID A DRAFT",
            "summary": "Witness A confirms the result.",
            "coverage": {
                "all_clauses_accounted_for": True,
                "omissions_corrected": [],
                "base_witness": "a",
                "applied_edits": [],
            },
            "findings": [],
            "unresolved_issues": [],
            "human_review_requests": [],
            "evidence_requests": [],
            "decision_basis": [
                {
                    "grade": "A",
                    "claim": "Witness A proves this reading.",
                    "evidence_ids": ["invented"],
                }
            ],
        }
        gate = {
            "quorum": "single_valid_b",
            "mode": "degraded",
            "valid_witnesses": ["witness_b"],
            "invalid_witnesses": ["witness_a"],
            "allowed_base_witnesses": ["b"],
            "automatic_acceptance_allowed": False,
        }

        output = EvidenceFirstPipeline._finalize_output(
            self.chunk(),
            decision,
            [],
            [],
            gate,
            "INVALID A DRAFT",
            "He has not come.",
        )

        self.assertEqual(output["final_status"], "human_review")
        self.assertEqual(output["final_draft"], "He has not come.")
        self.assertEqual(output["decision"]["coverage"]["base_witness"], "b")
        self.assertEqual(output["decision"]["decision_basis"][0]["grade"], "D")
        self.assertEqual(output["decision"]["decision_basis"][0]["evidence_ids"], [])
        self.assertEqual(
            output["quorum_enforcement"]["rejected_base_witness"], "a"
        )
        self.assertFalse(output["publication_eligible"])

        corrected_attempt = copy.deepcopy(decision)
        corrected_attempt["status"] = "corrected"
        corrected_output = EvidenceFirstPipeline._finalize_output(
            self.chunk(),
            corrected_attempt,
            [],
            [],
            gate,
            "INVALID A DRAFT",
            "He has not come.",
        )
        self.assertEqual(corrected_output["final_status"], "human_review")
        self.assertFalse(corrected_output["automatic_acceptance_allowed"])

    def test_witness_uncertainty_cannot_disappear_without_review(self):
        decision = {
            "status": "accepted",
            "final_draft": "The heart remains pure.",
            "summary": "Selected witness A.",
            "coverage": {"all_clauses_accounted_for": True, "omissions_corrected": [],
                         "base_witness": "a", "applied_edits": []},
            "findings": [], "unresolved_issues": [], "human_review_requests": [],
            "evidence_requests": [], "decision_basis": [],
        }
        output = EvidenceFirstPipeline._finalize_output(
            self.chunk(), decision, [], [],
            {"quorum": "both_valid", "mode": "normal",
             "allowed_base_witnesses": ["a", "b"],
             "automatic_acceptance_allowed": True, "invalid_witnesses": []},
            "The heart remains pure.",
            "The heart remains [UNCERTAIN: broken word] pure.",
        )
        self.assertEqual(output["final_status"], "human_review")
        self.assertFalse(output["publication_eligible"])
        self.assertEqual(len(output["decision"]["uncertainty_disposition"]["dropped_markers"]), 1)

    def test_cumulative_small_edits_block_automatic_normal_quorum(self):
        chunk = self.chunk()
        chunk["target_latin"] = "venit"
        base = " ".join(["verbum"] * 200)
        decision = {
            "status": "corrected",
            "final_draft": "he came",
            "summary": "Many individually small corrections.",
            "coverage": {
                "all_clauses_accounted_for": True,
                "omissions_corrected": [],
                "base_witness": "a",
                "applied_edits": [
                    {
                        "old": " ".join(["verbum"] * 10),
                        "new": " ".join(["word"] * 10),
                        "reason": "fixture",
                        "evidence_ids": [],
                    }
                    for _ in range(10)
                ],
            },
            "findings": [],
            "unresolved_issues": [],
            "human_review_requests": [],
            "evidence_requests": [],
            "decision_basis": [],
        }
        output = EvidenceFirstPipeline._finalize_output(
            chunk,
            decision,
            [],
            [],
            {
                "quorum": "both_valid",
                "mode": "normal",
                "allowed_base_witnesses": ["a", "b"],
                "automatic_acceptance_allowed": True,
                "invalid_witnesses": [],
            },
            base,
            "other witness",
            [],
            {
                "max_words_per_edit": 48,
                "max_cumulative_words": 96,
                "max_base_replacement_ratio": 0.25,
            },
        )
        self.assertEqual(output["final_status"], "human_review")
        self.assertFalse(output["publication_eligible"])
        cumulative = next(
            item for item in output["final_checks"]["findings"]
            if item["check"] == "adjudicator_cumulative_edit_scope"
        )
        self.assertEqual(cumulative["severity"], "high")

        degraded = EvidenceFirstPipeline._finalize_output(
            chunk,
            decision,
            [],
            [],
            {
                "quorum": "single_valid_a",
                "mode": "degraded",
                "valid_witnesses": ["witness_a"],
                "invalid_witnesses": ["witness_b"],
                "allowed_base_witnesses": ["a"],
                "automatic_acceptance_allowed": False,
            },
            base,
            "invalid other witness",
            [],
            {
                "max_words_per_edit": 48,
                "max_cumulative_words": 96,
                "max_base_replacement_ratio": 0.25,
            },
        )
        self.assertEqual(degraded["final_status"], "human_review")
        self.assertFalse(degraded["publication_eligible"])
        self.assertFalse(degraded["automatic_acceptance_allowed"])

    def test_each_high_finding_requires_its_own_support_in_finalizer(self):
        decision = {
            "status": "corrected",
            "final_draft": "He did not come.",
            "summary": "One supported and one unsupported serious finding.",
            "coverage": {
                "all_clauses_accounted_for": True,
                "omissions_corrected": [],
                "base_witness": "a",
                "applied_edits": [],
            },
            "findings": [
                {
                    "latin": "electri",
                    "english": "electrum",
                    "type": "lexical",
                    "severity": "high",
                    "resolution": "Use electrum for electri.",
                    "reason": "The electri corpus receipt supports this finding.",
                    "evidence_ids": ["ev-electri"],
                },
                {
                    "latin": "Matthaei",
                    "english": "Matthew",
                    "type": "omission",
                    "severity": "high",
                    "resolution": "Restore a separate Matthew clause.",
                    "reason": "This distinct serious claim has no support.",
                    "evidence_ids": [],
                },
            ],
            "unresolved_issues": [],
            "human_review_requests": [],
            "evidence_requests": [],
            "decision_basis": [],
        }
        output = EvidenceFirstPipeline._finalize_output(
            {**self.chunk(), "target_latin": "electri Matthaei non venit"},
            decision,
            [
                {
                    "evidence_id": "ev-electri",
                    "request": {
                        "kind": "jerome_phrase",
                        "query": "electri",
                        "reason": "Resolve the electri lexical issue.",
                    },
                    "status": "found",
                    "evidence_class": "retrieved_evidence",
                    "results": [{"text": "electri"}],
                }
            ],
            [],
            {
                "quorum": "both_valid",
                "mode": "normal",
                "allowed_base_witnesses": ["a", "b"],
                "automatic_acceptance_allowed": True,
                "invalid_witnesses": [],
            },
            "He did not come.",
            "He has not come.",
        )
        support = output["decision"]["evidence_validation"]["finding_support"]
        self.assertTrue(support[0])
        self.assertFalse(support[1])
        self.assertEqual(output["final_status"], "human_review")
        self.assertFalse(output["publication_eligible"])
        self.assertTrue(
            any(
                item.get("latin") == "Matthaei"
                and "lacks either" in item.get("issue", "")
                for item in output["human_review_requests"]
            )
        )

    def test_audit_follows_final_dependency_chain_not_newer_orphan_stage(self):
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
            config = PipelineConfig(path=base.path, root=base.root, data=data)
            pipeline = EvidenceFirstPipeline(
                config, lexicon=FakeLexicon(), provider=FakeProvider()
            )
            chunk = self.chunk()
            pipeline.run_chunk(chunk)
            original = pipeline.assemble_audit(chunk)["stages"][
                "prosecutor_initial"
            ]

            orphan_key, orphan_material = pipeline.cache.key(
                stage="prosecutor_initial",
                chunk=chunk,
                pipeline_version=config.pipeline_version,
                schema_version=config.schema_version,
                prompt_version=config.prompt_version,
                inputs={"orphan": True},
            )
            orphan = stage_record(
                stage="prosecutor_initial",
                chunk_id=chunk["chunk_id"],
                cache_key=orphan_key,
                cache_material=orphan_material,
                pipeline_version=config.pipeline_version,
                schema_version=config.schema_version,
                prompt_version=config.prompt_version,
                status="complete",
                started_at=utc_now(),
                output={
                    "status": "no_issue_found",
                    "summary": "ORPHAN_SENTINEL",
                    "challenges": [],
                    "evidence_requests": [],
                },
            )
            orphan["execution_profile"] = "production"
            pipeline.cache.save(orphan)

            audit = pipeline.assemble_audit(chunk)
            self.assertEqual(audit["audit_lineage"]["mode"], "dependency_coherent")
            self.assertEqual(
                audit["stages"]["prosecutor_initial"]["cache_key"],
                original["cache_key"],
            )
            self.assertTrue(
                any(
                    (record.get("output") or {}).get("summary")
                    == "ORPHAN_SENTINEL"
                    for record in audit["stage_history"]
                )
            )

    def test_bounded_prosecutor_and_adjudicator_evidence_rounds_end_to_end(self):
        with tempfile.TemporaryDirectory() as directory:
            base = load_config()
            data = copy.deepcopy(base.data)
            cache = Path(directory) / "cache"
            concordance = Path(directory) / "concordance.jsonl"
            source = Path(directory) / "book1.txt"
            source.write_text(
                "Header\nLIBER PRIMUS.\n----[page 0001A]----\nnon venit.\n",
                encoding="utf-8",
            )
            data["paths"]["cache"] = str(cache)
            data["paths"]["concordance"] = str(concordance)
            data["source"]["books"] = {"1": str(source)}
            data["paths"]["artifacts"] = str(Path(directory) / "artifacts")
            config = PipelineConfig(path=base.path, root=base.root, data=data)
            build_concordance(config, books=[1], include_lemmas=False)
            build_retrieval_index(config)
            provider = EvidenceRequestingProvider()
            pipeline = EvidenceFirstPipeline(
                config,
                lexicon=FakeLexicon(),
                provider=provider,
            )
            result = pipeline.run_chunk(self.chunk())
            self.assertEqual(result["status"], "accepted")
            records = result["records"]
            self.assertEqual(
                records["research_prosecutor"]["output"]["mode"],
                "executed",
            )
            self.assertEqual(
                records["research_prosecutor"]["output"]["evidence"][0]["status"],
                "found",
            )
            self.assertEqual(
                records["prosecutor_grounded"]["output"]["status"],
                "grounded_challenge",
            )
            self.assertEqual(
                records["research_adjudicator"]["output"]["mode"], "executed"
            )
            self.assertEqual(
                records["research_adjudicator"]["output"]["evidence"][0]["status"],
                "found",
            )
            self.assertEqual(provider.prosecutor_calls, 2)
            self.assertEqual(provider.adjudicator_calls, 2)

            call_count = len(provider.calls)
            resumed = pipeline.run_chunk(self.chunk())
            self.assertEqual(resumed["status"], "accepted")
            self.assertEqual(len(provider.calls), call_count)

            forced = pipeline.run_chunk(
                self.chunk(), force_stage="research_adjudicator"
            )
            self.assertEqual(forced["status"], "accepted")
            # The forced receipt has a new retrieval timestamp/output digest,
            # so only its dependent final adjudicator call is invalidated.
            self.assertEqual(len(provider.calls), call_count + 1)
            self.assertEqual(provider.prosecutor_calls, 2)
            self.assertEqual(provider.adjudicator_calls, 3)
            archived = list(
                (cache / "stages" / "research_adjudicator" / "book01-test").glob(
                    "*.attempt-*.json"
                )
            )
            self.assertEqual(len(archived), 1)

    def test_zero_prosecutor_round_records_disabled_without_lookup(self):
        with tempfile.TemporaryDirectory() as directory:
            base = load_config()
            data = copy.deepcopy(base.data)
            data["paths"]["cache"] = str(Path(directory) / "cache")
            data["paths"]["concordance"] = str(
                Path(directory) / "missing-concordance.jsonl"
            )
            data.setdefault("evidence", {})
            data["evidence"]["prosecutor_research_rounds"] = 0
            data["evidence"]["adjudicator_research_rounds"] = 0
            config = PipelineConfig(path=base.path, root=base.root, data=data)
            provider = EvidenceRequestingProvider()
            pipeline = EvidenceFirstPipeline(
                config,
                lexicon=FakeLexicon(),
                provider=provider,
            )
            result = pipeline.run_chunk(
                self.chunk(), through="prosecutor_grounded"
            )
            research = result["records"]["research_prosecutor"]["output"]
            grounded = result["records"]["prosecutor_grounded"]["output"]
            self.assertEqual(research["mode"], "disabled_by_round_limit")
            self.assertEqual(research["evidence"], [])
            self.assertEqual(research["omitted_requests_count"], 1)
            self.assertEqual(grounded["status"], "unresolved")
            self.assertEqual(provider.prosecutor_calls, 1)

    def test_grounded_requires_evidence_without_requests_becomes_auditable_unresolved(self):
        with tempfile.TemporaryDirectory() as directory:
            base = load_config()
            data = copy.deepcopy(base.data)
            data["paths"]["cache"] = str(Path(directory) / "cache")
            data["paths"]["concordance"] = str(Path(directory) / "concordance.jsonl")
            data["source"]["books"] = {"1": str(Path(directory) / "book1.txt")}
            data["paths"]["artifacts"] = str(Path(directory) / "artifacts")
            (Path(directory) / "book1.txt").write_text(
                "Header\nLIBER PRIMUS.\n----[page 0001A]----\nnon venit.\n",
                encoding="utf-8",
            )
            config = PipelineConfig(path=base.path, root=base.root, data=data)
            build_concordance(config, books=[1], include_lemmas=False)
            build_retrieval_index(config)
            provider = EmptyGroundedRequestProvider()
            pipeline = EvidenceFirstPipeline(config, lexicon=FakeLexicon(), provider=provider)

            result = pipeline.run_chunk(self.chunk(), through="prosecutor_grounded")
            grounded_record = result["records"]["prosecutor_grounded"]
            grounded = grounded_record["output"]

            self.assertEqual(grounded_record["status"], "complete")
            self.assertEqual(grounded["status"], "unresolved")
            self.assertEqual(grounded["evidence_requests"], [])
            self.assertEqual(
                grounded["grounding_contract_correction"],
                {
                    "from_status": "requires_evidence",
                    "to_status": "unresolved",
                    "reason": "bounded_grounding_round_cannot_issue_new_requests",
                },
            )

    def test_grounded_malformed_evidence_request_remains_a_validation_failure(self):
        with tempfile.TemporaryDirectory() as directory:
            base = load_config()
            data = copy.deepcopy(base.data)
            data["paths"]["cache"] = str(Path(directory) / "cache")
            data["paths"]["concordance"] = str(Path(directory) / "concordance.jsonl")
            data["source"]["books"] = {"1": str(Path(directory) / "book1.txt")}
            data["paths"]["artifacts"] = str(Path(directory) / "artifacts")
            (Path(directory) / "book1.txt").write_text(
                "Header\nLIBER PRIMUS.\n----[page 0001A]----\nnon venit.\n",
                encoding="utf-8",
            )
            config = PipelineConfig(path=base.path, root=base.root, data=data)
            build_concordance(config, books=[1], include_lemmas=False)
            build_retrieval_index(config)
            provider = MalformedGroundedRequestProvider()
            result = EvidenceFirstPipeline(
                config, lexicon=FakeLexicon(), provider=provider
            ).run_chunk(self.chunk(), through="prosecutor_grounded")

            grounded_record = result["records"]["prosecutor_grounded"]
            self.assertEqual(result["failed_stage"], "prosecutor_grounded")
            self.assertEqual(grounded_record["status"], "failed")
            self.assertIn("evidence request", grounded_record["error"]["message"])
            self.assertNotIn(
                "grounding_contract_correction", grounded_record.get("output") or {}
            )

    def test_grounded_evidence_overflow_compacts_at_pipeline_boundary(self):
        with tempfile.TemporaryDirectory() as directory:
            base = load_config()
            config_data = copy.deepcopy(base.data)
            config_data["paths"]["cache"] = str(Path(directory) / "cache")
            config_data["paths"]["concordance"] = str(Path(directory) / "missing.jsonl")
            config_data["prosecutor_input_budget"] = {
                "max_prompt_utf8_bytes": 44000,
                "max_request_utf8_bytes": 44000,
                "max_estimated_prompt_tokens": 16000,
                "estimator_bytes_per_token": 2.75,
            }
            config = PipelineConfig(path=base.path, root=base.root, data=config_data)
            receipts = [
                {
                    "evidence_id": f"ev-overflow-{receipt_index}",
                    "request": {
                        "kind": "corpus_related",
                        "query": f"query {receipt_index}",
                        "reason": "retain this request context",
                    },
                    "requested_by": "prosecutor",
                    "retrieved_at": "2026-12-14T00:00:00Z",
                    "source_annotation_verified": False,
                    "textual_match_verified": False,
                    "status": "found",
                    "evidence_class": "related_corpus",
                    "retrieval_method": "fixture-index",
                    "results": [
                        {
                            "score": 1.0 - (result_index / 100),
                            "lexical_score": 0.5,
                            "latent_score": 0.5,
                            "index_digest": "b" * 64,
                            "match_kind": "related",
                            "text": f"source text {receipt_index}-{result_index} "
                            + ("context " * 65),
                            "source_unit_id": f"unit-{receipt_index}-{result_index}",
                            "book": 6,
                            "annotation_detail": f"edition note {receipt_index}-{result_index}",
                            "provenance": {
                                "corpus": "CSEL",
                                "work": "Cassian Institutes",
                                "edition_locator": f"CSEL-locus-{receipt_index}-{result_index}",
                                "source_unit_id": f"unit-{receipt_index}-{result_index}",
                            },
                        }
                        for result_index in range(8)
                    ],
                }
                for receipt_index in range(6)
            ]
            receipts.append({
                "evidence_id": "ev-glossary-analyses",
                "request": {
                    "kind": "glossary",
                    "query": " ".join(f"glossary-token-{i}" for i in range(8)),
                },
                "requested_by": "prosecutor",
                "status": "found",
                "evidence_class": "verified_evidence",
                "provenance": {"backend": "fixture-lexicon", "contract": "v1"},
                "results": [
                    {
                        "token": f"glossary-token-{analysis_index}",
                        "found": True,
                        "senses": [
                            {
                                "lemma": f"glossary-lemma-{analysis_index}",
                                "gloss": f"meaning {analysis_index}",
                            }
                        ],
                        "candidates": [
                            {
                                "lemma": f"glossary-candidate-{analysis_index}",
                                "pos": "n",
                                "inflection": f"case-{analysis_index}",
                            }
                        ],
                    }
                    for analysis_index in range(8)
                ],
            })
            provider = EvidenceRequestingProvider()
            pipeline = EvidenceFirstPipeline(
                config, lexicon=FakeLexicon(), provider=provider
            )
            pipeline._evidence = FixedReceiptEvidenceService(receipts)

            result = pipeline.run_chunk(self.chunk(), through="prosecutor_grounded")

            grounded_record = result["records"].get("prosecutor_grounded")
            self.assertIsNotNone(grounded_record, result)
            self.assertEqual(result["failed_stage"], None, grounded_record)
            self.assertEqual(grounded_record["status"], "complete")
            self.assertEqual(len(provider.grounded_prompts), 1)
            prompt = provider.grounded_prompts[0]
            self.assertEqual(len(provider.grounded_requests), 1)
            boundary_prompt, response_schema = provider.grounded_requests[0]
            self.assertEqual(boundary_prompt, prompt)
            self.assertIsInstance(response_schema, dict)
            for receipt_index in range(6):
                self.assertIn(f"ev-overflow-{receipt_index}", prompt)
            budget_receipt = grounded_record["provenance"][-1]["receipt"]
            self.assertTrue(budget_receipt["fits"], budget_receipt)
            self.assertEqual(
                budget_receipt["evidence_compaction"]["mode"],
                "redundant_result_metadata_removed",
            )
            self.assertGreater(
                budget_receipt["original"]["request_utf8_bytes"], 44000
            )
            self.assertEqual(
                [
                    entry["included_result_count"]
                    for entry in budget_receipt["evidence_compaction"]["receipts"]
                ],
                [8] * 7,
            )
            # The pipeline must preserve every result, including later ordered
            # lexical analyses that have no relevance ranking.
            for receipt_index in range(6):
                for result_index in range(8):
                    self.assertIn(
                        f'"source_unit_id":"unit-{receipt_index}-{result_index}"',
                        prompt,
                    )
                    self.assertIn(
                        f"source text {receipt_index}-{result_index}", prompt
                    )
            self.assertIn('"query":"query 0"', prompt)
            self.assertIn('"reason":"retain this request context"', prompt)
            self.assertIn('"source_annotation_verified":false', prompt)
            self.assertIn('"textual_match_verified":false', prompt)
            self.assertIn('"status":"found"', prompt)
            self.assertIn('"evidence_class":"related_corpus"', prompt)
            self.assertIn('"corpus":"CSEL"', prompt)
            self.assertIn('"work":"Cassian Institutes"', prompt)
            self.assertIn('"annotation_detail":"edition note 5-7"', prompt)
            self.assertIn('"edition_locator":"CSEL-locus-5-7"', prompt)
            self.assertIn('"backend":"fixture-lexicon"', prompt)
            self.assertNotIn("lexical_score", prompt)
            self.assertNotIn("latent_score", prompt)
            self.assertNotIn('"index_digest"', prompt)
            self.assertNotIn('"score":', prompt)
            self.assertIn("ev-glossary-analyses", prompt)
            for analysis_index in range(8):
                self.assertIn(f'"token":"glossary-token-{analysis_index}"', prompt)
                self.assertIn(f'"lemma":"glossary-lemma-{analysis_index}"', prompt)
                self.assertIn(
                    f'"gloss":"meaning {analysis_index}"', prompt
                )
                self.assertIn(
                    f'"lemma":"glossary-candidate-{analysis_index}"', prompt
                )
            self.assertLessEqual(
                budget_receipt["final"]["prompt_utf8_bytes"], 44000
            )
            self.assertLessEqual(
                budget_receipt["final"]["request_utf8_bytes"], 44000
            )
            # Independently measure the prompt and schema captured at the
            # provider boundary. Do not use the production budget receipt as
            # the oracle for whether the request that would be sent fits.
            boundary_prompt_bytes = len(boundary_prompt.encode("utf-8"))
            boundary_schema_bytes = len(
                json.dumps(
                    response_schema,
                    ensure_ascii=False,
                    separators=(",", ":"),
                    sort_keys=True,
                ).encode("utf-8")
            )
            self.assertLessEqual(boundary_prompt_bytes, 44000)
            independently_measured_request_bytes = (
                boundary_prompt_bytes + boundary_schema_bytes
            )
            self.assertLessEqual(
                independently_measured_request_bytes, 44000
            )
            self.assertEqual(
                budget_receipt["final"]["request_utf8_bytes"],
                independently_measured_request_bytes,
            )
            self.assertLessEqual(
                budget_receipt["final"]["estimated_prompt_tokens"], 16000
            )

    def test_grounded_evidence_that_cannot_fit_fails_before_grounded_call(self):
        with tempfile.TemporaryDirectory() as directory:
            base = load_config()
            config_data = copy.deepcopy(base.data)
            config_data["paths"]["cache"] = str(Path(directory) / "cache")
            config_data["paths"]["concordance"] = str(Path(directory) / "missing.jsonl")
            config_data["prosecutor_input_budget"] = {
                "max_prompt_utf8_bytes": 9000,
                "max_request_utf8_bytes": 9000,
                "max_estimated_prompt_tokens": 4000,
                "estimator_bytes_per_token": 2.75,
            }
            config = PipelineConfig(path=base.path, root=base.root, data=config_data)
            receipts = [{
                "evidence_id": "ev-unfit",
                "request": {"kind": "glossary", "query": "required Latin analysis"},
                "status": "found",
                "evidence_class": "verified_evidence",
                "results": [
                    {
                        "token": f"unfit-token-{analysis_index}",
                        "found": True,
                        "senses": [{
                            "lemma": f"unfit-lemma-{analysis_index}",
                            "gloss": "required lexical evidence " * 100,
                        }],
                        "candidates": [],
                    }
                    for analysis_index in range(8)
                ],
            }]
            provider = EvidenceRequestingProvider()
            pipeline = EvidenceFirstPipeline(
                config, lexicon=FakeLexicon(), provider=provider
            )
            pipeline._evidence = FixedReceiptEvidenceService(receipts)

            result = pipeline.run_chunk(self.chunk(), through="prosecutor_grounded")

            grounded_record = result["records"].get("prosecutor_grounded")
            self.assertIsNotNone(grounded_record, result)
            self.assertEqual(result["failed_stage"], "prosecutor_grounded")
            self.assertEqual(grounded_record["status"], "failed")
            self.assertFalse(grounded_record["output"]["input_budget"]["fits"])
            self.assertEqual(
                grounded_record["output"]["input_budget"]["evidence_compaction"]["receipts"][0]["original_result_count"],
                8,
            )
            self.assertEqual(
                grounded_record["output"]["input_budget"]["evidence_compaction"]["receipts"][0]["included_result_count"],
                8,
            )
            self.assertEqual(
                grounded_record["output"]["input_budget"]["evidence_compaction"]["mode"],
                "redundant_result_metadata_removed",
            )
            self.assertEqual(provider.grounded_prompts, [])
            self.assertEqual(grounded_record["provider_attempts"], [])

    def test_grounded_byte_and_token_limits_fail_independently(self):
        # Keep one dimension permissive in each subcase so the failure proves
        # the other configured limit is enforced at the real pipeline boundary.
        cases = (
            {
                "name": "request byte limit",
                "budget": {
                    "max_prompt_utf8_bytes": 100000,
                    "max_request_utf8_bytes": 15000,
                    "max_estimated_prompt_tokens": 50000,
                    "estimator_bytes_per_token": 1000000,
                },
                "expected_overflow": "request_utf8_bytes",
                "expected_limit": "max_request_utf8_bytes",
                "expected_non_overflow": "estimated_prompt_tokens",
                "expected_non_overflow_limit": "max_estimated_prompt_tokens",
            },
            {
                "name": "estimated token limit",
                "budget": {
                    "max_prompt_utf8_bytes": 100000,
                    "max_request_utf8_bytes": 100000,
                    # Keep the initial prosecutor request admissible, while the
                    # long retrieved query makes the grounded request exceed
                    # this independent token cap.
                    "max_estimated_prompt_tokens": 1000,
                    "estimator_bytes_per_token": 1000000,
                },
                "expected_overflow": "estimated_prompt_tokens",
                "expected_limit": "max_estimated_prompt_tokens",
                "expected_non_overflow": "request_utf8_bytes",
                "expected_non_overflow_limit": "max_request_utf8_bytes",
            },
        )
        for case in cases:
            with self.subTest(case=case["name"]), tempfile.TemporaryDirectory() as directory:
                base = load_config()
                config_data = copy.deepcopy(base.data)
                config_data["paths"]["cache"] = str(Path(directory) / "cache")
                config_data["paths"]["concordance"] = str(Path(directory) / "missing.jsonl")
                config_data["prosecutor_input_budget"] = case["budget"]
                config = PipelineConfig(path=base.path, root=base.root, data=config_data)
                receipts = [{
                    "evidence_id": f"ev-{case['name']}",
                    "request": {"query": "required source query " + ("detail " * 1800)},
                    "status": "found",
                    "evidence_class": "related_corpus",
                    "results": [],
                }]
                provider = EvidenceRequestingProvider()
                pipeline = EvidenceFirstPipeline(
                    config, lexicon=FakeLexicon(), provider=provider
                )
                pipeline._evidence = FixedReceiptEvidenceService(receipts)

                result = pipeline.run_chunk(
                    self.chunk(), through="prosecutor_grounded"
                )

                grounded_record = result["records"].get("prosecutor_grounded")
                self.assertIsNotNone(grounded_record, result)
                self.assertEqual(result["failed_stage"], "prosecutor_grounded")
                self.assertEqual(grounded_record["status"], "failed")
                measurement = grounded_record["output"]["input_budget"]["final"]
                limits = grounded_record["output"]["input_budget"]["limits"]
                self.assertGreater(
                    measurement[case["expected_overflow"]],
                    limits[case["expected_limit"]],
                )
                self.assertLessEqual(
                    measurement[case["expected_non_overflow"]],
                    limits[case["expected_non_overflow_limit"]],
                )
                self.assertLessEqual(
                    measurement["prompt_utf8_bytes"],
                    limits["max_prompt_utf8_bytes"],
                )
                self.assertEqual(provider.grounded_prompts, [])
                self.assertEqual(grounded_record["provider_attempts"], [])

    def test_source_annotations_reach_review_prompt_but_not_blind_witness(self):
        chunk = self.chunk()
        chunk["annotations"] = [{
            "annotation_id": "book01-test-ann-001",
            "type": "source_note",
            "content": "editorial-only wording",
            "source_unit_id": "book01-test",
            "clean_offset": 0,
        }]
        prompt = budgeted_prosecutor_prompt(
            chunk,
            {"sentences": [], "intrinsic_ambiguity": [], "context_dependent": [], "unverified_analyses": []},
            {"flags": []},
            {"findings": []},
            "He did not come.",
            "He has not come.",
            max_evidence_requests=2,
            budget={"max_prompt_utf8_bytes": 44000, "max_request_utf8_bytes": 44000, "max_estimated_prompt_tokens": 16000, "estimator_bytes_per_token": 2.75},
        )
        self.assertIsNotNone(prompt.prompt)
        self.assertIn("editorial-only wording", prompt.prompt)
        witness = witness_prompt(chunk)
        self.assertIn("non venit", witness)
        self.assertNotIn("editorial-only wording", witness)

    def test_source_annotations_reach_adjudicator_prompt_as_editorial_context(self):
        chunk = self.chunk()
        chunk["annotations"] = [{
            "annotation_id": "book01-test-ann-001",
            "type": "source_uncertainty",
            "marker": "unclear",
            "attributes": {"reason": "damage"},
            "content": "uncertain reading",
            "source_unit_id": "book01-test",
            "clean_offset": 4,
            "clean_end": 4,
        }]
        result = budgeted_adjudicator_prompt(
            chunk,
            "Witness A.",
            "Witness B.",
            {"sentences": [], "intrinsic_ambiguity": [], "context_dependent": [], "unverified_analyses": []},
            {"flags": []},
            {"findings": []},
            {"status": "no_issue_found", "challenges": [], "evidence_requests": []},
            [],
            response_schema=adjudication_schema(),
            budget={
                "max_prompt_utf8_bytes": 45000,
                "max_request_utf8_bytes": 52000,
                "max_estimated_prompt_tokens": 15000,
                "estimator_bytes_per_token": 3.0,
            },
        )

        self.assertTrue(result.fits, result.receipt)
        self.assertIn("EDITORIAL SOURCE CONTEXT", result.prompt or "")
        self.assertIn('"source_unit_id": "book01-test"', result.prompt or "")
        self.assertIn('"reason": "damage"', result.prompt or "")
        self.assertIn("uncertain reading", result.prompt or "")

    def test_grounded_prosecutor_prompt_keeps_source_annotations_as_editorial_clues(self):
        chunk = self.chunk()
        chunk["annotations"] = [{
            "annotation_id": "book01-test-ann-001",
            "type": "source_note",
            "marker": "note",
            "attributes": {"type": "footnote"},
            "content": "variant reading in the edition",
            "source_unit_id": "book01-test",
            "clean_offset": 4,
        }]

        prompt = grounded_prosecutor_prompt(
            chunk,
            {"status": "challenge", "challenges": [], "evidence_requests": []},
            [],
        )

        self.assertIn("EDITORIAL SOURCE CONTEXT (not Cassian's running text or independent proof)", prompt)
        self.assertIn("variant reading in the edition", prompt)
        self.assertIn('"source_unit_id":"book01-test"', prompt)

    def test_source_annotation_over_budget_fails_before_grounded_prosecutor_call(self):
        with tempfile.TemporaryDirectory() as directory:
            base = load_config()
            data = copy.deepcopy(base.data)
            data.setdefault("evidence", {})
            data["evidence"]["prosecutor_research_rounds"] = 1
            data["evidence"]["adjudicator_research_rounds"] = 0
            data["paths"]["cache"] = str(Path(directory) / "cache")
            data["paths"]["concordance"] = str(Path(directory) / "concordance.jsonl")
            data["source"]["books"] = {"1": str(Path(directory) / "book1.txt")}
            data["paths"]["artifacts"] = str(Path(directory) / "artifacts")
            (Path(directory) / "book1.txt").write_text(
                "Header\nLIBER PRIMUS.\n----[page 0001A]----\nnon venit.\n",
                encoding="utf-8",
            )
            data["prosecutor_input_budget"] = {
                "max_prompt_utf8_bytes": 9000,
                "max_request_utf8_bytes": 8000,
                "max_estimated_prompt_tokens": 4000,
                "estimator_bytes_per_token": 2.75,
            }
            config = PipelineConfig(path=base.path, root=base.root, data=data)
            build_concordance(config, books=[1], include_lemmas=False)
            build_retrieval_index(config)
            provider = EvidenceRequestingProvider()
            chunk = self.chunk()
            chunk["annotations"] = [{
                "annotation_id": "book01-test-ann-001",
                "type": "source_note",
                "marker": "note",
                "attributes": {"type": "footnote"},
                "content": "critical apparatus " * 220,
                "source_unit_id": "book01-test",
                "clean_offset": 0,
            }]

            result = EvidenceFirstPipeline(
                config, lexicon=FakeLexicon(), provider=provider
            ).run_chunk(chunk, through="prosecutor_grounded")

            self.assertEqual(
                result["failed_stage"],
                "prosecutor_grounded",
                result["records"].get("prosecutor_grounded"),
            )
            failed = result["records"]["prosecutor_grounded"]
            self.assertEqual(
                failed["error"]["category"],
                "grounded_prosecutor_input_budget_exceeded",
            )
            self.assertFalse(failed["output"]["input_budget"]["fits"])
            self.assertEqual(
                failed["output"]["input_budget"]["included"]["annotations"], 1
            )
            self.assertEqual(provider.prosecutor_calls, 1)
            self.assertEqual(failed["provider_attempts"], [])
            self.assertEqual(
                failed["provenance"][-1]["provider_called"], False
            )

    def test_source_annotation_over_budget_fails_before_adjudicator_provider_call(self):
        with tempfile.TemporaryDirectory() as directory:
            base = load_config()
            data = copy.deepcopy(base.data)
            data.setdefault("evidence", {})
            data["evidence"]["prosecutor_research_rounds"] = 0
            data["evidence"]["adjudicator_research_rounds"] = 0
            data["paths"]["cache"] = str(Path(directory) / "cache")
            data["paths"]["concordance"] = str(Path(directory) / "missing.jsonl")
            data["adjudicator_input_budget"] = {
                "max_prompt_utf8_bytes": 5000,
                "max_request_utf8_bytes": 7000,
                "max_estimated_prompt_tokens": 1800,
                "estimator_bytes_per_token": 3.0,
            }
            config = PipelineConfig(path=base.path, root=base.root, data=data)
            provider = FakeProvider()
            chunk = self.chunk()
            chunk["annotations"] = [{
                "annotation_id": "book01-test-ann-001",
                "type": "source_note",
                "content": "critical apparatus " * 500,
                "source_unit_id": "book01-test",
                "clean_offset": 0,
            }]

            result = EvidenceFirstPipeline(
                config, lexicon=FakeLexicon(), provider=provider
            ).run_chunk(chunk)

            self.assertEqual(result["failed_stage"], "adjudicator_initial")
            failed = result["records"]["adjudicator_initial"]
            self.assertEqual(
                failed["error"]["category"], "adjudicator_input_budget_exceeded"
            )
            self.assertFalse(failed["output"]["input_budget"]["fits"])
            self.assertNotIn("adjudicator", provider.calls)
            self.assertEqual(failed["provider_attempts"], [])

    def test_source_annotation_over_budget_fails_before_prosecutor_provider_call(self):
        with tempfile.TemporaryDirectory() as directory:
            base = load_config()
            data = copy.deepcopy(base.data)
            data.setdefault("evidence", {})
            data["evidence"]["prosecutor_research_rounds"] = 0
            data["evidence"]["adjudicator_research_rounds"] = 0
            data["paths"]["cache"] = str(Path(directory) / "cache")
            data["paths"]["concordance"] = str(Path(directory) / "missing.jsonl")
            data["prosecutor_input_budget"] = {
                "max_prompt_utf8_bytes": 3000,
                "max_request_utf8_bytes": 4000,
                "max_estimated_prompt_tokens": 1500,
                "estimator_bytes_per_token": 2.75,
            }
            config = PipelineConfig(path=base.path, root=base.root, data=data)
            provider = FakeProvider()
            chunk = self.chunk()
            chunk["annotations"] = [{
                "annotation_id": "book01-test-ann-001",
                "type": "source_note",
                "content": "critical apparatus " * 800,
                "source_unit_id": "book01-test",
                "clean_offset": 0,
            }]

            result = EvidenceFirstPipeline(
                config, lexicon=FakeLexicon(), provider=provider
            ).run_chunk(chunk, through="prosecutor_initial")

            self.assertEqual(result["failed_stage"], "prosecutor_initial")
            failed = result["records"]["prosecutor_initial"]
            self.assertEqual(
                failed["error"]["category"], "prosecutor_input_budget_exceeded"
            )
            self.assertFalse(failed["output"]["input_budget"]["fits"])
            self.assertNotIn("prosecutor", provider.calls)
            self.assertEqual(failed["provider_attempts"], [])

    def test_annotation_only_source_change_reuses_blind_witness_results(self):
        with tempfile.TemporaryDirectory() as directory:
            base = load_config()
            data = copy.deepcopy(base.data)
            data["paths"]["cache"] = str(Path(directory) / "cache")
            data["paths"]["concordance"] = str(Path(directory) / "concordance.jsonl")
            data["source"]["books"] = {"1": str(Path(directory) / "book1.txt")}
            data["paths"]["artifacts"] = str(Path(directory) / "artifacts")
            (Path(directory) / "book1.txt").write_text(
                "Header\nLIBER PRIMUS.\n----[page 0001A]----\nnon venit.\n",
                encoding="utf-8",
            )
            config = PipelineConfig(path=base.path, root=base.root, data=data)
            build_concordance(config, books=[1], include_lemmas=False)
            build_retrieval_index(config)
            provider = FakeProvider()
            pipeline = EvidenceFirstPipeline(config, lexicon=FakeLexicon(), provider=provider)
            original = self.chunk()
            pipeline.run_chunk(original, through="prosecutor_initial")
            first_witness_calls = provider.calls.count("witness_a")
            first_prosecutor_calls = provider.calls.count("prosecutor")

            updated = copy.deepcopy(original)
            updated["annotations"] = [{
                "annotation_id": "book01-test-ann-001",
                "type": "source_note",
                "content": "new note",
                "source_unit_id": "book01-test",
                "clean_offset": 0,
            }]
            pipeline.run_chunk(updated, through="prosecutor_initial")

            self.assertEqual(provider.calls.count("witness_a"), first_witness_calls)
            self.assertEqual(
                provider.calls.count("prosecutor"), first_prosecutor_calls + 1
            )

    def test_evidence_execution_error_fails_stage_and_preserves_receipt(self):
        with tempfile.TemporaryDirectory() as directory:
            base = load_config()
            data = copy.deepcopy(base.data)
            data["paths"]["cache"] = str(Path(directory) / "cache")
            concordance = Path(directory) / "concordance.jsonl"
            data["paths"]["concordance"] = str(concordance)
            data["source"]["books"] = {"1": str(Path(directory) / "book1.txt")}
            data["paths"]["artifacts"] = str(Path(directory) / "artifacts")
            # Write minimal source for concordance building
            (Path(directory) / "book1.txt").write_text(
                "Header\nLIBER PRIMUS.\n----[page 0001A]----\nnon venit.\n",
                encoding="utf-8",
            )
            config = PipelineConfig(path=base.path, root=base.root, data=data)
            build_concordance(config, books=[1], include_lemmas=False)
            build_retrieval_index(config)
            provider = EvidenceRequestingProvider()
            pipeline = EvidenceFirstPipeline(
                config,
                lexicon=FakeLexicon(),
                provider=provider,
            )
            pipeline.evidence.concordance = ExplodingConcordance()  # type: ignore[assignment]
            result = pipeline.run_chunk(
                self.chunk(), through="research_prosecutor"
            )
            self.assertEqual(result["status"], "incomplete")
            self.assertEqual(result["failed_stage"], "research_prosecutor")
            failed = result["records"]["research_prosecutor"]
            self.assertEqual(failed["status"], "failed")
            self.assertEqual(
                failed["error"]["category"], "evidence_retrieval_failed"
            )
            self.assertEqual(failed["output"]["evidence"][0]["status"], "error")
            self.assertIn(
                "fixture concordance read failure",
                failed["output"]["evidence"][0]["message"],
            )

    def test_smoke_profile_is_lightweight_and_isolated_from_production_audit(self):
        with tempfile.TemporaryDirectory() as directory:
            base = load_config()
            data = copy.deepcopy(base.data)
            data.setdefault("evidence", {})
            data["evidence"]["prosecutor_research_rounds"] = 0
            data["evidence"]["adjudicator_research_rounds"] = 0
            data["paths"]["cache"] = str(Path(directory) / "cache")
            data["paths"]["concordance"] = str(Path(directory) / "missing.jsonl")
            config = PipelineConfig(path=base.path, root=base.root, data=data)
            smoke = config.model("prosecutor", profile="smoke")
            production = config.model("prosecutor")
            self.assertEqual(smoke.model, "qwen3.5:9b")
            self.assertIsNone(smoke.fallback)
            self.assertNotEqual(smoke.cache_identity(), production.cache_identity())

            pipeline = EvidenceFirstPipeline(
                config,
                lexicon=FakeLexicon(),
                provider=FakeProvider(),
                model_profile="smoke",
            )
            pipeline.run_chunk(self.chunk())
            smoke_audit = pipeline.assemble_audit(self.chunk())
            production_audit = pipeline.assemble_audit(
                self.chunk(), profile="production"
            )
            self.assertEqual(smoke_audit["final_status"], "accepted")
            self.assertEqual(smoke_audit["execution_profile"], "smoke")
            self.assertEqual(production_audit["final_status"], "incomplete")

    def test_invalid_live_shape_is_cached_as_failure_with_raw_response(self):
        with tempfile.TemporaryDirectory() as directory:
            base = load_config()
            data = copy.deepcopy(base.data)
            data["paths"]["cache"] = str(Path(directory) / "cache")
            data["paths"]["concordance"] = str(Path(directory) / "missing.jsonl")
            config = PipelineConfig(path=base.path, root=base.root, data=data)
            pipeline = EvidenceFirstPipeline(
                config,
                lexicon=FakeLexicon(),
                provider=InvalidStructuralProvider(),
            )
            result = pipeline.run_chunk(self.chunk(), through="structural_parse")
            self.assertEqual(result["status"], "incomplete")
            failed = result["records"]["structural_parse"]
            self.assertEqual(failed["status"], "failed")
            self.assertEqual(failed["error"]["category"], "invalid_model_output")
            self.assertEqual(failed["raw_response"], '{"sentences": [')

    def test_observed_token_limit_failure_is_classified_as_truncation(self):
        with tempfile.TemporaryDirectory() as directory:
            base = load_config()
            data = copy.deepcopy(base.data)
            data["paths"]["cache"] = str(Path(directory) / "cache")
            data["paths"]["concordance"] = str(Path(directory) / "missing.jsonl")
            config = PipelineConfig(path=base.path, root=base.root, data=data)
            pipeline = EvidenceFirstPipeline(
                config,
                lexicon=FakeLexicon(),
                provider=ObservedLimitTruncationProvider(),
            )
            result = pipeline.run_chunk(self.chunk(), through="structural_parse")
            failed = result["records"]["structural_parse"]
            self.assertEqual(failed["status"], "failed")
            self.assertEqual(failed["error"]["category"], "output_truncated")
            self.assertIn("5200 generated tokens", failed["error"]["message"])
            self.assertTrue(failed["raw_response"].rstrip().endswith('"idioms": [],'))


if __name__ == "__main__":
    unittest.main()
