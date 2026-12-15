from __future__ import annotations

import unittest
import json
import tempfile
from pathlib import Path

from interpres.config import PipelineConfig, load_config
from interpres.review import ReviewRepository
from interpres.source import (
    SourceParseError,
    make_chunks,
    parse_csel_cts_source,
    parse_source,
)

FIXTURE = """Download header
LIBER PRIMUS.
----[page 0001A]----
1-2 Prima sententia manet integra. Altera sententia[1] quoque manet.
____________
1: (Psal. I, 1)

----[page 0001B]----
3 Tertia sententia finitur. Quarta 6 quoque finitur (Naum I, 3). Continuatio 2).
----[page 0001C]----
4 Quinta sententia finitur.
----[page 0001D]----
5 Sexta sententia finitur.
----[page 0002A]----
6 Septima sententia finitur.
"""


class SourceParserTest(unittest.TestCase):
    def setUp(self):
        self.parsed = parse_source(FIXTURE, book=1, metadata={"corpus": "fixture"})

    def test_preserves_page_units_and_raw_markers(self):
        self.assertEqual(len(self.parsed["source_units"]), 5)
        self.assertEqual(self.parsed["source_units"][0]["source_unit_id"], "book01-pl-0001A")
        self.assertEqual(self.parsed["page_markers"][0]["raw"], "----[page 0001A]----")
        self.assertNotIn("[page", self.parsed["text"])
        self.assertNotIn("1-2 Prima", self.parsed["text"])
        self.assertIn("Prima sententia", self.parsed["text"])

    def test_links_footnote_without_translating_marker(self):
        notes = [item for item in self.parsed["annotations"] if item["type"] == "editorial_reference"]
        self.assertEqual(len(notes), 1)
        self.assertEqual(notes[0]["reference"], "(Psal. I, 1)")
        self.assertEqual(notes[0]["raw_definition"], "1: (Psal. I, 1)")
        self.assertNotIn("[1]", self.parsed["text"])
        self.assertEqual(self.parsed["unmatched_footnote_definitions"], {})

    def test_removes_inline_single_edition_pagination_but_preserves_citations(self):
        self.assertNotIn("Quarta 6 quoque", self.parsed["text"])
        self.assertIn("Quarta quoque", self.parsed["text"])
        self.assertIn("(Naum I, 3)", self.parsed["text"])
        self.assertIn("Continuatio 2).", self.parsed["text"])
        pagination = [
            item
            for item in self.parsed["annotations"]
            if item["type"] == "edition_pagination"
        ]
        self.assertIn("6", {item["value"] for item in pagination})

    def test_groups_units_and_separates_context_spans(self):
        chunks = make_chunks(
            self.parsed,
            {
                "target_source_units": 3,
                "min_source_units": 2,
                "max_source_units": 3,
                "max_chars": 1000,
                "context_units": 1,
                "context_max_chars": 200,
            },
        )
        self.assertEqual(len(chunks), 2)
        self.assertEqual(chunks[0]["source"]["pages"], ["0001A", "0001B", "0001C"])
        self.assertEqual(chunks[0]["context_before"], "")
        self.assertEqual(chunks[0]["context_after"], self.parsed["source_units"][3]["text"])
        self.assertNotIn(chunks[0]["context_after"], chunks[0]["target_latin"])
        roles = {span["role"] for span in chunks[0]["source_spans"]}
        self.assertEqual(roles, {"target", "context_after"})
        self.assertEqual(
            [marker["page"] for marker in chunks[0]["page_markers"]],
            chunks[0]["source"]["pages"],
        )

    def test_chunk_ids_are_deterministic(self):
        settings = {
            "target_source_units": 3,
            "min_source_units": 2,
            "max_source_units": 3,
            "max_chars": 1000,
            "context_units": 1,
            "context_max_chars": 200,
        }
        first = make_chunks(self.parsed, settings)
        second = make_chunks(self.parsed, settings)
        self.assertEqual([item["chunk_id"] for item in first], [item["chunk_id"] for item in second])

    def test_abnormally_large_unit_splits_only_at_sentence_boundaries(self):
        parsed = parse_source(
            "LIBER PRIMUS.\n[page 0001A]\nPrima sententia satis longa est. Secunda sententia satis longa est. Tertia sententia finitur.\n",
            book=1,
        )
        chunks = make_chunks(
            parsed,
            {
                "target_source_units": 1,
                "min_source_units": 1,
                "max_source_units": 1,
                "max_chars": 45,
                "context_units": 1,
                "context_max_chars": 100,
            },
        )
        self.assertGreater(len(chunks), 1)
        self.assertTrue(all(chunk["target_latin"].endswith(".") for chunk in chunks))
        self.assertTrue(all(".p" in chunk["source"]["source_unit_ids"][0] for chunk in chunks))


class CselCtsSourceParserTest(unittest.TestCase):
    FIXTURE = """<?xml version="1.0" encoding="UTF-8"?>
<TEI xmlns="http://www.tei-c.org/ns/1.0"><text><body>
  <div type="edition">
    <div n="5" subtype="book" type="textpart"><div n="1" subtype="chapter" type="textpart">
      <div n="1" subtype="section" type="textpart"><p>Wrong book must not be read.</p></div>
    </div></div>
    <div n="6" subtype="book" type="textpart">
      <div n="1" subtype="chapter" type="textpart">
        <div n="1" subtype="section" type="textpart"><p>Prima <lb/> sententia <hi>fidelis</hi> est.<note>apparatus text</note></p></div>
        <div n="2" subtype="section" type="textpart"><p>Secunda sententia manet.</p></div>
      </div>
      <div n="2" subtype="chapter" type="textpart">
        <div n="1" subtype="section" type="textpart"><p>Tertia sententia manet.</p></div>
      </div>
    </div>
  </div>
</body></text></TEI>"""

    def test_extracts_ordered_sections_only_from_requested_book(self):
        parsed = parse_csel_cts_source(self.FIXTURE, book=6)

        self.assertEqual(
            [unit["citation"] for unit in parsed["source_units"]],
            ["6.1.1", "6.1.2", "6.2.1"],
        )
        self.assertEqual(parsed["source_units"][0]["source_unit_id"], "book06-chapter-001-section-001")
        self.assertEqual(
            parsed["text"],
            "Prima sententia fidelis est.\n\nSecunda sententia manet.\n\nTertia sententia manet.",
        )
        self.assertNotIn("apparatus text", parsed["text"])
        self.assertNotIn("Wrong book", parsed["text"])

    def test_preserves_notes_and_uncertainty_as_linked_annotations(self):
        xml = self.FIXTURE.replace(
            "Prima <lb/> sententia <hi>fidelis</hi> est.<note>apparatus text</note>",
            'Prima <lb/> sententia <hi>fidelis</hi><note type="footnote" n="7">cf. <title>Psalmus</title> I</note> est. <unclear reason="damage"/> <unclear>e</unclear>',
        )
        parsed = parse_csel_cts_source(xml, book=6)
        first = parsed["source_units"][0]
        linked = [
            annotation
            for annotation in parsed["annotations"]
            if annotation["source_unit_id"] == first["source_unit_id"]
        ]

        self.assertEqual(
            parsed["text"],
            "Prima sententia fidelis est. e\n\nSecunda sententia manet.\n\nTertia sententia manet.",
        )
        self.assertEqual([item["type"] for item in linked], [
            "source_note", "source_uncertainty", "source_uncertainty"
        ])
        self.assertEqual(linked[0]["content"], "cf. Psalmus I")
        self.assertEqual(linked[0]["attributes"], {"type": "footnote", "n": "7"})
        self.assertEqual(linked[0]["clean_offset"], first["clean_start"] + len("Prima sententia fidelis"))
        self.assertEqual(linked[1]["clean_offset"], first["clean_start"] + len("Prima sententia fidelis est."))
        self.assertEqual(linked[1]["content"], "")
        self.assertEqual(linked[2]["content"], "e")
        self.assertEqual(linked[2]["clean_end"], linked[2]["clean_offset"] + 1)
        self.assertEqual(
            first["annotation_ids"], [item["annotation_id"] for item in linked]
        )

        chunks = make_chunks(parsed, {
            "target_source_units": 1,
            "min_source_units": 1,
            "max_source_units": 1,
            "max_chars": 1000,
            "context_units": 0,
            "context_max_chars": 0,
        })
        self.assertEqual(
            [item["annotation_id"] for item in chunks[0]["annotations"]],
            [item["annotation_id"] for item in linked],
        )
        self.assertEqual(chunks[0]["annotations"][0]["content"], "cf. Psalmus I")
        self.assertNotIn("apparatus text", chunks[0]["target_latin"])

    def test_annotation_ids_and_chunk_artifacts_are_stable_and_source_linked(self):
        original = self.FIXTURE.replace(
            "Prima <lb/> sententia <hi>fidelis</hi> est.<note>apparatus text</note>",
            'Prima <lb/> sententia <hi>fidelis</hi><note n="1">first</note>'
            '<note n="2">second</note> est. <unclear/>',
        )
        parsed_once = parse_csel_cts_source(original, book=6)
        parsed_twice = parse_csel_cts_source(original, book=6)
        options = {
            "target_source_units": 1,
            "min_source_units": 1,
            "max_source_units": 1,
            "max_chars": 1000,
            "context_units": 0,
            "context_max_chars": 0,
        }
        chunks_once = make_chunks(parsed_once, options)
        chunks_twice = make_chunks(parsed_twice, options)
        self.assertEqual(parsed_once["annotations"], parsed_twice["annotations"])
        self.assertEqual(chunks_once, chunks_twice)

        first_unit = parsed_once["source_units"][0]
        linked = [
            item for item in parsed_once["annotations"]
            if item["source_unit_id"] == first_unit["source_unit_id"]
        ]
        self.assertEqual([item["content"] for item in linked], ["first", "second", ""])
        self.assertEqual([item["clean_offset"] for item in linked], [
            first_unit["clean_start"] + len("Prima sententia fidelis"),
            first_unit["clean_start"] + len("Prima sententia fidelis"),
            first_unit["clean_start"] + len("Prima sententia fidelis est."),
        ])
        self.assertEqual(
            [item["annotation_id"] for item in chunks_once[0]["annotations"]],
            [item["annotation_id"] for item in linked],
        )

        changed_note = original.replace(">first</note>", ">revised</note>")
        changed = parse_csel_cts_source(changed_note, book=6)
        self.assertEqual(
            [item["annotation_id"] for item in changed["annotations"]],
            [item["annotation_id"] for item in parsed_once["annotations"]],
        )
        self.assertNotEqual(changed["annotations"], parsed_once["annotations"])
        self.assertNotEqual(make_chunks(changed, options), chunks_once)

    def test_csel_annotations_survive_chunk_artifact_and_review_loading(self):
        xml = self.FIXTURE.replace(
            "Prima <lb/> sententia <hi>fidelis</hi> est.<note>apparatus text</note>",
            'Prima <lb/> sententia <hi>fidelis</hi><note type="footnote" n="7">cf. <title>Psalmus</title> I</note> est. <unclear reason="damage"/>',
        )
        parsed = parse_csel_cts_source(xml, book=6)
        chunks = make_chunks(parsed, {
            "target_source_units": 1,
            "min_source_units": 1,
            "max_source_units": 1,
            "max_chars": 1000,
            "context_units": 0,
            "context_max_chars": 0,
        })
        first_chunk = chunks[0]

        with tempfile.TemporaryDirectory() as directory:
            base = load_config(
                Path(__file__).resolve().parents[1]
                / "projects" / "cassian-institutes" / "pipeline.yaml"
            )
            data = dict(base.data)
            data["paths"] = dict(base.data["paths"])
            data["paths"]["artifacts"] = str(Path(directory) / "artifacts")
            data["paths"]["cache"] = str(Path(directory) / "cache")
            data["paths"]["editorial_reviews"] = str(Path(directory) / "reviews.jsonl")
            data["sync"] = {"enabled": False}
            config = PipelineConfig(path=base.path, root=base.root, data=data)
            chunks_path = config.path_value("artifacts") / "book06" / "chunks.jsonl"
            chunks_path.parent.mkdir(parents=True)
            chunks_path.write_text(
                json.dumps(first_chunk, ensure_ascii=False) + "\n", encoding="utf-8"
            )

            view = ReviewRepository(config, book=6).get_chunk(first_chunk["chunk_id"])

        self.assertIsNotNone(view)
        annotations = view["source"]["annotations"]
        self.assertEqual([item["type"] for item in annotations], [
            "source_note", "source_uncertainty"
        ])
        self.assertEqual(annotations[0]["content"], "cf. Psalmus I")
        self.assertEqual(annotations[0]["attributes"], {"type": "footnote", "n": "7"})
        self.assertEqual(annotations[1]["content"], "")
        self.assertEqual(annotations[1]["attributes"], {"reason": "damage"})
        self.assertTrue(all(item["source_unit_id"] == first_chunk["source_units"][0]["source_unit_id"] for item in annotations))
        self.assertNotIn("Psalmus", view["source"]["target_latin"])

    def test_local_cassian_book_six_annotation_counts_and_chunk_membership(self):
        source_path = Path(__file__).resolve().parents[1] / "projects" / "cassian-institutes" / "book6.xml"
        if not source_path.exists():
            self.skipTest("local CSEL Book VI source is not present in this checkout")
        parsed = parse_csel_cts_source(source_path.read_text(encoding="utf-8"), book=6)

        self.assertEqual(sum(item["type"] == "source_note" for item in parsed["annotations"]), 25)
        self.assertEqual(sum(item["type"] == "source_uncertainty" for item in parsed["annotations"]), 4)
        self.assertEqual(
            sum(item["type"] == "source_uncertainty" and not item["content"] for item in parsed["annotations"]),
            3,
        )
        self.assertFalse(
            any(item["content"] in parsed["text"] for item in parsed["annotations"] if item["type"] == "source_note")
        )
        chunks = make_chunks(parsed, {
            "target_source_units": 1,
            "min_source_units": 1,
            "max_source_units": 1,
            "max_chars": 10000,
            "context_units": 0,
            "context_max_chars": 0,
        })
        assigned = [item["annotation_id"] for chunk in chunks for item in chunk["annotations"]]
        self.assertEqual(sorted(assigned), sorted(item["annotation_id"] for item in parsed["annotations"]))

    def test_extracts_chapter_opening_prose_before_sections_without_notes(self):
        xml = self.FIXTURE.replace(
            '<div n="1" subtype="chapter" type="textpart">\n'
            '        <div n="1" subtype="section" type="textpart"><p>Prima',
            '<div n="1" subtype="chapter" type="textpart">\n'
            '        <p>Opening words <hi>before</hi> the sections.<note>apparatus</note></p>\n'
            '        <div n="1" subtype="section" type="textpart"><p>Prima',
            1,
        )
        parsed = parse_csel_cts_source(xml, book=6)

        units = parsed["source_units"]
        self.assertEqual(units[0]["source_unit_id"], "book06-chapter-001-introduction")
        self.assertEqual(units[0]["citation"], "6.1.introduction")
        self.assertEqual(units[0]["text"], "Opening words before the sections.")
        self.assertEqual(
            [unit["citation"] for unit in units[1:]], ["6.1.1", "6.1.2", "6.2.1"]
        )
        self.assertEqual(parsed["text"].count("Opening words before the sections."), 1)
        self.assertNotIn("apparatus", parsed["text"])
        self.assertEqual(
            [(item["type"], item["source_unit_id"]) for item in parsed["annotations"][:1]],
            [("source_note", "book06-chapter-001-introduction")],
        )
        self.assertEqual(
            parsed["annotations"][0]["clean_offset"],
            units[0]["clean_start"] + len("Opening words before the sections."),
        )

    def test_does_not_create_an_empty_chapter_introduction(self):
        parsed = parse_csel_cts_source(self.FIXTURE, book=6)

        self.assertFalse(
            any(unit.get("unit_type") == "chapter_introduction" for unit in parsed["source_units"])
        )

    def test_rejects_malformed_xml_and_missing_book(self):
        with self.assertRaisesRegex(SourceParseError, "Invalid CSEL CTS TEI XML"):
            parse_csel_cts_source("<broken", book=6)
        with self.assertRaisesRegex(SourceParseError, "Could not find CSEL CTS book 7"):
            parse_csel_cts_source(self.FIXTURE, book=7)

    def test_rejects_gaps_and_duplicate_chapter_or_section_numbers(self):
        with self.assertRaisesRegex(SourceParseError, "missing, duplicate, or unordered chapters"):
            parse_csel_cts_source(self.FIXTURE.replace('n="2" subtype="chapter"', 'n="3" subtype="chapter"'), book=6)
        with self.assertRaisesRegex(SourceParseError, "missing, duplicate, or unordered sections"):
            parse_csel_cts_source(self.FIXTURE.replace('n="2" subtype="section"', 'n="1" subtype="section"'), book=6)
        with self.assertRaisesRegex(SourceParseError, "expected 23"):
            parse_csel_cts_source(self.FIXTURE, book=6, metadata={"expected_chapter_count": 23})

    def test_records_exact_source_correction_and_flags_remaining_ocr_debris(self):
        xml = self.FIXTURE.replace("Secunda sententia", "DP sententia")
        correction = {"source_unit_id": "book06-chapter-001-section-002", "old": "DP", "new": "Secunda"}
        original = parse_csel_cts_source(xml, book=6)
        corrected = parse_csel_cts_source(xml, book=6, corrections=[correction])
        self.assertEqual(original["source_fingerprint"], corrected["source_fingerprint"])
        self.assertNotEqual(original["clean_fingerprint"], corrected["clean_fingerprint"])
        self.assertEqual(corrected["source_corrections"], [correction])
        self.assertEqual(original["annotations"][-1]["type"], "source_suspicion")
        self.assertFalse(any(a["type"] == "source_suspicion" for a in corrected["annotations"]))
        with self.assertRaisesRegex(SourceParseError, "expected one occurrence"):
            parse_csel_cts_source(xml, book=6, corrections=[{**correction, "old": "not present"}])
        with self.assertRaisesRegex(SourceParseError, "did not match a source unit"):
            parse_csel_cts_source(
                xml, book=6, corrections=[{**correction, "source_unit_id": "missing-unit"}]
            )

    def test_print_verified_correction_can_resolve_an_unclear_marker(self):
        xml = self.FIXTURE.replace("Secunda sententia", "Se<unclear/> cunda sententia")
        correction = {
            "source_unit_id": "book06-chapter-001-section-002",
            "old": "Se{unclear} cunda",
            "new": "Secunda",
        }
        transcribed = parse_csel_cts_source(xml, book=6)
        corrected = parse_csel_cts_source(xml, book=6, corrections=[correction])
        self.assertTrue(any(a["type"] == "source_uncertainty" for a in transcribed["annotations"]))
        self.assertFalse(any(a["type"] == "source_uncertainty" for a in corrected["annotations"]))
        self.assertIn("Secunda sententia", corrected["text"])
        self.assertEqual(transcribed["source_fingerprint"], corrected["source_fingerprint"])

    def test_rejects_empty_section_instead_of_silently_dropping_it(self):
        xml = self.FIXTURE.replace(
            "Prima <lb/> sententia <hi>fidelis</hi> est.<note>apparatus text</note>",
            "<note>apparatus only</note>",
        )
        with self.assertRaisesRegex(SourceParseError, "section 1 is empty"):
            parse_csel_cts_source(xml, book=6)

    def test_rejects_chapter_without_numbered_sections(self):
        xml = self.FIXTURE.replace(
            '<div n="1" subtype="section" type="textpart"><p>Prima <lb/> sententia <hi>fidelis</hi> est.<note>apparatus text</note></p></div>',
            "",
        ).replace(
            '<div n="2" subtype="section" type="textpart"><p>Secunda sententia manet.</p></div>',
            "",
        )

        with self.assertRaisesRegex(SourceParseError, "chapter 1 has no sections"):
            parse_csel_cts_source(xml, book=6)


if __name__ == "__main__":
    unittest.main()
