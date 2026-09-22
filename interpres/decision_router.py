from __future__ import annotations

import json
from copy import deepcopy
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any, Protocol

from .cache import canonical_digest, utc_now

ROUTING_DECISION_SCHEMA_VERSION = "interpres-routing-decision-v2"
ROUTING_SHADOW_LOG_SCHEMA_VERSION = "interpres-routing-shadow-events-v2"
ROUTER_SCHEMA_VERSION = 1
ROUTER_POLICY_VERSION = 2
EVALUATION_POLICY_VERSION = 2
LAYA_POLICY_VERSION = 1
RISK_LEVELS = {"low", "medium", "high"}

REASON_CONTEXT_INVALID = "context_invalid"
REASON_WITNESS_QUORUM = "witness_quorum_not_both_valid"
REASON_AUTOMATIC_ACCEPTANCE = "automatic_acceptance_disallowed"
REASON_DETERMINISTIC_HIGH = "deterministic_high_signal"
REASON_DETERMINISTIC_REVIEW = "deterministic_review_signal"
REASON_PRE_PROSECUTOR_CLEAR = "pre_prosecutor_checks_clear"
REASON_LAYA_LOW = "laya_risk_low"
REASON_LAYA_MEDIUM = "laya_risk_medium"
REASON_LAYA_HIGH = "laya_risk_high"

CAUSE_INVALID_EXACT_EDIT = "invalid_exact_edit"
CAUSE_UNSUPPORTED_EVIDENCE_REFERENCE = "unsupported_evidence_reference"
CAUSE_UNRESOLVED_SEMANTIC_ISSUE = "unresolved_semantic_issue"
CAUSE_HIGH_SEVERITY_FINAL_CHECK = "high_severity_final_check"
CAUSE_ADJUDICATOR_EDIT_SCOPE_FAILURE = "adjudicator_edit_scope_failure"
CAUSE_WITNESS_VALIDATION_FAILURE = "witness_validation_failure"
CAUSE_PROSECUTOR_CHALLENGE = "prosecutor_challenge"
CAUSE_ADJUDICATOR_CORRECTION = "adjudicator_correction"

EVALUATION_MATCHED_SAFE = "matched_safe"
EVALUATION_GENUINE_ROUTER_MISS = "genuine_router_miss"
EVALUATION_DOWNSTREAM_MODEL_FAILURE = "downstream_model_failure"
EVALUATION_DETERMINISTIC_FALSE_POSITIVE = "deterministic_false_positive"
EVALUATION_GENUINE_ESCALATION = "genuine_escalation"
EVALUATION_UNCLEAR = "unclear"

_GATE_FIELDS = {
    "quorum",
    "mode",
    "automatic_acceptance_allowed",
    "valid_witnesses",
    "invalid_witnesses",
    "allowed_base_witnesses",
}
_METADATA_FIELDS = {
    "chunk_id",
    "source_fingerprint",
    "source_unit_ids",
    "annotation_count",
    "annotation_types",
}


def _sanitize_gate(value: Any) -> dict[str, Any]:
    if not isinstance(value, dict):
        return {}
    return deepcopy({key: value[key] for key in _GATE_FIELDS if key in value})


def _sanitize_findings(value: Any) -> dict[str, Any]:
    if not isinstance(value, dict):
        return {}
    findings = value.get("findings")
    if not isinstance(findings, list):
        return {"findings": None}
    return {
        "findings": [
            {
                **{key: item.get(key) for key in ("check", "status", "severity")},
                "witness": (
                    item.get("evidence", {}).get("witness")
                    if isinstance(item.get("evidence"), dict)
                    else None
                ),
            }
            if isinstance(item, dict)
            else None
            for item in findings
        ]
    }


def _sanitize_metadata(value: Any) -> dict[str, Any]:
    if not isinstance(value, dict):
        return {}
    return deepcopy({key: value[key] for key in _METADATA_FIELDS if key in value})


@dataclass(frozen=True)
class RoutingContext:
    """Bounded pre-prosecutor input for an advisory routing decision."""

    project_id: str
    task_type: str
    source_language: str
    source_text: str
    witness_a: str
    witness_b: str
    witness_gate: dict[str, Any]
    deterministic_checks: dict[str, Any]
    metadata: dict[str, Any] = field(default_factory=dict)

    def __post_init__(self) -> None:
        # Allowlisting and copying prevents later mutation or accidental
        # downstream fields in supplied records from changing this context.
        object.__setattr__(self, "witness_gate", _sanitize_gate(self.witness_gate))
        object.__setattr__(
            self,
            "deterministic_checks",
            _sanitize_findings(self.deterministic_checks),
        )
        object.__setattr__(self, "metadata", _sanitize_metadata(self.metadata))

    def to_record(self) -> dict[str, Any]:
        return asdict(self)

    def digest(self) -> str:
        return canonical_digest(self.to_record())

    def telemetry_summary(self) -> dict[str, Any]:
        """Return sufficient deterministic features without logging full text."""

        return {
            "project_id": self.project_id,
            "task_type": self.task_type,
            "source_language": self.source_language,
            "source": {
                "sha256": canonical_digest(self.source_text),
                "chars": len(self.source_text),
            },
            "witnesses": {
                "a": {
                    "sha256": canonical_digest(self.witness_a),
                    "chars": len(self.witness_a),
                },
                "b": {
                    "sha256": canonical_digest(self.witness_b),
                    "chars": len(self.witness_b),
                },
            },
            "witness_gate": deepcopy(self.witness_gate),
            "deterministic_checks": deepcopy(self.deterministic_checks),
            "metadata": deepcopy(self.metadata),
        }


@dataclass(frozen=True)
class RoutingDecision:
    """Stable internal result consumed by shadow-mode evaluation."""

    risk: str
    prosecutor_needed: bool
    research_needed: bool
    human_review_recommended: bool
    reason_codes: list[str]
    reasons: list[str]
    confidence: dict[str, float] = field(default_factory=dict)
    router: str = "deterministic"
    policy_version: int = ROUTER_POLICY_VERSION
    raw: dict[str, Any] = field(default_factory=dict)

    def __post_init__(self) -> None:
        if self.risk not in RISK_LEVELS:
            raise ValueError(f"Unsupported routing risk: {self.risk!r}")
        if not self.reason_codes:
            raise ValueError("RoutingDecision requires at least one reason code")
        if not self.reasons:
            raise ValueError("RoutingDecision requires at least one explanation")

    def to_record(self) -> dict[str, Any]:
        return {
            "schema_version": ROUTING_DECISION_SCHEMA_VERSION,
            **asdict(self),
        }


class DecisionRouter(Protocol):
    name: str

    def decide(self, context: RoutingContext) -> RoutingDecision:
        """Return an advisory routing decision without changing execution."""


class DeterministicDecisionRouter:
    """Conservative baseline over existing pre-prosecutor signals."""

    name = "deterministic"

    @staticmethod
    def _high(
        code: str,
        reason: str,
        *,
        raw: dict[str, Any] | None = None,
    ) -> RoutingDecision:
        return RoutingDecision(
            risk="high",
            prosecutor_needed=True,
            research_needed=True,
            human_review_recommended=True,
            reason_codes=[code],
            reasons=[reason],
            confidence={"deterministic": 1.0},
            router="deterministic",
            raw=raw or {},
        )

    def decide(self, context: RoutingContext) -> RoutingDecision:
        missing_text = [
            name
            for name, value in (
                ("project_id", context.project_id),
                ("task_type", context.task_type),
                ("source_language", context.source_language),
                ("source_text", context.source_text),
                ("witness_a", context.witness_a),
                ("witness_b", context.witness_b),
            )
            if not isinstance(value, str) or not value.strip()
        ]
        gate = context.witness_gate
        checks = context.deterministic_checks
        findings = checks.get("findings") if isinstance(checks, dict) else None
        if missing_text or not gate or not isinstance(findings, list):
            return self._high(
                REASON_CONTEXT_INVALID,
                "required pre-prosecutor routing state is missing or malformed",
                raw={"missing_or_invalid": missing_text or ["gate_or_findings"]},
            )

        malformed_findings = [
            index
            for index, item in enumerate(findings)
            if not isinstance(item, dict)
            or not isinstance(item.get("check"), str)
            or not item.get("check")
            or item.get("status")
            not in {"pass", "warning", "failure", "unavailable"}
            or item.get("severity") not in {"low", "medium", "high"}
        ]
        if malformed_findings:
            return self._high(
                REASON_CONTEXT_INVALID,
                "deterministic findings contain unknown or malformed state",
                raw={"malformed_finding_indices": malformed_findings},
            )

        quorum = gate.get("quorum")
        automatic_allowed = gate.get("automatic_acceptance_allowed")
        if quorum != "both_valid":
            return self._high(
                REASON_WITNESS_QUORUM,
                f"witness quorum is {quorum or 'not_recorded'}; fail closed",
            )
        if automatic_allowed is not True:
            return self._high(
                REASON_AUTOMATIC_ACCEPTANCE,
                "automatic acceptance is absent, false, or malformed; fail closed",
            )
        valid_witnesses = gate.get("valid_witnesses")
        invalid_witnesses = gate.get("invalid_witnesses")
        allowed_bases = gate.get("allowed_base_witnesses")
        if (
            gate.get("mode") != "normal"
            or not isinstance(valid_witnesses, list)
            or set(valid_witnesses) != {"witness_a", "witness_b"}
            or not isinstance(invalid_witnesses, list)
            or invalid_witnesses
            or not isinstance(allowed_bases, list)
            or set(allowed_bases) != {"a", "b"}
        ):
            return self._high(
                REASON_CONTEXT_INVALID,
                "both-valid witness gate fields are missing or incoherent",
            )

        high_signals = [
            item
            for item in findings
            if item["status"] in {"failure", "unavailable"}
            or (item["status"] == "warning" and item["severity"] == "high")
        ]
        review_signals = [
            item
            for item in findings
            if item["status"] == "warning" and item not in high_signals
        ]
        if high_signals:
            labels = sorted({str(item["check"]) for item in high_signals})
            return self._high(
                REASON_DETERMINISTIC_HIGH,
                "blocking deterministic signal: " + ", ".join(labels),
                raw={"finding_codes": labels},
            )
        if review_signals:
            labels = sorted({str(item["check"]) for item in review_signals})
            return RoutingDecision(
                risk="medium",
                prosecutor_needed=True,
                research_needed=False,
                human_review_recommended=True,
                reason_codes=[REASON_DETERMINISTIC_REVIEW],
                reasons=["deterministic review signal: " + ", ".join(labels)],
                confidence={"deterministic": 1.0},
                router=self.name,
                raw={"finding_codes": labels},
            )

        return RoutingDecision(
            risk="low",
            prosecutor_needed=False,
            research_needed=False,
            human_review_recommended=False,
            reason_codes=[REASON_PRE_PROSECUTOR_CLEAR],
            reasons=[
                "both witnesses are valid and deterministic checks contain only passes"
            ],
            confidence={"deterministic": 1.0},
            router=self.name,
        )


class LayaDecisionRouter:
    """Optional Laya-backed second opinion over bounded pre-prosecutor state."""

    name = "laya"

    def __init__(
        self,
        *,
        model: str = "english",
        device: str | None = None,
        threshold: float = 0.5,
        excerpt_chars: int = 320,
        client: Any | None = None,
    ) -> None:
        if not 0.0 <= threshold <= 1.0:
            raise ValueError("Laya decision threshold must be between 0 and 1")
        if excerpt_chars < 80:
            raise ValueError("Laya excerpt_chars must be at least 80")
        self.model = model
        self.device = device
        self.threshold = threshold
        self.excerpt_chars = excerpt_chars
        self._client = client

    @classmethod
    def from_config(cls, value: dict[str, Any]) -> LayaDecisionRouter:
        return cls(
            model=str(value.get("model") or "english"),
            device=(str(value["device"]) if value.get("device") else None),
            threshold=float(value.get("threshold", 0.5)),
            excerpt_chars=int(value.get("excerpt_chars", 320)),
        )

    def _get_client(self) -> Any:
        if self._client is None:
            try:
                from laya import Router
            except ImportError as exc:
                raise RuntimeError(
                    "Laya shadow routing requires the optional 'laya' dependency"
                ) from exc
            self._client = Router(
                device=self.device,
                default="english",
                max_loaded=1,
            )
        return self._client

    def _excerpt(self, value: str) -> str:
        if len(value) <= self.excerpt_chars:
            return value
        marker = "\n...[middle omitted]...\n"
        remaining = self.excerpt_chars - len(marker)
        left = remaining // 2
        right = remaining - left
        return value[:left] + marker + value[-right:]

    def _state(self, context: RoutingContext) -> dict[str, Any]:
        findings = [
            item
            for item in context.deterministic_checks.get("findings", [])
            if isinstance(item, dict) and item.get("status") != "pass"
        ]
        return {
            "task": context.task_type,
            "source_language": context.source_language,
            "witness_quorum": context.witness_gate.get("quorum"),
            "automatic_acceptance_allowed": context.witness_gate.get(
                "automatic_acceptance_allowed"
            ),
            "deterministic_findings": findings,
            "source_excerpt": self._excerpt(context.source_text),
            "witness_a_excerpt": self._excerpt(context.witness_a),
            "witness_b_excerpt": self._excerpt(context.witness_b),
        }

    @staticmethod
    def _questions() -> dict[str, dict[str, Any]]:
        return {
            "risk": {
                "type": "choice",
                "instructions": (
                    "Classify the risk that these candidate modernizations need "
                    "substantive downstream review."
                ),
                "criteria": {
                    "low": "both candidates appear safe and checks show no issue",
                    "medium": "a bounded issue or uncertainty merits review",
                    "high": "a serious, malformed, or unsupported state requires review",
                },
            },
            "prosecutor_needed": {
                "type": "noul",
                "instructions": (
                    "Is adversarial prosecutor review needed before accepting a candidate?"
                ),
            },
            "research_needed": {
                "type": "noul",
                "instructions": (
                    "Is external or corpus research needed to resolve the visible risk?"
                ),
            },
            "human_review_recommended": {
                "type": "noul",
                "instructions": (
                    "Should a human review this unit before publication?"
                ),
            },
        }

    @staticmethod
    def _answer(result: dict[str, Any], question: str) -> dict[str, Any]:
        answers = result.get("answers")
        if not isinstance(answers, dict) or not isinstance(answers.get(question), dict):
            raise ValueError(f"Laya output is missing answer {question!r}")
        return answers[question]

    def decide(self, context: RoutingContext) -> RoutingDecision:
        state = self._state(context)
        result = self._get_client().predict(
            state,
            self._questions(),
            model=self.model,
        )
        if not isinstance(result, dict):
            raise ValueError("Laya output must be an object")
        risk_answer = self._answer(result, "risk")
        risk = risk_answer.get("choice")
        if risk not in RISK_LEVELS:
            raise ValueError(f"Laya returned unsupported risk {risk!r}")

        probabilities: dict[str, float] = {}
        booleans: dict[str, bool] = {}
        confidence = {"risk": float(risk_answer.get("confidence", 0.0))}
        for question in (
            "prosecutor_needed",
            "research_needed",
            "human_review_recommended",
        ):
            answer = self._answer(result, question)
            probability = float(answer.get("noul"))
            if not 0.0 <= probability <= 1.0:
                raise ValueError(
                    f"Laya returned invalid probability for {question!r}"
                )
            probabilities[question] = probability
            booleans[question] = probability >= self.threshold
            confidence[question] = float(answer.get("confidence", 0.0))

        reason_code = {
            "low": REASON_LAYA_LOW,
            "medium": REASON_LAYA_MEDIUM,
            "high": REASON_LAYA_HIGH,
        }[risk]
        return RoutingDecision(
            risk=risk,
            prosecutor_needed=booleans["prosecutor_needed"],
            research_needed=booleans["research_needed"],
            human_review_recommended=booleans["human_review_recommended"],
            reason_codes=[reason_code],
            reasons=[f"Laya classified pre-prosecutor risk as {risk}"],
            confidence=confidence,
            router=self.name,
            policy_version=LAYA_POLICY_VERSION,
            raw={
                "model": self.model,
                "threshold": self.threshold,
                "probabilities": probabilities,
                "answers": deepcopy(result.get("answers") or {}),
                "usage": deepcopy(result.get("usage") or {}),
                "routing": deepcopy(result.get("routing") or {}),
                "state_digest": canonical_digest(state),
            },
        )


def routing_context_from_records(
    *,
    chunk: dict[str, Any],
    records: dict[str, dict[str, Any]],
    project: dict[str, Any] | None = None,
) -> RoutingContext:
    """Build a context exclusively from stages available before prosecution."""

    project_data = project or chunk.get("project") or {}
    witness_a = (records.get("witness_a", {}).get("output") or {}).get(
        "translation", ""
    )
    witness_b = (records.get("witness_b", {}).get("output") or {}).get(
        "translation", ""
    )
    annotations = chunk.get("annotations")
    annotations = annotations if isinstance(annotations, list) else []
    source = chunk.get("source") if isinstance(chunk.get("source"), dict) else {}
    return RoutingContext(
        project_id=str(project_data.get("id") or chunk.get("project_id") or ""),
        task_type=str(project_data.get("task_type") or chunk.get("task_type") or ""),
        source_language=str(
            project_data.get("source_language")
            or chunk.get("source_language")
            or ""
        ),
        source_text=str(chunk.get("source_text") or chunk.get("target_latin") or ""),
        witness_a=str(witness_a or ""),
        witness_b=str(witness_b or ""),
        witness_gate=records.get("witness_gate", {}).get("output") or {},
        deterministic_checks=(
            records.get("deterministic_checks", {}).get("output") or {}
        ),
        metadata={
            "chunk_id": chunk.get("chunk_id"),
            "source_fingerprint": chunk.get("source_fingerprint"),
            "source_unit_ids": source.get("source_unit_ids") or [],
            "annotation_count": len(annotations),
            "annotation_types": sorted(
                {
                    str(item.get("type"))
                    for item in annotations
                    if isinstance(item, dict) and item.get("type")
                }
            ),
        },
    )


def actual_outcome_from_finalize(
    finalize_output: dict[str, Any],
    *,
    prosecutor_output: dict[str, Any] | None = None,
    adjudicator_output: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Summarize review needs and substantive downstream intervention."""

    decision = finalize_output.get("decision") or {}
    final_checks = finalize_output.get("final_checks") or decision.get(
        "final_checks"
    ) or {}
    high_final_findings = [
        item
        for item in final_checks.get("findings", [])
        if isinstance(item, dict)
        and item.get("status") in {"warning", "failure"}
        and item.get("severity") == "high"
    ]
    adjudicator_scope_findings = [
        item
        for item in high_final_findings
        if item.get("check")
        in {"adjudicator_edit_scope", "adjudicator_cumulative_edit_scope"}
    ]
    candidate_high_final_findings = [
        item for item in high_final_findings if item not in adjudicator_scope_findings
    ]
    evidence_validation = decision.get("evidence_validation") or {}
    evidence_issues = evidence_validation.get("issues") or []
    final_status = finalize_output.get("final_status") or decision.get("status")
    applied_edits = (decision.get("coverage") or {}).get("applied_edits") or []
    adjudicator = adjudicator_output or decision
    adjudicator_findings = [
        item
        for item in adjudicator.get("findings", [])
        if isinstance(item, dict) and item.get("severity") in {"medium", "high"}
    ]
    prosecutor_challenges = [
        item
        for item in (prosecutor_output or {}).get("challenges", [])
        if isinstance(item, dict) and item.get("severity") in {"medium", "high"}
    ]
    coverage = decision.get("coverage") or {}
    witness_gate = finalize_output.get("witness_validation_gate") or {}
    unsupported_evidence_references = [
        receipt
        for issue in evidence_issues
        if isinstance(issue, dict)
        for receipt in issue.get("invalid_receipts", [])
        if isinstance(receipt, dict)
        and receipt.get("status") == "unknown_evidence_id"
    ]
    supported_findings = [
        supported
        for supported in (evidence_validation.get("finding_support") or {}).values()
        if supported is True
    ]
    review_cause_codes: list[str] = []

    def add_cause(code: str, condition: Any) -> None:
        if condition and code not in review_cause_codes:
            review_cause_codes.append(code)

    add_cause(
        CAUSE_INVALID_EXACT_EDIT,
        coverage.get("edit_application_mode")
        == "invalid_exact_edit_human_review_fallback"
        or bool(coverage.get("invalid_edit_error")),
    )
    add_cause(
        CAUSE_UNSUPPORTED_EVIDENCE_REFERENCE,
        unsupported_evidence_references,
    )
    add_cause(
        CAUSE_UNRESOLVED_SEMANTIC_ISSUE,
        finalize_output.get("unresolved_issues"),
    )
    add_cause(CAUSE_HIGH_SEVERITY_FINAL_CHECK, candidate_high_final_findings)
    add_cause(
        CAUSE_ADJUDICATOR_EDIT_SCOPE_FAILURE,
        adjudicator_scope_findings,
    )
    add_cause(
        CAUSE_WITNESS_VALIDATION_FAILURE,
        witness_gate
        and (
            witness_gate.get("quorum") != "both_valid"
            or witness_gate.get("automatic_acceptance_allowed") is not True
        ),
    )
    add_cause(CAUSE_PROSECUTOR_CHALLENGE, prosecutor_challenges)
    add_cause(CAUSE_ADJUDICATOR_CORRECTION, applied_edits)
    meaningful_correction = bool(
        final_status == "corrected"
        or applied_edits
        or adjudicator.get("status") == "corrected"
        or adjudicator_findings
        or prosecutor_challenges
    )
    required_review = bool(
        final_status in {"human_review", "unresolved"}
        or finalize_output.get("human_review_requests")
        or finalize_output.get("unresolved_issues")
        or high_final_findings
        or evidence_issues
    )
    return {
        "final_status": final_status,
        "required_review": required_review,
        "meaningful_correction": meaningful_correction,
        "human_review_request_count": len(
            finalize_output.get("human_review_requests") or []
        ),
        "unresolved_issue_count": len(finalize_output.get("unresolved_issues") or []),
        "high_final_check_count": len(high_final_findings),
        "candidate_high_final_check_count": len(candidate_high_final_findings),
        "adjudicator_edit_scope_failure_count": len(adjudicator_scope_findings),
        "evidence_issue_count": len(evidence_issues),
        "applied_edit_count": len(applied_edits),
        "adjudicator_finding_count": len(adjudicator_findings),
        "prosecutor_challenge_count": len(prosecutor_challenges),
        "supported_adjudicator_finding_count": len(supported_findings),
        "unsupported_evidence_reference_count": len(
            unsupported_evidence_references
        ),
        "review_cause_codes": review_cause_codes,
        "publication_eligible": bool(finalize_output.get("publication_eligible")),
    }


def classify_shadow_evaluation(
    *,
    decision: RoutingDecision,
    outcome: dict[str, Any],
) -> str:
    """Classify router quality only where structured evidence is sufficient."""

    would_skip_review = bool(
        decision.risk == "low"
        and not decision.prosecutor_needed
        and not decision.human_review_recommended
    )
    adverse_outcome = bool(
        outcome.get("required_review") or outcome.get("meaningful_correction")
    )
    causes = set(outcome.get("review_cause_codes") or [])
    candidate_final_issue = bool(
        CAUSE_HIGH_SEVERITY_FINAL_CHECK in causes
        and not outcome.get("applied_edit_count", 0)
    )
    structured_substantive_issue = bool(
        candidate_final_issue
        or causes
        & {
            CAUSE_WITNESS_VALIDATION_FAILURE,
            CAUSE_UNRESOLVED_SEMANTIC_ISSUE,
        }
        or outcome.get("supported_adjudicator_finding_count", 0)
    )
    downstream_failure = bool(
        causes
        & {
            CAUSE_INVALID_EXACT_EDIT,
            CAUSE_UNSUPPORTED_EVIDENCE_REFERENCE,
            CAUSE_ADJUDICATOR_EDIT_SCOPE_FAILURE,
        }
    )

    if would_skip_review:
        if not adverse_outcome:
            return EVALUATION_MATCHED_SAFE
        if structured_substantive_issue:
            return EVALUATION_GENUINE_ROUTER_MISS
        if (
            downstream_failure
            and not outcome.get("applied_edit_count", 0)
            and not outcome.get("unresolved_issue_count", 0)
        ):
            return EVALUATION_DOWNSTREAM_MODEL_FAILURE
        return EVALUATION_UNCLEAR

    if not adverse_outcome:
        return EVALUATION_DETERMINISTIC_FALSE_POSITIVE
    if structured_substantive_issue or (
        outcome.get("applied_edit_count", 0) and not downstream_failure
    ):
        return EVALUATION_GENUINE_ESCALATION
    return EVALUATION_UNCLEAR


def build_routing_decision_event(
    *,
    run_id: str,
    unit_id: str,
    context: RoutingContext,
    decision: RoutingDecision,
) -> dict[str, Any]:
    return {
        "schema_version": ROUTING_SHADOW_LOG_SCHEMA_VERSION,
        "event": "routing_decision",
        "created_at": utc_now(),
        "run_id": run_id,
        "unit_id": unit_id,
        "router_schema_version": ROUTER_SCHEMA_VERSION,
        "router": decision.router,
        "context_digest": context.digest(),
        "context": context.telemetry_summary(),
        "decision": decision.to_record(),
    }


def build_final_outcome_event(
    *,
    run_id: str,
    unit_id: str,
    decision: RoutingDecision,
    outcome: dict[str, Any],
) -> dict[str, Any]:
    would_skip_review = bool(
        decision.risk == "low"
        and not decision.prosecutor_needed
        and not decision.human_review_recommended
    )
    evaluation_classification = classify_shadow_evaluation(
        decision=decision,
        outcome=outcome,
    )
    return {
        "schema_version": ROUTING_SHADOW_LOG_SCHEMA_VERSION,
        "event": "final_outcome",
        "created_at": utc_now(),
        "run_id": run_id,
        "unit_id": unit_id,
        "router_schema_version": ROUTER_SCHEMA_VERSION,
        "router": decision.router,
        "outcome": deepcopy(outcome),
        "comparison": {
            "would_skip_expensive_review": would_skip_review,
            "false_safe": bool(
                would_skip_review
                and (
                    outcome.get("required_review")
                    or outcome.get("meaningful_correction")
                )
            ),
            "evaluation_policy_version": EVALUATION_POLICY_VERSION,
            "evaluation_classification": evaluation_classification,
        },
    }


def build_routing_error_event(
    *,
    run_id: str,
    unit_id: str,
    router: str,
    error: Exception,
) -> dict[str, Any]:
    return {
        "schema_version": ROUTING_SHADOW_LOG_SCHEMA_VERSION,
        "event": "routing_error",
        "created_at": utc_now(),
        "run_id": run_id,
        "unit_id": unit_id,
        "router_schema_version": ROUTER_SCHEMA_VERSION,
        "router": router,
        "error": {
            "type": type(error).__name__,
            "message": str(error)[:500],
        },
    }


def append_shadow_log(path: Path, record: dict[str, Any]) -> None:
    """Append one immutable router shadow event as JSONL."""

    if record.get("schema_version") != ROUTING_SHADOW_LOG_SCHEMA_VERSION:
        raise ValueError("Unsupported routing shadow log record")
    if record.get("event") not in {
        "routing_decision",
        "final_outcome",
        "routing_error",
    }:
        raise ValueError("Unsupported routing shadow event")
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a", encoding="utf-8", newline="\n") as handle:
        handle.write(json.dumps(record, ensure_ascii=False, sort_keys=True))
        handle.write("\n")
