from __future__ import annotations

import unittest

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
