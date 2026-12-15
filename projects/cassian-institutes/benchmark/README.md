# Cassian *Institutes* VI: source and translation benchmark

**Baseline audit:** 14 December 2026; **implementation and local experiments:** 15 December 2026. This directory preserves the original cached pipeline records, corrected-source experiments and semantic challenge set. The companion chapter and annotation audit is in Following Imperfectly at `docs/audits/cassian-book-6-independent-audit-2026-12-14.md`. All model calls reported below used local Ollama; no paid provider was called.

## Inputs and reproducibility

The authoritative base is Michael Petschenig, *CSEL* 17 (1888), in [OpenGreekAndLatin TEI at pinned revision `2813e3a52b4206df0324299e5110e5bd0d95cee4`](https://raw.githubusercontent.com/OpenGreekAndLatin/csel-dev/2813e3a52b4206df0324299e5110e5bd0d95cee4/data/stoa0076c/stoa002/stoa0076c.stoa002.opp-lat2.xml), checked where suspect against [the 1888 printed scan](https://archive.org/details/corpusscriptoru00wiengoog), pp. 115–127, and the [Austrian Academy’s cleaner 2004 reprint](https://www.austriaca.at/0xc1aa5572%200x000f2fcd.pdf), whose publisher says the main text and apparatus reproduce Petschenig unchanged. Project metadata and the English edition agree on the revision, editor, volume and digital CC BY-SA 4.0 licence. The raw XML SHA-256 is `6d03f79b95468fbbfe02fd435b7a4c31bdaa338c33553268ba031c1e62b6213e`.

At discovery the matching raw XML was at `cache/projects/cassian-institutes/book6.xml`; the configured `projects/cassian-institutes/book6.xml` was absent. A byte-identical copy was put at the configured path for local parsing. Both are git-ignored; the original raw file and prior generated artifacts were not overwritten. The [source snapshot](source-snapshot.json) retains the complete normalized *transcribed* and *print-corrected* Latin, their SHA-256 hashes, 27 unit identifiers, 23 TOC headings, 34 original source annotations (25 notes, four `<unclear>` spans and five suspicious-token flags) and 25 corrected-source notes (the four spans resolved from print). The raw XML itself remains obtainable by the pinned URL and verified hash; the snapshot does not masquerade as a diplomatic XML copy. The corrected Latin SHA-256 is `2515de6e85962e510f4c0c79ed75c43135624a644a8fcbcc0edb2000d9b5e819`; the uncorrected normalized Latin SHA-256 is `8519d0a69295b578b43bc70979b3c633d136d6742a35a200c5fe384f98ef3998`.

The [correction ledger](../book6-source-corrections.json) lists **28 exact-match prose correction records** and **10 corrected TOC headings**, with source units or heading numbers and printed pages. The headings were collated against the unchanged CSEL reprint, pp. 110–112; the raw headings remain in the snapshot. The parser checks the 23-heading sequence against the 23 body chapters. Among them are `cibanus` → `clibanus` (XVII) and `DP` → `ne` (XX), both confirmed in print. In four records `{unclear}` denotes one specifically matched TEI `<unclear>` marker; the parser rejects zero or multiple matches. These changes fail if the raw SHA or exact source context differs and do not rewrite the raw XML. The four original `<unclear>` spans in XIII are resolved by the unchanged CSEL reprint on p. 122; their diplomatic state remains in the transcribed snapshot. Nine of the 28 ledger changes address XIII, including seven added from the cleaner scan. The old `artifacts/cassian-institutes/book06/` source/chunk files and stage caches remain untouched. The [original pipeline output snapshot](original-pipeline-output.jsonl) stores each chapter's latest available complete witness A, witness B and finalization record, with record hash, cache key, chunk/source fingerprint, model settings, raw output and final status. “Latest” means selected from the local cache by modification time; it does not establish that these were the exact files supplied to the earlier editorial session. Specifically, the reported historical absence of XII and XV cannot be reproduced: all 23 are in the current local cache.

## What was wrong

| Case | Independent Latin finding | A | B | Consolidated/final | Edition |
|---|---|---|---|---|---|
| I, *secundum ... certamen* | “Second struggle”; *secundum* agrees with *certamen*. | Omits ordinal | Omits | Omits | Correct |
| XVII, *clibanus* in print | Furnace image; TEI `cibanus` is transcription error. | Basket | Food | Basket | Correct |
| XVIII, *donec ... radix ... insederit* | Knowledge is barred **while** the root remains lodged. | Reverses force | Reverses force | Reverses force | Correct |
| XIX, *incorruptam* | The heart keeps bodily holiness incorrupt. | Omits adjective | Marks unresolved broken word | Drops marker and adjective | Correct |
| XX, *ne* in print | The feared result of disclosing elders' standard. | Includes `DP` | Includes `DP` | Includes `DP` | Correct |
| XXI, *Quem statum ... si* | Connecting relative plus conditional assertion. | Question | Malformed “Whom we...” | Question | Correct |
| XXII, *concretam exuberantiam* | Historical bodily surplus, not concrete material. | “Concrete abundance” | “Solid exuberance” | “Concrete abundance” | Contextual rendering |
| XXIII, *inlusiones* | Illusions or deceptions during sleep. | “Inclusions” | “Deceptions” | “Inclusions” | Correct |

The original challenge set had wrongly labelled I as a prepositional *secundum* (“according to”). The print and grammar support the ordinal. Its bad/clean cases were corrected, making the challenge a regression for omission of “second”. This is an example of a bad benchmark label that would have rewarded a translation error.

**Root causes.** XVII/XX stem from corrupt source transcription and then lexical/output propagation. XIX adds loss of an unresolved marker during consolidation. XVIII/XXI are grammatical and discourse errors shared by models or introduced in consolidation; source cleaning alone cannot solve them. XXII requires historically informed lexical judgement. XXIII shows a consolidation choice that ignored a better B reading. I shows that agreement between models, or an earlier AI-written test label, cannot establish fidelity. Deterministic source integrity checks can prevent the first class and route suspicious source tokens for review; the others require source-led semantic judgement. Current prompts already supply read-only context downstream, an independent structural parse, a prosecutor, evidence and an adjudicator, but the prosecutor sees A and B. There is no blind final-text fidelity verifier integrated in the run path, and the presence of these stages did not prevent the observed errors.

## Benchmark and baseline

[Semantic cases](semantic-cases.jsonl) has eight **development** cases from the diagnosed errors and three **held-out** controls in VI, XI and XVI. Each has an exact Latin substring, a required meaning, a forbidden meaning, severity, cause and source reference. The held-out examples were selected before any prompt tuning in this audit; they are still from the same book and are too few to measure generalisation. The cases test meaning, not exact English wording. Critical denotes reversal/omission or serious theological distortion; major denotes substantive image, grammar or qualification loss. A qualified specialist should adjudicate borderline alternatives.

A manual, source-based pass/fail review of the **specific eleven case spans**, not full-chapter accuracy, gave:

| Split | Cases | Witness A | Witness B | Old final | Current English edition |
|---|---:|---:|---:|---:|---:|
| Development | 8 | 0 pass | 1 pass (XXIII) | 0 pass | 8 pass, with XXII register open |
| Held out | 3 | 3 pass | 3 pass | 3 pass | 3 pass |

The development set was chosen *because* these failures had been found. Its pass counts cannot be reported as general translation accuracy or as evidence that A/B/final behave so poorly everywhere. B's marked uncertainty in XIX is better epistemic behaviour than the final's silent omission, though it does not pass the complete-meaning case. The final is not measurably better on this set than A; the only clear B recovery in XXIII was discarded. A/B/final are not independent gold standards. The current edition's success predates this pipeline change and reflects later editorial work, not a measured improvement from the new code.

The 23 cached finalization records report 21 `human_review`, one `unresolved` and one `corrected`; only one is marked `publication_eligible`. These are pipeline dispositions, not verified chapter-level quality scores.

## Source and context validation

A fresh parse produces 23 numbered chapters, 27 source units and 23 chapter-scoped chunks. The parser rejects missing, duplicate or nonconsecutive chapters and sections, a count other than 23, an unmatched correction, a changed raw XML hash, or missing/misaligned TOC headings. It retains both transcribed and corrected Latin and both heading versions. The four raw XIII `<unclear>` spans are print-resolved in the model-facing text; raw uncertainty remains in the snapshot. Source correction fingerprints invalidate the old translation and stage cache keys. Witness prompts now include the corrected heading and bounded adjacent Latin in explicit read-only fields; only the target Latin is to be translated.

The original stage dependency records are preserved in [baseline-stage-trace.jsonl](baseline-stage-trace.jsonl). They explain why the old consolidation failed:

| Chapter | Old prosecutor / evidence / adjudication trace | Result |
|---|---|---|
| XVII | Prosecutor noticed A's basket and B's food for corrupt `cibanus`; adjudicator suspected furnace but deferred, relying on inadequate lexical support. | Wrong basket remained. |
| XVIII | A and B shared the `donec` force reversal; structural and prosecutor stages focused on `utra gratia`, even asserting an erroneous `utrumque` reading. | Reversal survived all stages. |
| XIX | B marked its broken-word uncertainty; adjudication selected A and did not restore *incorruptam*. | Adjective and marker disappeared. |
| XXI | Prosecutor challenged B's subject/object handling but did not identify A's connecting-relative error; adjudicator selected A. | Question survived. |
| XXIII | B rendered *inlusiones* as deceptions; adjudicator itself identified A's “inclusions” as an error but selected A without a corresponding edit. | Better B reading discarded. |

These traces show failures of source-led selection and structured finding enforcement, beyond damaged input. A general instruction that source evidence outranks fluent English was already in the adjudicator prompt, but did not prevent the recorded outcomes. The old `publication_eligible` field was true for one of 23 cached finalizations despite the absence of blind semantic or human editorial approval; that field is not a release decision. A new deterministic guard records and routes any witness `[UNCERTAIN: ...]` marker that disappears from consolidation to human review, preventing the XIX-style silent loss from receiving automatic approval.

## Corrected-source and context experiments

The laptop used for these experiments has 16 GiB unified memory. The configured production B (24B) and structural/adjudicator (27B) models were unavailable or unsuitable to run alongside the other roles there. An experimental local profile temporarily substituted Mistral 7B and Qwen 9B for these roles; that profile has now been removed from the project configuration so the desktop run uses the previously selected production models. These laptop results are **not production-model comparisons** and do not establish desktop throughput or feasibility. The production Qwen 9B witness A was run on all eight development chapters before and after the context prompt change, with the corrected source and complete target chapters. The original A/B/final came from preserved cache. Selected-case pass counts are not translation accuracy estimates.

| Split / output | Selected meaning cases passed | Observation |
|---|---:|---|
| Development, original A / B / final | 0/8 · 1/8 · 0/8 | Historical source and prompts. |
| Development, corrected source, original A prompt | 2/8 | XVII now says furnace; XX renders the restored *ne* conditional. |
| Development, corrected source plus heading/context, A | 2/8 | No net gain from added context; I, XVIII, XIX, XXI, XXII and XXIII still fail their selected meanings. |
| Held out, original A / B / final | 3/3 each | Original controls. |
| Held out, corrected source plus heading/context, A | 3/3 | VI, XI and XVI retain the required meanings. |

Raw outputs, source fingerprints, model settings, provider attempts and elapsed times are in [corrected-source-witness-a.jsonl](corrected-source-witness-a.jsonl), [context-witness-a.jsonl](context-witness-a.jsonl) and [context-heldout-witness-a.jsonl](context-heldout-witness-a.jsonl). Context did not duplicate adjacent passages in these inspected outputs. The held-out cases were evaluated only after the prompt was fixed; they were not used to tune it.

One full local-profile run of **XVII** reached finalization; its model outputs, provider attempts, timestamps, and all three semantic-stage iterations are preserved in [local-chapter-17-stage-trace.json](local-chapter-17-stage-trace.json). Both newly generated witnesses used “furnace,” and the final draft kept it: a source-correction gain over the old basket. The initial prosecutor wrongly challenged that correct word because the local Whitaker's Words lookup did not supply *clibanus*. The adjudicator retained “furnace” but still requested human review. This is one chapter, not evidence that the consolidator has recovered the other six failures. The full local run took over ten minutes, including an adjudicator initial call of about 6½ minutes; a 23-chapter run at that rate would consume several hours and would still use weaker substitute roles.

## Blind final review and correction experiment

The implemented [semantic review stage](../../../interpres/semantic_review.py) receives corrected target Latin, the consolidated English, and read-only heading/context, without A, B, prior decisions, benchmark labels or the edited edition. It preserves the initial findings, verification passes, proposed revisions and reasons. It accepts up to the configured number of narrow corrections only if exact source and English spans validate, the change remains within a word budget, and an independently checked pass has fewer definite major findings without new ones. The default is one attempt, with an absolute maximum of two. Source uncertainty, semantic state, human editorial state and publication approval appear as separate audit fields. The automated stage keeps human editorial approval and publication approval false; the review view separately reports whether a current, conflict-free human editorial revision has been completed. This stage is disabled in the restored Cassian project configuration pending desktop model selection and validation.

[Blind probe records](verifier-probes.jsonl) show the local verifier is **not validated for publication**. On old XVIII, Qwen 14B returned no major finding after the prompt was narrowed to substantive errors; the same model also missed the error in an aligned sentence probe and with thinking enabled. It returned no finding for old XXIII. Qwen 9B also missed XXIII. Mistral 7B broke the structured output contract. Gemma 12B generated seven purported major findings on XVIII, all stylistic or grammatically mistaken, while missing the reversal. None received an answer key. Earlier Qwen output had eight mostly spurious findings. A fluent empty verifier result is therefore not treated as proof of fidelity.

The integrated semantic runs on corrected XVII raised a likely false positive: they objected to “Nebuchadnezzar” where Cassian writes “the Babylonian king.” In the first and latest runs, the corrector cited the wrong Latin span, so the exact-span guard rejected the edit after two calls. In the middle run, it proposed “the Babylonian,” dropping *rex* (king); a separate recheck flagged that loss alongside two spurious issues. That three-call revision was rejected. Every run retained the original English and initial finding with `semantic_status: needs_review`. These are measured **safe failures**, not successful correction. The experimental Cassian setting used `validated_for_publication: false`, so even an empty findings list could not mark a chapter automatically ready. The semantic stage is useful as an audit trail and safety gate, but current local models did not demonstrate reliable detection or repair of the critical grammatical case.

Desktop production-model check, after transferring this uncommitted checkout, activating its virtual environment, starting `ollama serve`, and installing the configured models:

```
python -m unittest discover -s tests
python -m interpres.cli preprocess cassian-institutes --book 6
python -m interpres.cli run cassian-institutes --book 6 --chunk 17 --through finalize --profile production
python projects/cassian-institutes/benchmark/run_witness_cases.py --split development
python projects/cassian-institutes/benchmark/run_witness_cases.py --split held_out
```

The [probe script](probe_verifier.py) was used for the laptop verifier experiments; it appends raw model responses and timing if run separately. [run_witness_cases.py](run_witness_cases.py) writes new current-prompt witness outputs without overwriting preserved experiments. The `context-*.jsonl` files preserve the measured witness outputs. All publication decisions remain subject to qualified human source review. A fresh 23-chapter English translation was **not** launched on the laptop. The production desktop has an RTX 4070, but its run performance and output quality remain unmeasured. The existing Following Imperfectly edition was not overwritten.

## Jerome readiness

**Pilot not ready.** The [implementation notes](../../../docs/jerome-implementation.md) and [Jerome project metadata](../../jerome-ezekiel/project.yaml) point to Corpus Corporum's PL-based *Commentaria in Ezechielem* Book I, but the configured `projects/jerome-ezekiel/book1.txt` is absent and the digital edition's reuse terms have not been established in the project. Existing challenge fixtures refer to real Book I spans but are not a newly selected, unseen pilot. More decisively, the Cassian local verifier missed a known grammatical reversal and the bounded correction attempt did not repair its finding. Those are direct failures of the required pilot gate.

A later representative pilot should use a pinned, rights-cleared Latin source and passages with a prologue/book transition, embedded biblical quotation, explicit Hebrew/Greek reading comparisons, and literal/allegorical interpretation. Jerome needs his own terminology and variant protocol: translate the biblical wording he actually cites, with no modern Bible normalisation or Cassian glossary transfer. No Jerome model run or fourteen-book launch was made.

## Verification and open items

The environment failures were resolved without changing source semantics: the Windows path assertion is portable, the missing Jerome lineage test skips only when its local cache is absent, and `whitakers-words` is installed in the project virtual environment. The full Interpres suite passes **286 tests with five skips**. The source/context, semantic guard and review integration tests are included. Following Imperfectly's edition validator passed **91 entries / 718 annotations**. `astro check` reported **0 errors, 0 warnings and five informational hints**; the full build, including Pagefind and build report, completed. Vite emitted a nonblocking code-splitting warning. `git diff --check` passes. Neither repository was committed, pushed, deployed or published.

The measured laptop verifier configurations did not catch XVIII, and the correction model failed its one integrated repair attempt. Whether the restored production model configuration improves the fresh translation on the desktop is an open experiment. The prior benchmark's 8 development cases remain selected failures, not a representative sample. A specialist Latinist must still review the complete Book VI edition and the five qualified annotation claims. No paid external API was used.
