# Data and Licensing

This document records the provenance, copyright status, and redistribution policy for every corpus and data source used by Interpres.

## Summary table

| Asset | Source | Copyright / License | Redistributable? | Committed to repo? |
|-------|--------|---------------------|------------------|-------------------|
| Interpres source code | This repository | MIT | Yes | Yes |
| Jerome Book I source | Corpus Corporum (mlat.uzh.ch) | Unknown digital edition license | **No** | No |
| Cassian Book VI source | Open Greek and Latin csel-dev CTS/EpiDoc, based on Petschenig CSEL 17 (1888) | CC BY-SA 4.0 (digital witness) | Yes under license terms | No; user obtains locally |
| Clementine Vulgate | vul-complete (GitHub) | Public domain text, MIT tooling | Text: yes; tooling: MIT | No (user obtains) |
| CPDV | Following Imperfectly | Permission granted by owner | **With attribution** | No (user obtains) |
| Whitaker's Words | blagae/whitakers_words | MIT | Yes | No (git dependency) |
| Challenge cases | Curated by repo owner | Owner copyright | Yes | Yes |
| Editorial decisions | Human reviewers | Owner copyright | Yes | Yes |
| Derived artifacts | Pipeline execution | Derived | No | No |

## Detailed notes

### Jerome / Corpus Corporum

The Latin text of Jerome's *Commentaria in Ezechielem* is in the public domain as a classical text. However, the specific digital transcription in Corpus Corporum may have its own licensing terms. We have not confirmed that redistribution is permitted.

**Policy**: Do not commit corpus files. Users download from [Corpus Corporum](https://mlat.uzh.ch/browser/cps_2.HieStr.CoInEz) and place the file locally. The `scripts/bootstrap-jerome.py` script documents the acquisition steps.

### Cassian / CSEL 17 digital witness

The Cassian *Institutes*, Book VI project uses the Open Greek and Latin CTS/EpiDoc digital witness for Michael Petschenig's CSEL 17 edition (1888), pinned to csel-dev revision `2813e3a52b4206df0324299e5110e5bd0d95cee4`. The digital text is licensed CC BY-SA 4.0. Its source page describes it as OCR corrected by machine; it is not a fresh collation against the printed edition. The public-domain status of the 1888 print edition does not remove the digital witness's license obligations.

**Policy**: Do not commit `projects/cassian-institutes/book6.xml`. Users obtain the pinned XML from the source URL and keep attribution/share-alike terms with any redistribution. Acquisition and processing instructions are in [the Cassian project README](../projects/cassian-institutes/README.md).

### Clementine Vulgate

The Vulgate text is public domain. The `vul-complete` tooling is MIT-licensed. The 14MB TSV export is not committed to this repository.

**Policy**: User clones `vul-complete` and generates the TSV locally.

### CPDV

The CPDV comparison corpus is sourced from Following Imperfectly with explicit permission. It is not public domain.

**Policy**: Do not commit CPDV files. Document the source and attribution requirements. Users obtain the files from the upstream repository.

### Whitaker's Words

The `whitakers_words` package (blagae fork) is MIT-licensed. It is installed as a git dependency.

**Policy**: Not committed. Documented in `requirements.txt` and `pyproject.toml`.

## Data classification

| Classification | Description | Git action |
|----------------|-------------|------------|
| SOURCE / INPUT | Original corpus files | Not committed (user obtains) |
| DERIVED / REBUILDABLE | Preprocessed chunks, concordance, retrieval index | Not committed (rebuild from source) |
| CACHE / EPHEMERAL | Stage cache, model responses | Not committed (`.cache/`) |
| EDITORIAL / HUMAN-CREATED | Review decisions, resolutions | Committed under `projects/*/editorial/` |
| TEST FIXTURE | Challenge cases, regression data | Committed under `projects/*/challenges/` |
| THIRD-PARTY | External corpus data | Not committed (user obtains) |

## Attribution

When using CPDV, attribute:
> CPDV data sourced from Following Imperfectly (https://github.com/following-imperfectly/cpdv-json). Permission granted by the repository owner.

When using Clementine Vulgate, attribute:
> Vulgate text from the Clementine Text Project (https://bitbucket.org/clementinetextproject/), via vul-complete (https://github.com/theunpleasantowl/vul-complete). Public domain text.

When using Whitaker's Words, attribute:
> Whitaker's Words Latin dictionary (https://github.com/blagae/whitakers_words), MIT License.
