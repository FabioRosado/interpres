from __future__ import annotations

import unittest

from interpres.tasks import TaskProfile
from interpres.prompts import structural_prompt


class TranslationTaskPromptTest(unittest.TestCase):
    def setUp(self):
        self.task = TaskProfile(
            project_id="cassian-institutes",
            task_type="translation",
            operation_label="Latin translation",
            source_language="la",
            target_language="en",
            source_label="Latin",
            target_label="English",
            morphology_enabled=True,
            structural_enabled=True,
        )

    def test_translation_instructions_support_fidelity_readability_and_work_terms(self):
        prompt = self.task.witness_prompt({"target_latin": "Verba Latina."})

        self.assertIn("accurate, readable English", prompt)
        self.assertIn("Preserve every clause and meaningful distinction", prompt)
        self.assertIn("terminology appropriate to this work", prompt)
        self.assertIn("do not force an uncertain term", prompt)
        self.assertNotIn("St Jerome", prompt)

    def test_witness_context_is_marked_read_only_and_outside_target(self):
        prompt = self.task.witness_prompt({
            "target_latin": "Verba Latina.",
            "chapter_heading": "De titulo.",
            "context_before": "Praecedentia.",
            "context_after": "Sequentia.",
        })
        self.assertIn('<CHAPTER_HEADING translate="false">De titulo.', prompt)
        self.assertIn('<CONTEXT_BEFORE translate="false">Praecedentia.', prompt)
        self.assertIn('<TARGET_LATIN translate="all_and_only">\nVerba Latina.', prompt)
        self.assertIn('<CONTEXT_AFTER translate="false">Sequentia.', prompt)
        self.assertIn('never repeat adjacent passages', prompt)

    def test_generic_translation_review_roles_do_not_assume_jerome(self):
        prosecutor = self.task.prosecutor_brief()
        adjudicator = self.task.adjudicator_brief()

        self.assertIn("translation of a Latin work", prosecutor["role"])
        self.assertIn("translation of a Latin work", adjudicator["role"])
        self.assertNotIn("Jerome", prosecutor["role"])
        self.assertNotIn("Jerome", adjudicator["role"])

    def test_generic_structural_analysis_does_not_assume_jerome(self):
        prompt = structural_prompt(
            {"target_latin": "Aqua frigida est."}, [], max_forms=10
        )

        self.assertIn("translation-blind Latin structural analyst", prompt)
        self.assertNotIn("St Jerome", prompt)
        self.assertNotIn("Jerome parallels", prompt)


if __name__ == "__main__":
    unittest.main()
