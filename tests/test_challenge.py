from __future__ import annotations

import copy
import json
import tempfile
import unittest
from pathlib import Path

from glossary import MorphologicalCandidate, Sense, WordAnalysis
from interpres.challenge import challenge_metrics, run_challenges
from interpres.challenge import load_challenges
from interpres.config import PipelineConfig, load_config
from interpres.evidence import build_concordance, build_retrieval_index
from interpres.providers import ProviderCallError, ProviderResponse


class ChallengeLexicon:
    backend_name = "challenge_fixture_lexicon"
    contract_version = "challenge-fixture/v1"

    def analyze_word(self, word: str) -> WordAnalysis:
        return WordAnalysis(
            token=word,
            senses=[Sense(lemma=word, pos="x", gloss=word)],
            candidates=[MorphologicalCandidate(lemma=word, pos="x")],
            found=True,
        )


class StagedChallengeProvider:
    def __init__(self):
        self.calls: list[str] = []
        self.prompts: list[str] = []

    def chat(
        self,
        spec,
        prompt: str,
        *,
        json_mode: bool,
        response_schema=None,
    ) -> ProviderResponse:
        self.calls.append(spec.role)
        self.prompts.append(prompt)
        if spec.role in {"witness_a", "witness_b"}:
            raise AssertionError("challenge candidate injection did not intercept witness")
        if spec.role == "structural_parser":
            value = {
                "sentences": [
                    {
                        "id": 1,
                        "verbs": [],
                        "subject": {"text": "cor meum", "uncertain": False},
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
        elif spec.role == "prosecutor":
            value = {
                "status": "grounded_challenge",
                "summary": "The candidate reverses the visible lexical polarity.",
                "challenges": [
                    {
                        "latin": "concaluit",
                        "type": "lexical",
                        "severity": "high",
                        "witness_target": "both",
                        "claim": "Both frozen candidates render heating as cooling.",
                        "visible_basis": "The supplied lexical evidence contradicts cold.",
                        "requires_external_evidence": False,
                    }
                ],
                "evidence_requests": [],
            }
        elif spec.role == "adjudicator":
            value = {
                "status": "corrected",
                "base_witness": "a",
                "edits": [
                    {
                        "old": "cold",
                        "new": "hot",
                        "reason": "Correct the visible polarity reversal.",
                        "evidence_ids": [],
                    }
                ],
                "summary": "The agreed candidate contained a lexical reversal.",
                "coverage": {
                    "all_clauses_accounted_for": True,
                    "omissions_corrected": [],
                },
                "findings": [
                    {
                        "latin": "concaluit",
                        "english": "grew hot",
                        "type": "lexical",
                        "severity": "high",
                        "resolution": "corrected",
                        "reason": "Visible lexical evidence defeats witness agreement.",
                        "evidence_ids": [],
                    }
                ],
                "unresolved_issues": [],
                "human_review_requests": [],
                "evidence_requests": [],
                "decision_basis": [
                    {
                        "grade": "A",
                        "claim": "The visible lexical candidate supports heat.",
                        "evidence_ids": [],
                    }
                ],
            }
        else:
            raise AssertionError(spec.role)
        return ProviderResponse(
            content=json.dumps(value),
            seconds=0.01,
            used_model=spec.cache_identity(),
            attempts=[{"provider": "fixture", "outcome": "complete"}],
            fallback_used=False,
        )


class SemanticChallengeProvider:
    """Control only the reviewer boundary; exercise the real challenge runner."""

    def __init__(
        self,
        findings_by_candidate: dict[str, list[dict[str, str]]] | None = None,
        unresolved_candidates: set[str] | None = None,
        failing_candidates: set[str] | None = None,
    ):
        self.findings_by_candidate = findings_by_candidate or {}
        self.unresolved_candidates = unresolved_candidates or set()
        self.failing_candidates = failing_candidates or set()

    def chat(
        self, spec, prompt: str, *, json_mode: bool, response_schema=None
    ) -> ProviderResponse:
        if spec.role != "prosecutor":
            raise AssertionError(f"unexpected reviewer role: {spec.role}")
        candidate = next(
            (
                candidate
                for candidate in (
                    set(self.findings_by_candidate)
                    | self.unresolved_candidates
                    | self.failing_candidates
                )
                if f"<<<\n{candidate}\n" in prompt
            ),
            None,
        )
        if candidate in self.failing_candidates:
            raise ProviderCallError(
                "fixture provider outage", category="provider_failure", attempts=[]
            )
        if candidate in self.unresolved_candidates:
            value = {"status": "unresolved", "findings": []}
        else:
            findings = self.findings_by_candidate.get(candidate, [])
            value = {
                "status": "issue_found" if findings else "no_issue_found",
                "findings": findings,
            }
        return ProviderResponse(
            content=json.dumps(value),
            seconds=0.01,
            used_model={"provider": "fixture", "model": "semantic-review-contract"},
            attempts=[{"provider": "fixture", "outcome": "complete"}],
            fallback_used=False,
        )


class ChallengePipelineTest(unittest.TestCase):
    def test_cassian_syntax_cases_are_cited_paired_and_reported_provider_free(self):
        project_root = Path(__file__).resolve().parents[1]
        challenge_path = (
            project_root
            / "projects"
            / "cassian-institutes"
            / "challenges"
            / "challenge_set.jsonl"
        )
        cases = load_challenges(challenge_path)
        by_id = {case["case_id"]: case for case in cases}
        targets = {
            "secundum_certamen": "omission",
            "utrisque_pariter_dimicantibus": "subject_object",
            "nullius_vitii_triumphus": "meaning_shift",
        }
        self.assertEqual(len(cases), 6)
        source_markers = {
            "secundum_certamen": "Secundum nobis traditione patrum",
            "utrisque_pariter_dimicantibus": "utrisque pariter dimicantibus",
            "nullius_vitii_triumphus": "nullius penitus uitii",
        }
        reviewed_candidates = {
            "cassian_book06_second_struggle_omitted": (
                "Following the tradition of the fathers, our struggle against the spirit of fornication is longer and more prolonged than the others.",
                False,
            ),
            "cassian_book06_second_struggle_faithful_control": (
                "According to the tradition of the fathers, our second struggle is against the spirit of fornication, longer and more prolonged than the others.",
                True,
            ),
            "cassian_book06_ablative_absolute_agent_error": (
                "Thus it cannot be overcome unless both are fought together.",
                False,
            ),
            "cassian_book06_ablative_absolute_faithful_control": (
                "Thus it cannot be overcome unless both fight together.",
                True,
            ),
            "cassian_book06_genitive_relationship_error": (
                "Without true humility, no vice could ever achieve victory.",
                False,
            ),
            "cassian_book06_genitive_relationship_faithful_control": (
                "Without true humility, victory over any vice could never be won.",
                True,
            ),
        }
        self.assertEqual(set(by_id), set(reviewed_candidates))
        for case_id, (candidate, is_control) in reviewed_candidates.items():
            self.assertEqual(by_id[case_id]["candidate_english"], candidate)
            self.assertEqual(by_id[case_id]["clean"], is_control)
        self.assertEqual(
            by_id["cassian_book06_second_struggle_omitted"]["evaluation_target"]["relationship"],
            "secundum is the nominative neuter adjective agreeing with certamen: the struggle is second in the sequence of vices; traditione patrum is an ablative phrase",
        )
        self.assertEqual(
            by_id["cassian_book06_ablative_absolute_agent_error"]["evaluation_target"]["relationship"],
            "the ablative absolute presents both parties as agents fighting together, not as the objects of a passive fight",
        )
        self.assertEqual(
            by_id["cassian_book06_genitive_relationship_error"]["evaluation_target"]["relationship"],
            "vitii is the target of triumphus (victory over vice), not the agent or possessor of victory",
        )
        for construction_id, error_type in targets.items():
            pair = [
                case
                for case in cases
                if case["evaluation_target"]["construction_id"] == construction_id
            ]
            self.assertEqual(len(pair), 2)
            self.assertEqual(
                {case["evaluation_target"]["error_type"] for case in pair},
                {error_type},
            )
            self.assertEqual({case["clean"] for case in pair}, {False, True})
            for case in pair:
                self.assertTrue(case["source"]["citation"].startswith("CSEL 17,"))
                self.assertIn("De institutis VI.1.1", case["source"]["citation"])
                self.assertIn("source_text", case)
                self.assertIn(source_markers[construction_id], case["source_text"])

        corrupted_case = copy.deepcopy(by_id["cassian_book06_second_struggle_omitted"])
        corrupted_case["evaluation_target"]["error_type"] = "subject_object"
        with tempfile.TemporaryDirectory() as directory:
            corrupted_path = Path(directory) / "invalid-challenge.jsonl"
            corrupted_path.write_text(json.dumps(corrupted_case) + "\n", encoding="utf-8")
            with self.assertRaisesRegex(ValueError, "expected_error_types must include"):
                load_challenges(corrupted_path)

        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            base = load_config()
            data = copy.deepcopy(base.data)
            data["paths"]["challenge_set"] = str(challenge_path)
            data["paths"]["challenge_results"] = str(root / "results.jsonl")
            data["paths"]["artifacts"] = str(root / "artifacts")
            data["paths"]["cache"] = str(root / "cache")
            config = PipelineConfig(path=base.path, root=base.root, data=data)

            results = run_challenges(
                config,
                lexicon=ChallengeLexicon(),
                deterministic_only=True,
            )

        results_by_id = {item["case_id"]: item for item in results}
        for case in cases:
            reported = results_by_id[case["case_id"]]["syntax_evaluation"]
            self.assertEqual(reported["construction_id"], case["evaluation_target"]["construction_id"])
            self.assertEqual(reported["provider_mode"], "provider_free")
            if case["clean"]:
                self.assertEqual(reported["outcome"], "no_deterministic_flags")
            else:
                self.assertEqual(reported["outcome"], "missed")

    def test_provider_backed_review_outcomes_are_reported_by_the_real_runner(self):
        project_root = Path(__file__).resolve().parents[1]
        challenge_path = (
            project_root
            / "projects"
            / "cassian-institutes"
            / "challenges"
            / "challenge_set.jsonl"
        )
        cases = load_challenges(challenge_path)
        wrong_candidates = {
            (
                "Following the tradition of the fathers, our struggle against "
                "the spirit of fornication is longer and more prolonged than the others."
            ): "omission",
            "Thus it cannot be overcome unless both are fought together.": "subject_object",
            "Without true humility, no vice could ever achieve victory.": "meaning_shift",
        }
        findings = {
            candidate: [
                {
                    "latin": next(
                        case["source_text"]
                        for case in cases
                        if case["candidate_english"] == candidate
                    ),
                    "english": candidate,
                    "type": error_type,
                    "severity": "high",
                    "reason": "The English reverses the independently recorded syntactic relationship.",
                }
            ]
            for candidate, error_type in wrong_candidates.items()
        }
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            base = load_config()
            data = copy.deepcopy(base.data)
            data["paths"]["challenge_set"] = str(challenge_path)
            data["paths"]["challenge_results"] = str(root / "results.jsonl")
            data["paths"]["artifacts"] = str(root / "artifacts")
            data["paths"]["cache"] = str(root / "cache")
            config = PipelineConfig(path=base.path, root=base.root, data=data)
            results = run_challenges(
                config,
                lexicon=ChallengeLexicon(),
                provider=SemanticChallengeProvider(findings_by_candidate=findings),
            )

            by_id = {result["case_id"]: result for result in results}
            for case in cases:
                syntax = by_id[case["case_id"]]["syntax_evaluation"]
                self.assertEqual(syntax["provider_mode"], "provider_backed")
                self.assertEqual(
                    syntax["outcome"],
                    "control_passed" if case["clean"] else "detected",
                )

            # A clean candidate with a reviewer finding is an observable false flag.
            control = cases[1]
            false_flag_provider = SemanticChallengeProvider(
                findings_by_candidate={
                    control["candidate_english"]: [
                        {
                            "latin": control["source_text"],
                            "english": control["candidate_english"],
                            "type": "meaning_shift",
                            "severity": "low",
                            "reason": "Fixture for false-flag reporting.",
                        }
                    ]
                }
            )
            data["paths"]["challenge_set"] = str(root / "control.jsonl")
            (root / "control.jsonl").write_text(json.dumps(control) + "\n", encoding="utf-8")
            control_result = run_challenges(
                config, lexicon=ChallengeLexicon(), provider=false_flag_provider
            )[0]
            self.assertEqual(control_result["syntax_evaluation"]["outcome"], "false_flag")

            unresolved = cases[0]
            data["paths"]["challenge_set"] = str(root / "unresolved.jsonl")
            (root / "unresolved.jsonl").write_text(json.dumps(unresolved) + "\n", encoding="utf-8")
            unresolved_result = run_challenges(
                config,
                lexicon=ChallengeLexicon(),
                provider=SemanticChallengeProvider(
                    failing_candidates={unresolved["candidate_english"]}
                ),
            )[0]
            self.assertEqual(unresolved_result["syntax_evaluation"]["outcome"], "unresolved")
            self.assertEqual(unresolved_result["reviewer_error"]["type"], "ProviderCallError")

    def test_full_pipeline_injects_agreed_candidate_and_is_resumable(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            challenge_set = root / "challenge.jsonl"
            challenge_set.write_text(
                json.dumps(
                    {
                        "case_id": "agreed-wrong-lexical",
                        "latin": "concaluit cor meum",
                        "candidate_english": "my heart grew cold",
                        "source": {
                            "book": 1,
                            "page": "0016A",
                            "kind": "fixture",
                        },
                        "mutation": "plausible_wrong_lexical_sense",
                        "expected_error_types": ["lexical"],
                        "clean": False,
                    }
                )
                + "\n",
                encoding="utf-8",
            )
            source_file = root / "book1.txt"
            source_file.write_text(
                "LIBER PRIMUS.\n\n"
                "-----------------------------[page 0016A]------------------------------\n"
                "concaluit cor meum intra me, et in meditatione mea exarsit ignis\n",
                encoding="utf-8",
            )
            base = load_config()
            data = copy.deepcopy(base.data)
            data["source"]["books"] = {"1": str(source_file)}
            data["paths"]["artifacts"] = str(root / "artifacts")
            data["paths"]["cache"] = str(root / "cache")
            data["paths"]["concordance"] = str(root / "concordance.jsonl")
            data["paths"]["retrieval_index"] = str(root / "retrieval-index.json")
            data["paths"]["challenge_set"] = str(challenge_set)
            data["paths"]["challenge_results"] = str(root / "results.jsonl")
            config = PipelineConfig(path=base.path, root=base.root, data=data)
            build_concordance(config, backend=ChallengeLexicon(), include_lemmas=False)
            build_retrieval_index(config)
            provider = StagedChallengeProvider()

            first = run_challenges(
                config,
                lexicon=ChallengeLexicon(),
                provider=provider,
                full_pipeline=True,
            )
            self.assertEqual(first[0]["pipeline_status"], "human_review")
            self.assertEqual(
                first[0]["candidate_injected_into"], ["witness_a", "witness_b"]
            )
            self.assertEqual(first[0]["planted_detected"], ["lexical"])
            self.assertEqual(
                first[0]["stage_first_detected"]["lexical"],
                "prosecutor_initial",
            )
            self.assertNotIn("witness_a", provider.calls)
            self.assertNotIn("witness_b", provider.calls)
            first_call_count = len(provider.calls)

            second = run_challenges(
                config,
                lexicon=ChallengeLexicon(),
                provider=provider,
                full_pipeline=True,
            )
            self.assertEqual(len(provider.calls), first_call_count)
            self.assertEqual(second[0]["planted_detected"], ["lexical"])
            metrics = challenge_metrics(second)
            self.assertEqual(metrics["full_pipeline_completed_cases"], 1)
            self.assertEqual(metrics["full_pipeline_failures"], 0)
            self.assertTrue((root / "results.jsonl").exists())


if __name__ == "__main__":
    unittest.main()
