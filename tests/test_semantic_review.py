from __future__ import annotations

import unittest

from interpres.semantic_review import (
    apply_correction,
    run_semantic_review,
    verification_prompt,
)


class SemanticReviewTest(unittest.TestCase):
    def setUp(self):
        self.chunk = {
            "target_latin": "ne malum fiat.",
            "chapter_heading": "De periculo.",
            "context_before": "Antecedentia.",
            "context_after": "Sequentia.",
            "witness_a": "secret witness content",
            "adjudication": "secret decision content",
        }
        self.finding = {
            "latin": "ne malum fiat",
            "english": "so that evil happens",
            "category": "reversal",
            "severity": "critical",
            "confidence": "definite",
            "explanation": "Latin ne introduces the feared result to avoid.",
            "proposed": "lest evil happen",
        }

    def test_first_prompt_is_blind_and_context_is_read_only(self):
        prompt = verification_prompt(self.chunk, "so that evil happens.")
        self.assertIn('CONTEXT_BEFORE read_only="true"', prompt)
        self.assertIn("ne malum fiat.", prompt)
        self.assertNotIn("secret witness content", prompt)
        self.assertNotIn("secret decision content", prompt)

    def test_narrow_correction_is_reverified_and_preserved(self):
        calls = []

        def verify(english):
            calls.append(english)
            return {"findings": [self.finding] if "so that" in english else []}

        def correct(_english, findings):
            self.assertEqual(findings, [self.finding])
            return {
                "decisions": [{"latin": "ne malum fiat", "action": "corrected", "justification": "ne is negative purpose"}],
                "edits": [{"latin": "ne malum fiat", "old": "so that evil happens", "new": "lest evil happen", "justification": "ne is negative purpose"}],
            }

        result = run_semantic_review(self.chunk, "He warned them so that evil happens.", verify, correct, validated_verifier=True)
        self.assertEqual(result["final_draft"], "He warned them lest evil happen.")
        self.assertEqual(result["semantic_status"], "verified_draft")
        self.assertEqual(len(result["initial_findings"]), 1)
        self.assertEqual(len(result["verification_passes"]), 2)
        self.assertEqual(len(result["revisions"]), 1)
        self.assertTrue(result["revisions"][0]["accepted"])
        self.assertEqual(len(calls), 2)
        self.assertFalse(result["publication_approved"])

    def test_nonimproving_revision_is_rejected(self):
        result = run_semantic_review(
            self.chunk,
            "so that evil happens.",
            lambda english: {"findings": [{**self.finding, "english": "evil happens" if english.startswith("evil") else "so that evil happens"}]},
            lambda _english, _findings: {
                "decisions": [{"latin": "ne malum fiat", "action": "corrected", "justification": "attempt"}],
                "edits": [{"latin": "ne malum fiat", "old": "so that evil happens", "new": "evil happens", "justification": "attempt"}],
            },
            max_attempts=2,
        )
        self.assertEqual(result["final_draft"], "so that evil happens.")
        self.assertEqual(result["semantic_status"], "needs_review")
        self.assertEqual(len(result["revisions"]), 1)
        self.assertFalse(result["revisions"][0]["accepted"])

    def test_empty_findings_from_unvalidated_model_do_not_clear_gate(self):
        result = run_semantic_review(
            self.chunk, "lest evil happen.", lambda _english: {"findings": []},
            lambda _english, _findings: self.fail("no correction expected"),
        )
        self.assertEqual(result["semantic_status"], "unvalidated_verifier")
        self.assertFalse(result["automated_semantic_ready"])

    def test_ambiguous_or_unrelated_edit_fails_closed(self):
        with self.assertRaisesRegex(ValueError, "exactly once"):
            apply_correction(
                {
                    "decisions": [{"latin": "ne malum fiat", "action": "corrected", "justification": "ne"}],
                    "edits": [{"latin": "ne malum fiat", "old": "evil", "new": "good", "justification": "ne"}],
                },
                "evil and evil",
                [self.finding],
                max_changed_words=60,
            )

    def test_failed_correction_keeps_initial_finding(self):
        result = run_semantic_review(
            self.chunk,
            "so that evil happens.",
            lambda _english: {"findings": [self.finding]},
            lambda _english, _findings: (_ for _ in ()).throw(ValueError("bad edit")),
        )
        self.assertEqual(result["final_draft"], "so that evil happens.")
        self.assertEqual(result["initial_findings"], [self.finding])
        self.assertEqual(result["revisions"][0]["reason"], "correction_failed")
        self.assertFalse(result["automated_semantic_ready"])


if __name__ == "__main__":
    unittest.main()
