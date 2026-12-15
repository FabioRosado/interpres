from __future__ import annotations

import json
from typing import Any, Callable


SUBSTANTIVE = {"critical", "major"}
REVIEW_POLICY_VERSION = 6

VERIFICATION_SCHEMA: dict[str, Any] = {
    "type": "object",
    "properties": {"findings": {"type": "array", "maxItems": 8, "items": {
        "type": "object",
        "properties": {
            "latin": {"type": "string"}, "english": {"type": "string"},
            "category": {"type": "string", "enum": [
                "omission", "addition", "reversal", "grammar", "lexical", "qualification",
                "pronoun", "theology", "imagery", "quotation", "historical_term",
                "source_uncertainty", "other",
            ]},
            "severity": {"type": "string", "enum": ["critical", "major"]},
            "confidence": {"type": "string", "enum": ["definite", "uncertain"]},
            "explanation": {"type": "string"}, "proposed": {"type": "string"},
        },
        "required": ["latin", "english", "category", "severity", "confidence", "explanation", "proposed"],
        "additionalProperties": False,
    }}},
    "required": ["findings"],
    "additionalProperties": False,
}

CORRECTION_SCHEMA: dict[str, Any] = {
    "type": "object",
    "properties": {
        "decisions": {"type": "array", "items": {"type": "object", "properties": {
            "latin": {"type": "string"},
            "action": {"type": "string", "enum": ["corrected", "rejected", "unresolved"]},
            "justification": {"type": "string"},
        }, "required": ["latin", "action", "justification"], "additionalProperties": False}},
        "edits": {"type": "array", "maxItems": 3, "items": {"type": "object", "properties": {
            "latin": {"type": "string"}, "old": {"type": "string"},
            "new": {"type": "string"}, "justification": {"type": "string"},
        }, "required": ["latin", "old", "new", "justification"], "additionalProperties": False}},
    },
    "required": ["decisions", "edits"],
    "additionalProperties": False,
}


def verification_prompt(chunk: dict[str, Any], english: str) -> str:
    """The first pass is blind to witnesses and prior decisions."""

    return f"""Check this English translation against the authoritative Latin.
Compare each Latin sentence with its corresponding English in order. First
check logical force: negation and its scope, conditions, time relations, and
connecting relatives. Then check actors/actions, omitted qualifications,
theological distinctions, imagery, quotations, and historical terms.
Report only critical or major meaning errors supported by the Latin. A minor
synonym difference or stylistic preference is not a finding. Do not invent a
difference merely to return a finding. Agreement, fluency and familiar biblical
wording are not evidence. Quote short exact spans from TARGET_LATIN and
ENGLISH_TO_VERIFY; never quote Latin in the English field. For an omission,
english may be empty. Distinguish a definite error from an uncertain reading.
If no critical or major issue is supported, return an empty findings list.
Do not include scratchpad reasoning or self-correction in JSON strings.

Return JSON only: {{"findings":[{{"latin":"exact source substring",
"english":"exact translation substring or empty","category":"omission|addition|reversal|grammar|lexical|qualification|pronoun|theology|imagery|quotation|historical_term|source_uncertainty|other",
"severity":"critical|major","confidence":"definite|uncertain",
"explanation":"source-based reason","proposed":"faithful alternative or empty"}}]}}.
At most eight findings. Do not cite dictionaries or other sources unless supplied.

<CHAPTER_HEADING read_only="true">{chunk.get('chapter_heading') or '[None]'}</CHAPTER_HEADING>
<CONTEXT_BEFORE read_only="true">{str(chunk.get('context_before') or '[None]')[-600:]}</CONTEXT_BEFORE>
<TARGET_LATIN>{chunk.get('source_text') or chunk.get('target_latin') or ''}</TARGET_LATIN>
<CONTEXT_AFTER read_only="true">{str(chunk.get('context_after') or '[None]')[:600]}</CONTEXT_AFTER>
<ENGLISH_TO_VERIFY>{english}</ENGLISH_TO_VERIFY>
"""


def validate_verification(value: dict[str, Any], latin: str, english: str) -> dict[str, Any]:
    findings = value.get("findings")
    if not isinstance(findings, list) or len(findings) > 8:
        raise ValueError("semantic findings must be a list of at most eight")
    allowed_categories = {
        "omission", "addition", "reversal", "grammar", "lexical",
        "qualification", "pronoun", "theology", "imagery", "quotation",
        "historical_term", "source_uncertainty", "other",
    }
    for item in findings:
        if not isinstance(item, dict):
            raise ValueError("semantic finding must be an object")
        source_span = item.get("latin")
        english_span = item.get("english")
        if not isinstance(source_span, str) or not source_span.strip() or source_span not in latin:
            raise ValueError("semantic finding must quote an exact Latin span")
        if not isinstance(english_span, str) or (english_span and english_span not in english):
            raise ValueError("semantic finding must quote an exact English span or empty")
        if item.get("category") not in allowed_categories:
            raise ValueError("semantic finding has unknown category")
        if item.get("severity") not in SUBSTANTIVE:
            raise ValueError("semantic finding has unknown severity")
        if item.get("confidence") not in {"definite", "uncertain"}:
            raise ValueError("semantic finding has unknown confidence")
        if not isinstance(item.get("explanation"), str) or not item["explanation"].strip():
            raise ValueError("semantic finding needs a source-based explanation")
        if not isinstance(item.get("proposed"), str):
            raise ValueError("semantic finding needs a proposed alternative or empty")
        source_matches = latin.count(source_span)
        source_start = latin.find(source_span)
        item["latin_locator"] = {"start": source_start, "end": source_start + len(source_span),
                                 "matches": source_matches, "ambiguous": source_matches != 1}
        if english_span:
            english_matches = english.count(english_span)
            english_start = english.find(english_span)
            item["english_locator"] = {"start": english_start,
                                       "end": english_start + len(english_span),
                                       "matches": english_matches, "ambiguous": english_matches != 1}
    return {"findings": findings}


def correction_prompt(
    chunk: dict[str, Any], english: str, findings: list[dict[str, Any]]
) -> str:
    return f"""Resolve these definite substantive findings against the Latin.
For each, either make a narrow exact-substring edit or reject it with a
source-based justification. Preserve all unrelated English and every uncertainty
marker. Do not alter wording merely for style. If evidence is insufficient,
leave the text unchanged and mark the finding unresolved.

Return JSON only: {{"decisions":[{{"latin":"exact finding Latin span",
"action":"corrected|rejected|unresolved","justification":"source-based reason"}}],
"edits":[{{"latin":"exact finding Latin span","old":"unique exact English substring",
"new":"replacement English","justification":"source-based reason"}}]}}.
At most three edits. Each old substring must occur exactly once in the evolving
translation, and each edit must address a listed finding. No full translation.

<TARGET_LATIN>{chunk.get('source_text') or chunk.get('target_latin') or ''}</TARGET_LATIN>
<CURRENT_ENGLISH>{english}</CURRENT_ENGLISH>
<FINDINGS>{json.dumps(findings, ensure_ascii=False)}</FINDINGS>
"""


def apply_correction(
    value: dict[str, Any], english: str, findings: list[dict[str, Any]],
    *, max_changed_words: int,
) -> tuple[str, list[dict[str, Any]]]:
    decisions = value.get("decisions")
    edits = value.get("edits")
    if not isinstance(decisions, list) or not isinstance(edits, list) or len(edits) > 3:
        raise ValueError("correction needs decisions and at most three edits")
    allowed = {item["latin"] for item in findings}
    seen: set[str] = set()
    for item in decisions:
        if not isinstance(item, dict) or item.get("latin") not in allowed:
            raise ValueError("correction decision must refer to a finding")
        if item.get("action") not in {"corrected", "rejected", "unresolved"}:
            raise ValueError("correction decision has unknown action")
        if not isinstance(item.get("justification"), str) or not item["justification"].strip():
            raise ValueError("correction decision needs justification")
        seen.add(item["latin"])
    if seen != allowed:
        raise ValueError("correction must decide every submitted finding")
    changed_words = 0
    revised = english
    edited_spans: set[str] = set()
    for edit in edits:
        if not isinstance(edit, dict) or edit.get("latin") not in allowed:
            raise ValueError("correction edit must refer to a finding")
        old, new = edit.get("old"), edit.get("new")
        if not isinstance(old, str) or not old.strip() or not isinstance(new, str) or not new.strip():
            raise ValueError("correction edit needs nonempty old and new text")
        if old == new or revised.count(old) != 1:
            raise ValueError("correction old text must match evolving draft exactly once")
        if not isinstance(edit.get("justification"), str) or not edit["justification"].strip():
            raise ValueError("correction edit needs source-based justification")
        changed_words += max(len(old.split()), len(new.split()))
        if changed_words > max_changed_words:
            raise ValueError("correction exceeds changed-word budget")
        revised = revised.replace(old, new, 1)
        edited_spans.add(edit["latin"])
    for item in decisions:
        if (item["action"] == "corrected") != (item["latin"] in edited_spans):
            raise ValueError("corrected decisions must correspond to edits")
    return revised, decisions


def run_semantic_review(
    chunk: dict[str, Any], english: str,
    verify: Callable[[str], dict[str, Any]],
    correct: Callable[[str, list[dict[str, Any]]], dict[str, Any]],
    *, max_attempts: int = 1, max_changed_words: int = 60,
    validated_verifier: bool = False,
) -> dict[str, Any]:
    """Preserve each pass; accept a revision only if no new major issue appears."""

    if max_attempts < 0 or max_attempts > 2:
        raise ValueError("semantic correction attempts must be between zero and two")
    latin = str(chunk.get("source_text") or chunk.get("target_latin") or "")
    first = validate_verification(verify(english), latin, english)
    passes = [{"english": english, **first}]
    revisions: list[dict[str, Any]] = []
    current = english
    for _ in range(max_attempts):
        definite = [
            item for item in passes[-1]["findings"]
            if item["severity"] in SUBSTANTIVE and item["confidence"] == "definite"
            and not item["latin_locator"]["ambiguous"]
        ]
        if not definite:
            break
        try:
            proposed, decisions = apply_correction(
                correct(current, definite), current, definite,
                max_changed_words=max_changed_words,
            )
        except Exception as exc:
            revisions.append({"before": current, "after": current, "decisions": [],
                              "accepted": False, "reason": "correction_failed",
                              "error": f"{type(exc).__name__}: {exc}"})
            break
        if proposed == current:
            revisions.append({"before": current, "after": proposed, "decisions": decisions, "accepted": False, "reason": "no_change"})
            break
        try:
            checked = validate_verification(verify(proposed), latin, proposed)
        except Exception as exc:
            revisions.append({"before": current, "after": proposed, "decisions": decisions,
                              "accepted": False, "reason": "reverification_failed",
                              "error": f"{type(exc).__name__}: {exc}"})
            break
        passes.append({"english": proposed, **checked})
        old_spans = {item["latin"] for item in definite}
        new_major = [
            item for item in checked["findings"]
            if item["severity"] in SUBSTANTIVE and item["confidence"] == "definite"
        ]
        introduced = any(item["latin"] not in old_spans for item in new_major)
        improved = validated_verifier and len(new_major) < len(definite) and not introduced
        revisions.append({"before": current, "after": proposed, "decisions": decisions,
                          "accepted": improved, "reason": (
                              "fewer_findings" if improved else
                              "unvalidated_verifier" if not validated_verifier else
                              "no_improvement_or_new_issue"
                          )})
        if not improved:
            break
        current = proposed
    selected_pass = next(item for item in reversed(passes) if item["english"] == current)
    unresolved = [
        item for item in selected_pass["findings"]
        if item["severity"] in SUBSTANTIVE
    ]
    return {
        "policy_version": REVIEW_POLICY_VERSION,
        "initial_findings": first["findings"],
        "verification_passes": passes,
        "revisions": revisions,
        "final_draft": current,
        "unresolved_findings": unresolved,
        "semantic_status": (
            "needs_review" if unresolved else
            "verified_draft" if validated_verifier else "unvalidated_verifier"
        ),
        "automated_semantic_ready": not unresolved and validated_verifier,
        "verifier_validated_for_publication": validated_verifier,
        "human_editorial_approved": False,
        "publication_approved": False,
    }
