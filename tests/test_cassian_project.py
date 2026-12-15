from __future__ import annotations

import json
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory

from interpres.config import load_config
from interpres.source import SourceParseError, make_chunks, parse_configured_source, preprocess_book


PROJECT_DIR = Path(__file__).resolve().parents[1] / "projects" / "cassian-institutes"


class CassianProjectConfigurationTest(unittest.TestCase):
    def test_book_six_audit_fixtures_are_traceable(self):
        corrections = json.loads((PROJECT_DIR / "book6-source-corrections.json").read_text())
        cases = [
            json.loads(line)
            for line in (PROJECT_DIR / "benchmark" / "semantic-cases.jsonl").read_text().splitlines()
        ]
        preserved_path = PROJECT_DIR / "benchmark" / "original-pipeline-output.jsonl"
        preserved = [json.loads(line) for line in preserved_path.read_text().splitlines()]
        snapshot = json.loads((PROJECT_DIR / "benchmark" / "source-snapshot.json").read_text())
        self.assertEqual(len(corrections["corrections"]), 28)
        self.assertEqual(len(corrections["heading_corrections"]), 10)
        self.assertEqual(snapshot["raw_xml_sha256"], corrections["source_sha256"])
        self.assertEqual(
            sum(a["type"] == "source_uncertainty"
                for a in snapshot["transcribed_source_annotations"]), 4
        )
        self.assertFalse(
            any(a["type"] == "source_uncertainty"
                for a in snapshot["corrected_source_annotations"])
        )
        self.assertEqual({item["chapter"] for item in preserved}, set(range(1, 24)))
        self.assertEqual(len({item["case_id"] for item in cases}), len(cases))
        self.assertEqual({item["split"] for item in cases}, {"development", "held_out"})
        self.assertTrue(
            all(
                item["old"] and item["new"] and item["printed_page"]
                for item in corrections["corrections"]
            )
        )
        by_chapter = {
            number: " ".join(
                snapshot["corrected_latin"][unit["clean_start"]:unit["clean_end"]]
                for unit in snapshot["source_units"]
                if unit["chapter_number"] == number
            )
            for number in range(1, 24)
        }
        self.assertTrue(all(case["latin"] in by_chapter[case["chapter"]] for case in cases))
        raw = PROJECT_DIR / "book6.xml"
        if raw.exists():
            from hashlib import sha256

            self.assertEqual(sha256(raw.read_bytes()).hexdigest(), corrections["source_sha256"])
            parsed = parse_configured_source(load_config(PROJECT_DIR / "pipeline.yaml"), 6)
            self.assertEqual(parsed["text"], snapshot["corrected_latin"])
            self.assertEqual(parsed["chapter_headings"], snapshot["chapter_headings"])
            self.assertEqual(
                parsed["transcribed_chapter_headings"],
                snapshot["transcribed_chapter_headings"],
            )
            chunks = make_chunks(parsed, load_config(PROJECT_DIR / "pipeline.yaml").section("chunking"))
            self.assertEqual(len(chunks), 23)
            self.assertIn("Quod spes sublimioris praemii", chunks[16]["chapter_heading"])
            self.assertNotIn(chunks[16]["chapter_heading"], chunks[16]["target_latin"])

    def test_project_metadata_and_provider_configuration_are_loadable(self):
        config = load_config(PROJECT_DIR / "pipeline.yaml")
        project_yaml = (PROJECT_DIR / "project.yaml").read_text(encoding="utf-8-sig")

        self.assertEqual(config.project_id, "cassian-institutes")
        self.assertEqual(config.source_format, "csel_cts_tei")
        self.assertEqual(config.source_path(6), PROJECT_DIR / "book6.xml")
        self.assertEqual(config.section("source")["metadata"]["expected_chapter_count"], 23)
        self.assertEqual(
            config.section("source")["metadata"]["edition_volume"],
            "Corpus Scriptorum Ecclesiasticorum Latinorum 17",
        )
        self.assertIn("CC BY-SA 4.0", project_yaml)
        self.assertEqual(config.model("witness_a").provider, "ollama")
        self.assertEqual(config.model("prosecutor").provider, "openrouter")
        self.assertEqual(config.model("prosecutor").fallback.provider, "ollama")

    def test_missing_local_source_names_expected_source_path(self):
        config = load_config(PROJECT_DIR / "pipeline.yaml")
        config.data["source"]["books"]["6"] = "not-downloaded.xml"

        with self.assertRaises(SourceParseError) as caught:
            parse_configured_source(config, 6)

        self.assertIn("not-downloaded.xml", str(caught.exception))
        self.assertIn("github.com/OpenGreekAndLatin/csel-dev", str(caught.exception))

    def test_configured_cassian_source_preprocesses_into_stable_chunks_and_artifacts(self):
        tei_fixture = """<?xml version="1.0" encoding="UTF-8"?>
<TEI xmlns="http://www.tei-c.org/ns/1.0"><text><body><div type="edition">
  <div n="6" subtype="book" type="textpart">
      <div n="1" subtype="chapter" type="textpart">
        <p>Chapter one opens with a distinct introduction.</p>
      <div n="1" subtype="section" type="textpart"><p>Observatio prima servanda est.</p></div>
      <div n="2" subtype="section" type="textpart"><p>Oratio pura custoditur.</p></div>
    </div>
      <div n="2" subtype="chapter" type="textpart">
      <div n="1" subtype="section" type="textpart"><p>Silentium fratri prodest.</p></div>
      <div n="2" subtype="section" type="textpart"><p>Patientia cordis probatur.</p></div>
    </div>
  </div>
</div></body></text></TEI>"""

        config = load_config(PROJECT_DIR / "pipeline.yaml")
        with TemporaryDirectory() as temporary_directory:
            temporary_path = Path(temporary_directory)
            source_path = temporary_path / "cassian-book6-fixture.xml"
            source_path.write_text(tei_fixture, encoding="utf-8")
            artifact_root = temporary_path / "artifacts"
            config.data["source"]["books"]["6"] = str(source_path)
            config.data["source"].pop("corrections")
            config.data["source"]["metadata"]["expected_chapter_count"] = 2
            config.data["paths"]["artifacts"] = str(artifact_root)
            config.data["chunking"].update(
                {
                    "target_source_units": 2,
                    "min_source_units": 2,
                    "max_source_units": 2,
                    "max_chars": 1000,
                    "context_units": 0,
                }
            )

            parsed, chunks = preprocess_book(config, 6)
            first_chunk_ids = [chunk["chunk_id"] for chunk in chunks]
            artifact_directory = artifact_root / "book06"
            first_artifact_contents = {
                filename: (artifact_directory / filename).read_bytes()
                for filename in ("source.json", "source_units.jsonl", "chunks.jsonl")
            }
            repeated_parsed, repeated_chunks = preprocess_book(config, 6)
            self.assertEqual(
                {
                    filename: (artifact_directory / filename).read_bytes()
                    for filename in first_artifact_contents
                },
                first_artifact_contents,
            )

            expected_unit_ids = [
                "book06-chapter-001-introduction",
                "book06-chapter-001-section-001",
                "book06-chapter-001-section-002",
                "book06-chapter-002-section-001",
                "book06-chapter-002-section-002",
            ]
            expected_latin = [
                "Chapter one opens with a distinct introduction.",
                "Observatio prima servanda est.",
                "Oratio pura custoditur.",
                "Silentium fratri prodest.",
                "Patientia cordis probatur.",
            ]
            self.assertEqual(
                [unit["citation"] for unit in parsed["source_units"]],
                ["6.1.introduction", "6.1.1", "6.1.2", "6.2.1", "6.2.2"],
            )
            self.assertEqual(
                [unit["source_unit_id"] for unit in parsed["source_units"]],
                expected_unit_ids,
            )
            self.assertEqual([unit["text"] for unit in parsed["source_units"]], expected_latin)
            self.assertEqual(len(chunks), 2)
            self.assertEqual(
                [chunk["source"]["source_unit_ids"] for chunk in chunks],
                [expected_unit_ids[:3], expected_unit_ids[3:]],
            )
            self.assertEqual([chunk["source_text"] for chunk in chunks], [
                "\n\n".join(expected_latin[:3]),
                "\n\n".join(expected_latin[3:]),
            ])
            self.assertTrue(all(chunk["source_text"].strip() for chunk in chunks))
            self.assertEqual(
                [chunk["chunk_id"] for chunk in repeated_chunks], first_chunk_ids
            )
            self.assertEqual(repeated_parsed["source_units"], parsed["source_units"])

            source_artifact = json.loads((artifact_directory / "source.json").read_text(encoding="utf-8"))
            units_artifact = [
                json.loads(line)
                for line in (artifact_directory / "source_units.jsonl").read_text(encoding="utf-8").splitlines()
            ]
            chunks_artifact = [
                json.loads(line)
                for line in (artifact_directory / "chunks.jsonl").read_text(encoding="utf-8").splitlines()
            ]
            self.assertEqual(source_artifact["project"]["id"], "cassian-institutes")
            self.assertEqual(source_artifact["text"], "\n\n".join(expected_latin))
            self.assertEqual(
                [unit["source_unit_id"] for unit in units_artifact], expected_unit_ids
            )
            self.assertEqual(
                [chunk["chunk_id"] for chunk in chunks_artifact], first_chunk_ids
            )

    def test_readme_documents_run_path_and_reference_limit(self):
        readme = (PROJECT_DIR / "README.md").read_text(encoding="utf-8-sig")

        for command in (
            "interpres project list",
            "interpres project show cassian-institutes",
            "interpres preprocess cassian-institutes --book 6",
            "interpres build-concordance cassian-institutes --book 6",
            "interpres build-retrieval-index cassian-institutes",
            "interpres run cassian-institutes --book 6 --chunk 1",
            "interpres review cassian-institutes --book 6",
        ):
            with self.subTest(command=command):
                self.assertIn(command, readme)
        self.assertIn("Boniface Ramsey", readme)
        self.assertIn("not a bundled benchmark", readme)
        self.assertIn("No Cassian-specific terminology guidance is asserted as reviewed", readme)
        self.assertIn(
            "separate introduction unit", readme,
            "README should explain that chapter-opening prose is retained separately",
        )
        self.assertIn(
            "Chunks are grouped by chapter", readme,
            "README should explain the chapter-scoped chunk boundary",
        )
        self.assertIn(
            "multiple chunks within the chapter", readme,
            "README should explain oversized chapters split only within that chapter",
        )
        self.assertIn(
            "Reprocess Book VI before relying on existing chunk-linked caches or review artifacts",
            readme,
            "README should explain the effect on existing chunk-linked artifacts",
        )

    def test_oversized_chapter_splits_with_introduction_only_in_first_chunk(self):
        tei_fixture = """<TEI xmlns="http://www.tei-c.org/ns/1.0"><text><body><div type="edition">
  <div n="6" subtype="book" type="textpart">
    <div n="1" subtype="chapter" type="textpart">
      <p>Chapter introduction appears once.</p>
      <div n="1" subtype="section" type="textpart"><p>First section has enough words.</p></div>
      <div n="2" subtype="section" type="textpart"><p>Second section has enough words.</p></div>
    </div>
  </div>
</div></body></text></TEI>"""
        config = load_config(PROJECT_DIR / "pipeline.yaml")
        with TemporaryDirectory() as temporary_directory:
            source_path = Path(temporary_directory) / "chapter.xml"
            source_path.write_text(tei_fixture, encoding="utf-8")
            config.data["source"]["books"]["6"] = str(source_path)
            config.data["source"].pop("corrections")
            config.data["source"]["metadata"]["expected_chapter_count"] = 1
            config.data["paths"]["artifacts"] = str(Path(temporary_directory) / "artifacts")
            config.data["chunking"].update({"max_chars": 55, "context_units": 0})

            _, chunks = preprocess_book(config, 6)

        self.assertEqual(len(chunks), 3)
        memberships = [chunk["source"]["source_unit_ids"] for chunk in chunks]
        self.assertEqual(memberships[0][0], "book06-chapter-001-introduction")
        self.assertTrue(
            all("chapter-001" in source_id for group in memberships for source_id in group)
        )
        self.assertEqual(
            sum(source_id.endswith("introduction") for group in memberships for source_id in group),
            1,
        )


if __name__ == "__main__":
    unittest.main()
