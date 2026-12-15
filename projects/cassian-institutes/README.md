# Cassian Institutes Project — Book VI

This project configures Interpres for John Cassian's *De institutis coenobiorum*, Book VI (23 chapters), using Michael Petschenig's CSEL 17 edition (1888) through the Open Greek and Latin CTS/EpiDoc digital witness.

## Source provenance and setup

- **Printed edition:** Michael Petschenig (ed.), *Iohannis Cassiani De institutis coenobiorum et de octo principalium vitiorum remediis libri XII*, CSEL 17 (Vienna: C. Gerold, 1888).
- **Digital witness:** Open Greek and Latin, `urn:cts:latinLit:stoa0076c.stoa002.opp-lat2`, pinned to revision `2813e3a52b4206df0324299e5110e5bd0d95cee4`.
- **Digital license:** CC BY-SA 4.0. This describes the digital transcription, not merely the public-domain printed edition.
- **Transcription limitation:** The source is OCR of the print edition corrected by machine and encoded in CTS/EpiDoc TEI. Book VI now has 28 exact print-checked prose corrections and 10 corrected TOC headings, but the entire digital witness has not been independently re-collated.
- **Local source path:** `projects/cassian-institutes/book6.xml`. The corpus file is intentionally ignored by Git and is not distributed with this project.

In PowerShell, retrieve the pinned source file to its expected local path:

```powershell
Invoke-WebRequest `
  -Uri 'https://raw.githubusercontent.com/OpenGreekAndLatin/csel-dev/2813e3a52b4206df0324299e5110e5bd0d95cee4/data/stoa0076c/stoa002/stoa0076c.stoa002.opp-lat2.xml' `
  -OutFile 'projects/cassian-institutes/book6.xml'
```

Keep the CC BY-SA 4.0 attribution with any redistribution of the digital text and follow the license's share-alike terms. For details, see [Open Greek and Latin's source file](https://github.com/OpenGreekAndLatin/csel-dev/tree/2813e3a52b4206df0324299e5110e5bd0d95cee4/data/stoa0076c/stoa002) and [Fontes' source and transcription notes](https://fontes.page/texts/latin-cassian-institutes-6/).

## English comparison resource

Boniface Ramsey's *John Cassian: The Institutes*, translated and annotated (Ancient Christian Writers 58; Newman Press, 2000), is catalogued as a complete translation including Book VI. It is a suitable **human comparison resource**, not a bundled benchmark: obtain a legitimate copy, record the edition/page/section alignment and reviewer, and compare against the Latin. Do not copy its translation into this repository or automated test fixtures without permission or a license that allows it. The older Gibson translation in NPNF omits Book VI and is not a Book VI reference. See [Paulist Press](https://www.paulistpress.com/bookproduct/0522-5-58-john-cassian/) and the [work bibliography](https://www.earlymedievalmonasticism.org/texts/Cassian-Institutiones.html).

No full-book reviewed English reference text or reviewed glossary is bundled here. The [Book VI audit benchmark](benchmark/README.md) contains a preserved local A/B/final output snapshot, original and corrected normalized Latin, and 11 short source-anchored semantic cases. These cases are useful for regression review, not a general accuracy score. The system must not score against Ramsey or claim full-book reference-based quality until an authorized, human-aligned comparison dataset is supplied and reviewed. Terminology choices remain open to editorial review.

## Print-checked source corrections

The [correction ledger](book6-source-corrections.json) is pinned to the raw XML SHA-256. Every change specifies a source unit, old reading, new reading and printed page. Four damaged `<unclear>` spans in chapter XIII were resolved against the clean [CSEL 17 reprint](https://www.austriaca.at/0xc1aa5572%200x000f2fcd.pdf), p. 122; `{unclear}` in a ledger match denotes one exact TEI marker. Parsing fails if the hash, expected old reading or expected chapter/section structure does not match. The raw XML remains unchanged. The [benchmark source snapshot](benchmark/source-snapshot.json) keeps both the original normalized transcription and the corrected model-facing Latin, with their separate hashes and source annotations.

## Run

Run from the repository root. Provider configuration is copied from the existing project pattern: local Ollama roles and OpenRouter with a configured local fallback are available in `pipeline.yaml`.

```powershell
# Confirm project discovery/configuration
interpres project list
interpres project show cassian-institutes

# Parse Book VI and create stable chapter/section units, retaining chapter-opening prose
interpres preprocess cassian-institutes --book 6

# Build local evidence indexes for this source
interpres build-concordance cassian-institutes --book 6
interpres build-retrieval-index cassian-institutes

# Run a single chunk, then open the human review interface
interpres run cassian-institutes --book 6 --chunk 1
interpres review cassian-institutes --book 6
```

Preprocessing retains prose directly under each chapter before its numbered sections as a separate introduction unit. Chunks are grouped by chapter, including that chapter's introduction and sections; unusually long chapters may produce multiple chunks within the chapter. Chapter and section unit IDs remain stable, while chunk membership and derived chunk IDs may change. Reprocess Book VI before relying on existing chunk-linked caches or review artifacts. Apparatus notes are excluded from running text and the Latin wording is retained. Provider-free setup and preprocessing establish structural compatibility and apply the pinned print-correction ledger; they do not prove translation quality. The production model configuration and original cache path are restored for desktop testing. The default CLI run ends at finalization; the new blind semantic review code remains available but is not enabled in this project until its model roles are selected and validated. See the [benchmark report](benchmark/README.md) for measured laptop outcomes and limitations.

## Terminology

No Cassian-specific terminology guidance is asserted as reviewed. The project inherits the general Latin prompts for fidelity, readable English, work-appropriate terminology, and explicit uncertainty. Add glossary entries only with source citations and human review.
