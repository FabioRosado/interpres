from __future__ import annotations

import json
import re
import time
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Any, Callable
from uuid import uuid4

from glossary import (
    WhitakersWordsBackend,
    analyze_chunk,
    analyze_morphology,
    flags_to_json,
)

from .adjudication import assess_adjudication_evidence
from .cache import StageCache, canonical_digest, stage_record, utc_now
from .checks import (
    CHECKS_VERSION,
    FINAL_CHECKS_VERSION,
    run_deterministic_checks,
    run_final_draft_checks,
)
from .config import ModelSpec, PipelineConfig
from .decision_router import (
    DecisionRouter,
    DeterministicDecisionRouter,
    LayaDecisionRouter,
    RoutingDecision,
    actual_outcome_from_finalize,
    append_shadow_log,
    build_final_outcome_event,
    build_routing_decision_event,
    build_routing_error_event,
    routing_context_from_records,
)
from .editorial import EditorialMemoryIndex
from .evidence import EvidenceService, canonical_source_manifest
from .prompts import (
    ADJUDICATOR_INPUT_BUDGET_POLICY_VERSION,
    GROUNDED_PROSECUTOR_INPUT_BUDGET_POLICY_VERSION,
    PROSECUTOR_INPUT_BUDGET_POLICY_VERSION,
    budgeted_adjudicator_prompt,
    budgeted_grounded_prosecutor_prompt,
    budgeted_prosecutor_prompt,
    structural_prompt,
    witness_prompt,
)
from .providers import (
    OPENROUTER_CONTRACT_VERSION,
    ModelProvider,
    ProviderCallError,
    ProviderResponse,
)
from .schemas import (
    SchemaValidationError,
    adjudication_schema,
    enrich_adjudication_offsets,
    expand_adjudication_wire,
    expand_structural_wire,
    normalize_adjudication_status,
    parse_json_response,
    prosecutor_schema,
    structural_wire_schema,
    validate_adjudication,
    validate_prosecutor,
)
from .source import split_sentences
from .semantic_review import (
    CORRECTION_SCHEMA,
    REVIEW_POLICY_VERSION,
    VERIFICATION_SCHEMA,
    correction_prompt,
    run_semantic_review,
    validate_verification,
    verification_prompt,
)
from .tasks import TaskProfile, task_profile_from_chunk
from .witnesses import (
    WITNESS_QUORUM_POLICY_VERSION,
    WITNESS_VALIDATION_POLICY_VERSION,
    estimate_witness_output_budget,
    parse_plain_witness_proposal,
    validate_witness_record,
    witness_gate_receipt,
)

STAGE_ORDER = [
    "morphology",
    "structural_parse",
    "witness_a",
    "witness_b",
    "witness_a_validation",
    "witness_b_validation",
    "witness_gate",
    "deterministic_checks",
    "prosecutor_initial",
    "research_prosecutor",
    "prosecutor_grounded",
    "adjudicator_initial",
    "research_adjudicator",
    "adjudicator",
    "finalize",
    "semantic_review",
]
FINALIZATION_POLICY_VERSION = 8


def active_dependency_lineage(
    records: list[dict[str, Any]],
) -> tuple[dict[str, dict[str, Any]], list[dict[str, Any]], dict[str, Any]]:
    """Select the furthest descendant of the newest modern witness gate.

    A new witness/quorum branch is authoritative even when it has not reached
    finalization. Older completed decisions remain history rather than being
    spliced onto that newer branch.
    """

    latest_by_stage: dict[str, dict[str, Any]] = {}
    for record in records:
        stage = str(record.get("stage") or "")
        if stage not in latest_by_stage or str(record.get("finished_at", "")) > str(
            latest_by_stage[stage].get("finished_at", "")
        ):
            latest_by_stage[stage] = record
    gates = [record for record in records if record.get("stage") == "witness_gate"]
    if not gates:
        return latest_by_stage, [], {
            "mode": "latest_legacy_diagnostic",
            "root_stage": None,
            "root_cache_key": None,
        }
    gate = max(gates, key=lambda item: str(item.get("finished_at", "")))
    if not (gate.get("cache_material") or {}).get("dependencies"):
        return latest_by_stage, [], {
            "mode": "latest_legacy_diagnostic",
            "root_stage": None,
            "root_cache_key": None,
        }

    gate_lineage, gate_missing = EvidenceFirstPipeline._dependency_chain(records, gate)

    # Translation-blind source stages are shared prerequisites for the current
    # source even before a downstream stage explicitly links them.
    for stage in ("morphology", "structural_parse"):
        if stage in latest_by_stage and stage not in gate_lineage:
            gate_lineage[stage] = latest_by_stage[stage]

    def identity(record: dict[str, Any]) -> tuple[str, str, str]:
        return (
            str(record.get("stage") or ""),
            str(record.get("cache_key") or ""),
            canonical_digest(record.get("output")),
        )

    active_identities = {identity(record) for record in gate_lineage.values()}
    active_by_stage = {
        str(record.get("stage") or ""): identity(record)
        for record in gate_lineage.values()
    }
    descendants = [gate]
    changed = True
    while changed:
        changed = False
        for record in records:
            record_identity = identity(record)
            if record_identity in active_identities:
                continue
            dependencies = {
                (
                    str(item.get("stage") or ""),
                    str(item.get("cache_key") or ""),
                    str(item.get("output_digest") or ""),
                )
                for item in (record.get("cache_material") or {}).get(
                    "dependencies", []
                )
            }
            conflicts = any(
                dependency[0] in active_by_stage
                and dependency != active_by_stage[dependency[0]]
                for dependency in dependencies
            )
            if dependencies & active_identities and not conflicts:
                active_identities.add(record_identity)
                descendants.append(record)
                changed = True

    root = max(
        descendants,
        key=lambda item: (
            STAGE_ORDER.index(str(item.get("stage")))
            if str(item.get("stage")) in STAGE_ORDER
            else -1,
            str(item.get("finished_at", "")),
        ),
    )
    lineage, missing = EvidenceFirstPipeline._dependency_chain(records, root)
    missing = gate_missing + missing
    for stage in ("morphology", "structural_parse"):
        if stage in latest_by_stage and stage not in lineage:
            lineage[stage] = latest_by_stage[stage]
    return lineage, missing, {
        "mode": "dependency_coherent",
        "selection": "active_witness_dependency_branch",
        "root_stage": root.get("stage"),
        "root_cache_key": root.get("cache_key"),
        "witness_gate_key": gate.get("cache_key"),
    }


class ModelOutputError(ValueError):
    def __init__(
        self,
        message: str,
        *,
        raw_response: str,
        response: ProviderResponse,
        category: str = "invalid_model_output",
    ):
        super().__init__(message)
        self.raw_response = raw_response
        self.response = response
        self.category = category


class StageIncomplete(RuntimeError):
    def __init__(self, record: dict[str, Any]):
        super().__init__(
            f"{record.get('stage')} is {record.get('status')}: "
            f"{(record.get('error') or {}).get('message', 'no completed evidence')}"
        )
        self.record = record


class EvidenceRoundError(RuntimeError):
    def __init__(self, output: dict[str, Any]):
        failures = [
            item
            for item in output.get("evidence", [])
            if item.get("status") == "error"
        ]
        super().__init__(
            f"{len(failures)} evidence request(s) failed during execution"
        )
        self.output = output
        self.failures = failures


class AdjudicatorInputBudgetError(RuntimeError):
    def __init__(self, receipt: dict[str, Any]):
        super().__init__(
            receipt.get("failure_reason")
            or "Adjudicator input exceeded its configured safe budget"
        )
        self.receipt = receipt


class ProsecutorInputBudgetError(RuntimeError):
    def __init__(self, receipt: dict[str, Any]):
        super().__init__(
            receipt.get("failure_reason")
            or "Prosecutor input exceeded its configured safe budget"
        )
        self.receipt = receipt


class GroundedProsecutorInputBudgetError(RuntimeError):
    def __init__(self, receipt: dict[str, Any]):
        super().__init__(
            receipt.get("failure_reason")
            or "Grounded prosecutor input exceeded its configured safe budget"
        )
        self.receipt = receipt


class WitnessGateError(RuntimeError):
    def __init__(self, receipt: dict[str, Any]):
        super().__init__(
            "Witness validation failed closed before prosecution: "
            + ", ".join(receipt.get("invalid_witnesses", []))
        )
        self.receipt = receipt


class WitnessOutputBudgetError(RuntimeError):
    def __init__(self, receipt: dict[str, Any]):
        super().__init__(
            receipt.get("failure_reason")
            or "Witness response cannot fit the configured completion budget"
        )
        self.receipt = receipt


@dataclass
class StageResult:
    record: dict[str, Any]
    cached: bool

    @property
    def output(self) -> Any:
        return self.record.get("output")


class EvidenceFirstPipeline:
    def __init__(
        self,
        config: PipelineConfig,
        *,
        lexicon: WhitakersWordsBackend | None = None,
        provider: ModelProvider | None = None,
        model_profile: str = "production",
        progress_callback: Callable[[dict[str, Any]], None] | None = None,
        decision_router: DecisionRouter | None = None,
        decision_routers: list[DecisionRouter] | None = None,
    ):
        self.config = config
        self.cache = StageCache(config.path_value("cache"))
        self.lexicon = lexicon or WhitakersWordsBackend()
        self.provider = provider or ModelProvider(config)
        self.task = TaskProfile.from_config(config)
        self.model_profile = model_profile
        self.progress_callback = progress_callback
        router_config = config.section("decision_router")
        self.shadow_routing_enabled = bool(
            router_config.get("shadow_enabled", False)
            and config.project_id == "chrysostom-homilies"
            and self.task.is_modernization
        )
        if self.shadow_routing_enabled:
            if decision_routers is not None:
                self.decision_routers = list(decision_routers)
            elif decision_router is not None:
                self.decision_routers = [decision_router]
            else:
                self.decision_routers = [DeterministicDecisionRouter()]
                laya_config = router_config.get("laya")
                if isinstance(laya_config, dict) and laya_config.get(
                    "enabled", False
                ):
                    self.decision_routers.append(
                        LayaDecisionRouter.from_config(laya_config)
                    )
            self.shadow_routing_log = config.path_value("routing_shadow_log")
            self.shadow_run_id = f"routing-{uuid4().hex}"
        else:
            self.decision_routers = []
            self.shadow_routing_log = None
            self.shadow_run_id = None
        self.decision_router = (
            self.decision_routers[0] if self.decision_routers else None
        )
        self.adjudicator_input_budget = config.section(
            "adjudicator_input_budget"
        )
        self.prosecutor_input_budget = config.section("prosecutor_input_budget")
        self.adjudicator_edit_budget = config.section("adjudicator_edit_budget")
        evidence_config = config.section("evidence")
        self.research_round_limits: dict[str, int] = {}
        for role in ("prosecutor", "adjudicator"):
            key = f"{role}_research_rounds"
            rounds = int(evidence_config.get(key, 1))
            if rounds not in {0, 1}:
                raise ValueError(
                    f"evidence.{key} supports only 0 or 1 explicit, "
                    "independently cached round"
                )
            self.research_round_limits[role] = rounds
        self._evidence: EvidenceService | None = None
        self.editorial_memory = EditorialMemoryIndex(
            config.path_value("editorial_reviews")
        )

    def _progress(self, event: dict[str, Any]) -> None:
        if self.progress_callback is not None:
            self.progress_callback(event)

    def _record_shadow_routing_decisions(
        self,
        *,
        run_id: str | None,
        chunk: dict[str, Any],
        records: dict[str, dict[str, Any]],
    ) -> list[RoutingDecision]:
        if (
            run_id is None
            or not self.decision_routers
            or self.shadow_routing_log is None
        ):
            return []
        try:
            context = routing_context_from_records(
                chunk=chunk,
                records=records,
                project=self.config.project,
            )
        except Exception as exc:
            self._progress(
                {
                    "event": "routing_shadow_error",
                    "phase": "routing_decision",
                    "chunk_id": chunk["chunk_id"],
                    "error_type": type(exc).__name__,
                }
            )
            return []

        decisions: list[RoutingDecision] = []
        for router in self.decision_routers:
            try:
                decision = router.decide(context)
                append_shadow_log(
                    self.shadow_routing_log,
                    build_routing_decision_event(
                        run_id=run_id,
                        unit_id=chunk["chunk_id"],
                        context=context,
                        decision=decision,
                    ),
                )
                decisions.append(decision)
            except Exception as exc:
                router_name = getattr(router, "name", type(router).__name__)
                try:
                    append_shadow_log(
                        self.shadow_routing_log,
                        build_routing_error_event(
                            run_id=run_id,
                            unit_id=chunk["chunk_id"],
                            router=router_name,
                            error=exc,
                        ),
                    )
                except Exception:
                    pass
                self._progress(
                    {
                        "event": "routing_shadow_error",
                        "phase": "routing_decision",
                        "router": router_name,
                        "chunk_id": chunk["chunk_id"],
                        "error_type": type(exc).__name__,
                    }
                )
        return decisions

    def _record_shadow_final_outcome(
        self,
        *,
        run_id: str | None,
        chunk: dict[str, Any],
        records: dict[str, dict[str, Any]],
        decisions: list[RoutingDecision],
    ) -> None:
        if (
            run_id is None
            or not decisions
            or self.shadow_routing_log is None
        ):
            return
        try:
            outcome = actual_outcome_from_finalize(
                records["finalize"]["output"],
                prosecutor_output=records["prosecutor_grounded"]["output"],
                adjudicator_output=records["adjudicator"]["output"],
            )
            for decision in decisions:
                append_shadow_log(
                    self.shadow_routing_log,
                    build_final_outcome_event(
                        run_id=run_id,
                        unit_id=chunk["chunk_id"],
                        decision=decision,
                        outcome=outcome,
                    ),
                )
        except Exception as exc:
            self._progress(
                {
                    "event": "routing_shadow_error",
                    "phase": "final_outcome",
                    "chunk_id": chunk["chunk_id"],
                    "error_type": type(exc).__name__,
                }
            )

    @property
    def evidence(self) -> EvidenceService:
        if self._evidence is None:
            # Only require fresh evidence when research rounds are enabled.
            # If all research rounds are 0, create a minimal service for cache identity.
            if any(self.research_round_limits.values()):
                self._evidence = EvidenceService.from_config(self.config, self.lexicon)
            else:
                # Research disabled: evidence service not needed for model calls.
                # Provide a minimal service with identity for cache invalidation.
                self._evidence = EvidenceService(
                    self.config,
                    lexicon=self.lexicon,
                    concordance=None,
                    scripture=None,
                    retrieval=None,
                    authorities={},
                    canonical_manifest=canonical_source_manifest(self.config),
                    retrieval_freshness={"fresh": False, "status": "unavailable", "reasons": ["research disabled"]},
                )
        return self._evidence

    def _model(self, role: str) -> ModelSpec:
        return self.config.model(role, profile=self.model_profile)

    def _structural_model(self, chunk: dict[str, Any]) -> ModelSpec:
        spec = self._model("structural_parser")
        if self.model_profile != "production":
            return spec
        policy = self.config.section("structural_output_budget")
        threshold = int(policy.get("large_sentence_threshold", 0))
        large_limit = int(policy.get("large_max_output_tokens", 0))
        sentence_count = len(split_sentences(self.task.source_text(chunk)))
        if (
            threshold > 0
            and sentence_count >= threshold
            and large_limit > spec.max_output_tokens
        ):
            return replace(spec, max_output_tokens=large_limit)
        return spec

    @staticmethod
    def _require_successful_evidence_round(
        output: dict[str, Any],
    ) -> dict[str, Any]:
        if any(
            item.get("status") == "error"
            for item in output.get("evidence", [])
        ):
            raise EvidenceRoundError(output)
        return output

    def _stage(
        self,
        *,
        stage: str,
        chunk: dict[str, Any],
        inputs: Any,
        dependencies: list[dict[str, Any]],
        operation: Callable[[], tuple[Any, str | None, dict[str, Any] | None, list[dict[str, Any]], list[dict[str, Any]]]],
        model: ModelSpec | None = None,
        force: bool = False,
        retry_failed: bool = False,
        recover_failed: Callable[
            [dict[str, Any]],
            tuple[
                Any,
                str | None,
                dict[str, Any] | None,
                list[dict[str, Any]],
                list[dict[str, Any]],
            ]
            | None,
        ]
        | None = None,
    ) -> StageResult:
        model_identity = model.cache_identity() if model else None
        if model_identity is not None and model.provider == "openrouter":
            model_identity["provider_contract_version"] = (
                OPENROUTER_CONTRACT_VERSION
            )
        cache_key, material = self.cache.key(
            stage=stage,
            chunk=chunk,
            pipeline_version=self.config.pipeline_version,
            schema_version=self.config.schema_version,
            prompt_version=self.config.prompt_version,
            inputs=inputs,
            dependencies=dependencies,
            model=model_identity,
            # Witness cache identity is already fully represented by its exact
            # prompt and stage inputs. The work-level fingerprint also covers
            # TEI annotations, which these blind prompts intentionally omit.
            source_identity_fingerprint=(
                "witness-prompt-inputs-v1"
                if stage in {"witness_a", "witness_b"}
                else None
            ),
        )
        existing = self.cache.load(stage, chunk["chunk_id"], cache_key)
        if existing and not force:
            if existing.get("status") == "complete":
                self._progress({
                    "event": "stage_complete",
                    "stage": stage,
                    "chunk_id": chunk["chunk_id"],
                    "cached": True,
                })
                return StageResult(existing, cached=True)
            if not retry_failed:
                raise StageIncomplete(existing)
            if recover_failed is not None:
                recovered = recover_failed(existing)
                if recovered is not None:
                    output, raw, actual_model, attempts, provenance = recovered
                    recovered_record = stage_record(
                        stage=stage,
                        chunk_id=chunk["chunk_id"],
                        cache_key=cache_key,
                        cache_material=material,
                        pipeline_version=self.config.pipeline_version,
                        schema_version=self.config.schema_version,
                        prompt_version=self.config.prompt_version,
                        status="complete",
                        started_at=utc_now(),
                        output=output,
                        raw_response=(
                            raw
                            if self.config.section("execution").get(
                                "save_raw_responses", True
                            )
                            else None
                        ),
                        model=actual_model or existing.get("model") or model_identity,
                        provider_attempts=attempts,
                        provenance=list(existing.get("provenance") or [])
                        + provenance,
                    )
                    recovered_record["execution_profile"] = self.model_profile
                    self.cache.save(recovered_record, preserve_existing=True)
                    return StageResult(recovered_record, cached=False)

        started = time.time()
        self._progress({
            "event": "stage_start",
            "stage": stage,
            "chunk_id": chunk["chunk_id"],
            "model": model_identity,
        })
        try:
            output, raw, actual_model, attempts, provenance = operation()
            record = stage_record(
                stage=stage,
                chunk_id=chunk["chunk_id"],
                cache_key=cache_key,
                cache_material=material,
                pipeline_version=self.config.pipeline_version,
                schema_version=self.config.schema_version,
                prompt_version=self.config.prompt_version,
                status="complete",
                started_at=started,
                output=output,
                raw_response=raw if self.config.section("execution").get("save_raw_responses", True) else None,
                model=actual_model or model_identity,
                provider_attempts=attempts,
                provenance=provenance,
            )
        except ModelOutputError as exc:
            record = stage_record(
                stage=stage,
                chunk_id=chunk["chunk_id"],
                cache_key=cache_key,
                cache_material=material,
                pipeline_version=self.config.pipeline_version,
                schema_version=self.config.schema_version,
                prompt_version=self.config.prompt_version,
                status="failed",
                started_at=started,
                raw_response=exc.raw_response,
                error={"category": exc.category, "type": type(exc).__name__, "message": str(exc)},
                model=exc.response.used_model,
                provider_attempts=exc.response.attempts,
            )
        except ProviderCallError as exc:
            status = "unavailable" if exc.category == "provider_unavailable" else "failed"
            record = stage_record(
                stage=stage,
                chunk_id=chunk["chunk_id"],
                cache_key=cache_key,
                cache_material=material,
                pipeline_version=self.config.pipeline_version,
                schema_version=self.config.schema_version,
                prompt_version=self.config.prompt_version,
                status=status,
                started_at=started,
                error={"category": exc.category, "type": type(exc).__name__, "message": str(exc)},
                model=model_identity,
                provider_attempts=exc.attempts,
            )
        except EvidenceRoundError as exc:
            record = stage_record(
                stage=stage,
                chunk_id=chunk["chunk_id"],
                cache_key=cache_key,
                cache_material=material,
                pipeline_version=self.config.pipeline_version,
                schema_version=self.config.schema_version,
                prompt_version=self.config.prompt_version,
                status="failed",
                started_at=started,
                output=exc.output,
                error={
                    "category": "evidence_retrieval_failed",
                    "type": type(exc).__name__,
                    "message": str(exc),
                    "failed_evidence_ids": [
                        item.get("evidence_id") for item in exc.failures
                    ],
                },
                model=model_identity,
                provenance=[
                    {
                        "kind": "evidence_service",
                        "receipts_preserved": True,
                    }
                ],
            )
        except AdjudicatorInputBudgetError as exc:
            record = stage_record(
                stage=stage,
                chunk_id=chunk["chunk_id"],
                cache_key=cache_key,
                cache_material=material,
                pipeline_version=self.config.pipeline_version,
                schema_version=self.config.schema_version,
                prompt_version=self.config.prompt_version,
                status="failed",
                started_at=started,
                output={"input_budget": exc.receipt},
                error={
                    "category": "adjudicator_input_budget_exceeded",
                    "type": type(exc).__name__,
                    "message": str(exc),
                },
                model=model_identity,
                provider_attempts=[],
                provenance=[
                    {
                        "kind": "adjudicator_input_budget",
                        "policy_version": ADJUDICATOR_INPUT_BUDGET_POLICY_VERSION,
                        "provider_called": False,
                    }
                ],
            )
        except ProsecutorInputBudgetError as exc:
            record = stage_record(
                stage=stage,
                chunk_id=chunk["chunk_id"],
                cache_key=cache_key,
                cache_material=material,
                pipeline_version=self.config.pipeline_version,
                schema_version=self.config.schema_version,
                prompt_version=self.config.prompt_version,
                status="failed",
                started_at=started,
                output={"input_budget": exc.receipt},
                error={
                    "category": "prosecutor_input_budget_exceeded",
                    "type": type(exc).__name__,
                    "message": str(exc),
                },
                model=model_identity,
                provider_attempts=[],
                provenance=[
                    {
                        "kind": "prosecutor_input_budget",
                        "policy_version": PROSECUTOR_INPUT_BUDGET_POLICY_VERSION,
                        "provider_called": False,
                    }
                ],
            )
        except GroundedProsecutorInputBudgetError as exc:
            record = stage_record(
                stage=stage,
                chunk_id=chunk["chunk_id"],
                cache_key=cache_key,
                cache_material=material,
                pipeline_version=self.config.pipeline_version,
                schema_version=self.config.schema_version,
                prompt_version=self.config.prompt_version,
                status="failed",
                started_at=started,
                output={"input_budget": exc.receipt},
                error={
                    "category": "grounded_prosecutor_input_budget_exceeded",
                    "type": type(exc).__name__,
                    "message": str(exc),
                },
                model=model_identity,
                provider_attempts=[],
                provenance=[
                    {
                        "kind": "grounded_prosecutor_input_budget",
                        "policy_version": GROUNDED_PROSECUTOR_INPUT_BUDGET_POLICY_VERSION,
                        "provider_called": False,
                    }
                ],
            )
        except WitnessGateError as exc:
            record = stage_record(
                stage=stage,
                chunk_id=chunk["chunk_id"],
                cache_key=cache_key,
                cache_material=material,
                pipeline_version=self.config.pipeline_version,
                schema_version=self.config.schema_version,
                prompt_version=self.config.prompt_version,
                status="incomplete",
                started_at=started,
                output=exc.receipt,
                error={
                    "category": "witness_validation_failed",
                    "type": type(exc).__name__,
                    "message": str(exc),
                },
                model=model_identity,
                provider_attempts=[],
                provenance=[
                    {
                        "kind": "witness_validation_gate",
                        "policy_version": WITNESS_VALIDATION_POLICY_VERSION,
                        "quorum_policy_version": WITNESS_QUORUM_POLICY_VERSION,
                        "provider_called": False,
                    }
                ],
            )
        except WitnessOutputBudgetError as exc:
            record = stage_record(
                stage=stage,
                chunk_id=chunk["chunk_id"],
                cache_key=cache_key,
                cache_material=material,
                pipeline_version=self.config.pipeline_version,
                schema_version=self.config.schema_version,
                prompt_version=self.config.prompt_version,
                status="incomplete",
                started_at=started,
                output={"output_budget": exc.receipt},
                error={
                    "category": "witness_output_budget_exceeded",
                    "type": type(exc).__name__,
                    "message": str(exc),
                },
                model=model_identity,
                provider_attempts=[],
                provenance=[
                    {
                        "kind": "witness_output_budget",
                        "provider_called": False,
                    }
                ],
            )
        except Exception as exc:
            record = stage_record(
                stage=stage,
                chunk_id=chunk["chunk_id"],
                cache_key=cache_key,
                cache_material=material,
                pipeline_version=self.config.pipeline_version,
                schema_version=self.config.schema_version,
                prompt_version=self.config.prompt_version,
                status="failed",
                started_at=started,
                error={"category": "stage_failure", "type": type(exc).__name__, "message": str(exc)},
                model=model_identity,
            )
        record["execution_profile"] = self.model_profile
        self.cache.save(record, preserve_existing=True)
        self._progress({
            "event": "stage_complete",
            "stage": stage,
            "chunk_id": chunk["chunk_id"],
            "status": record["status"],
            "cached": False,
            "duration_ms": int((time.time() - started) * 1000),
        })
        if record["status"] != "complete":
            raise StageIncomplete(record)
        return StageResult(record, cached=False)

    def _structured_call(
        self,
        spec: ModelSpec,
        prompt: str,
        validator: Callable[[dict[str, Any]], dict[str, Any]],
        *,
        response_schema: dict[str, Any] | None = None,
    ) -> tuple[dict[str, Any], str, dict[str, Any], list[dict[str, Any]], list[dict[str, Any]]]:
        response = self.provider.chat(
            spec,
            prompt,
            json_mode=True,
            response_schema=response_schema,
        )
        try:
            value = validator(parse_json_response(response.content))
        except (json.JSONDecodeError, SchemaValidationError, ValueError, TypeError) as exc:
            stopped_at_limit = (
                response.metadata.get("done_reason") == "length"
                or response.metadata.get("finish_reason") == "length"
            )
            diagnostic = ""
            category = "invalid_model_output"
            if stopped_at_limit:
                category = "output_truncated"
                count = response.metadata.get("eval_count")
                diagnostic = (
                    " Provider stopped at the configured output-token limit"
                    + (f" ({count} generated tokens)." if count is not None else ".")
                )
            raise ModelOutputError(
                f"Structured response failed validation: {exc}.{diagnostic}".rstrip(),
                raw_response=response.content,
                response=response,
                category=category,
            ) from exc
        return value, response.content, response.used_model, response.attempts, []

    @staticmethod
    def _recover_adjudication_output(
        record: dict[str, Any],
        witness_a: str,
        witness_b: str,
        allowed_base_witnesses: list[str] | None = None,
        task: TaskProfile | None = None,
    ) -> tuple[
        Any,
        str | None,
        dict[str, Any] | None,
        list[dict[str, Any]],
        list[dict[str, Any]],
    ] | None:
        """Revalidate persisted JSON after deterministic contract improvements.

        For modernization only, otherwise structured decisions with invalid
        exact edits degrade to human review while preserving the selected base
        witness unchanged. The invalid edits are never applied.
        """

        raw = record.get("raw_response")
        if not isinstance(raw, str) or not raw.strip():
            return None
        try:
            output = EvidenceFirstPipeline._expand_adjudication_for_task(
                parse_json_response(raw),
                witness_a,
                witness_b,
                allowed_base_witnesses=allowed_base_witnesses,
                task=task,
            )
        except (json.JSONDecodeError, SchemaValidationError, ValueError, TypeError, KeyError):
            return None
        return (
            output,
            raw,
            record.get("model"),
            list(record.get("provider_attempts") or []),
            [
                {
                    "kind": "deterministic_failed_output_revalidation",
                    "provider_called": False,
                    "original_status": record.get("status"),
                    "original_error": record.get("error"),
                }
            ],
        )

    @staticmethod
    def _is_adjudication_exact_edit_error(exc: SchemaValidationError) -> bool:
        message = str(exc)
        return (
            "adjudication edit" in message
            and (
                ".old must match the evolving base exactly once" in message
                or "edits have no unambiguous application order" in message
            )
        )

    @staticmethod
    def _modernization_exact_edit_human_review(
        value: dict[str, Any],
        witness_a: str,
        witness_b: str,
        *,
        allowed_base_witnesses: list[str] | tuple[str, ...] | None,
        error: str,
    ) -> dict[str, Any]:
        fallback = json.loads(json.dumps(value, ensure_ascii=False))
        fallback["status"] = "human_review"
        fallback["edits"] = []
        fallback["summary"] = (
            str(
                fallback.get("summary")
                or "Adjudicator exact edits require human review."
            ).strip()
            or "Adjudicator exact edits require human review."
        )
        coverage = fallback.get("coverage")
        if not isinstance(coverage, dict):
            coverage = {}
        coverage["all_clauses_accounted_for"] = bool(
            coverage.get("all_clauses_accounted_for")
        )
        fallback["coverage"] = coverage
        for field in (
            "findings",
            "unresolved_issues",
            "human_review_requests",
            "evidence_requests",
            "decision_basis",
        ):
            if not isinstance(fallback.get(field), list):
                fallback[field] = []
        fallback["human_review_requests"].append(
            {
                "latin": "",
                "english": "",
                "issue": (
                    "The adjudicator proposed exact replacement edits that "
                    f"could not be applied mechanically: {error}"
                ),
                "action": (
                    "Review the selected base witness manually. The machine "
                    "final preserves that witness unchanged because the invalid "
                    "edits were not applied."
                ),
            }
        )
        output = expand_adjudication_wire(
            fallback,
            witness_a,
            witness_b,
            allowed_base_witnesses=allowed_base_witnesses,
        )
        output["coverage"]["edit_application_mode"] = (
            "invalid_exact_edit_human_review_fallback"
        )
        output["coverage"]["invalid_edit_error"] = error
        return validate_adjudication(output)

    @staticmethod
    def _expand_adjudication_for_task(
        value: dict[str, Any],
        witness_a: str,
        witness_b: str,
        *,
        allowed_base_witnesses: list[str] | tuple[str, ...] | None = None,
        task: TaskProfile | None = None,
    ) -> dict[str, Any]:
        try:
            return expand_adjudication_wire(
                value,
                witness_a,
                witness_b,
                allowed_base_witnesses=allowed_base_witnesses,
            )
        except SchemaValidationError as exc:
            if (
                task is None
                or not task.is_modernization
                or not EvidenceFirstPipeline._is_adjudication_exact_edit_error(exc)
            ):
                raise
            return EvidenceFirstPipeline._modernization_exact_edit_human_review(
                value,
                witness_a,
                witness_b,
                allowed_base_witnesses=allowed_base_witnesses,
                error=str(exc),
            )

    @staticmethod
    def _finalization_inputs(
        adjudicator_record: dict[str, Any],
        prosecutor_evidence: list[dict[str, Any]],
        adjudicator_evidence: list[dict[str, Any]],
        witness_gate_record: dict[str, Any] | None = None,
        witness_a_record: dict[str, Any] | None = None,
        witness_b_record: dict[str, Any] | None = None,
        edit_budget: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        return {
            "adjudicator_key": adjudicator_record["cache_key"],
            "evidence_receipts": prosecutor_evidence + adjudicator_evidence,
            "witness_gate_key": (witness_gate_record or {}).get("cache_key"),
            "witness_gate": (witness_gate_record or {}).get("output"),
            "witness_a_key": (witness_a_record or {}).get("cache_key"),
            "witness_b_key": (witness_b_record or {}).get("cache_key"),
            "final_checks_version": FINAL_CHECKS_VERSION,
            "finalization_policy_version": FINALIZATION_POLICY_VERSION,
            "adjudicator_edit_budget": edit_budget or {},
        }

    @staticmethod
    def _dependency_chain(
        records: list[dict[str, Any]], root: dict[str, Any]
    ) -> tuple[dict[str, dict[str, Any]], list[dict[str, Any]]]:
        """Resolve the exact cached lineage by key and dependency output hash."""

        index: dict[tuple[str, str, str], list[dict[str, Any]]] = {}
        for record in records:
            stage = str(record.get("stage") or "")
            key = str(record.get("cache_key") or "")
            if not stage or not key:
                continue
            identity = (stage, key, canonical_digest(record.get("output")))
            index.setdefault(identity, []).append(record)
        selected: dict[str, dict[str, Any]] = {}
        missing: list[dict[str, Any]] = []
        pending = [root]
        seen: set[tuple[str, str, str]] = set()
        while pending:
            record = pending.pop()
            identity = (
                str(record.get("stage") or ""),
                str(record.get("cache_key") or ""),
                canonical_digest(record.get("output")),
            )
            if identity in seen:
                continue
            seen.add(identity)
            stage = identity[0]
            existing = selected.get(stage)
            if existing is None or str(record.get("finished_at", "")) > str(
                existing.get("finished_at", "")
            ):
                selected[stage] = record
            for dependency in (record.get("cache_material") or {}).get(
                "dependencies", []
            ):
                dependency_identity = (
                    str(dependency.get("stage") or ""),
                    str(dependency.get("cache_key") or ""),
                    str(dependency.get("output_digest") or ""),
                )
                candidates = index.get(dependency_identity, [])
                if not candidates:
                    missing.append(
                        {
                            "required_by_stage": stage,
                            "stage": dependency_identity[0],
                            "cache_key": dependency_identity[1],
                            "output_digest": dependency_identity[2],
                        }
                    )
                    continue
                pending.append(
                    max(candidates, key=lambda item: str(item.get("finished_at", "")))
                )
        return selected, missing

    @staticmethod
    def _witness_gate_for_lineage(
        records: list[dict[str, Any]], lineage: dict[str, dict[str, Any]]
    ) -> dict[str, Any] | None:
        """Find a local validation gate tied to the exact selected witnesses."""

        selected_validations: list[dict[str, Any]] = []
        for witness in ("witness_a", "witness_b"):
            source = lineage.get(witness)
            if source is None:
                return None
            expected = (
                witness,
                str(source.get("cache_key") or ""),
                canonical_digest(source.get("output")),
            )
            candidates = []
            for record in records:
                if record.get("stage") != f"{witness}_validation":
                    continue
                dependencies = (record.get("cache_material") or {}).get(
                    "dependencies", []
                )
                if any(
                    (
                        str(item.get("stage") or ""),
                        str(item.get("cache_key") or ""),
                        str(item.get("output_digest") or ""),
                    )
                    == expected
                    for item in dependencies
                ):
                    candidates.append(record)
            if not candidates:
                return None
            selected_validations.append(
                max(candidates, key=lambda item: str(item.get("finished_at", "")))
            )
        expected_dependencies = {
            (
                str(item.get("stage") or ""),
                str(item.get("cache_key") or ""),
                canonical_digest(item.get("output")),
            )
            for item in selected_validations
        }
        gates = []
        for record in records:
            if record.get("stage") != "witness_gate":
                continue
            dependencies = {
                (
                    str(item.get("stage") or ""),
                    str(item.get("cache_key") or ""),
                    str(item.get("output_digest") or ""),
                )
                for item in (record.get("cache_material") or {}).get(
                    "dependencies", []
                )
            }
            if dependencies == expected_dependencies:
                gates.append(record)
        return (
            max(gates, key=lambda item: str(item.get("finished_at", "")))
            if gates
            else None
        )

    @staticmethod
    def _finalize_output(
        chunk: dict[str, Any],
        original_decision: dict[str, Any],
        prosecutor_evidence: list[dict[str, Any]],
        adjudicator_evidence: list[dict[str, Any]],
        witness_gate: dict[str, Any] | None = None,
        witness_a: str | None = None,
        witness_b: str | None = None,
        deterministic_findings: list[dict[str, Any]] | None = None,
        edit_budget: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        """Apply the deterministic acceptance policy to a model proposal."""

        task = task_profile_from_chunk(chunk)
        source_text = task.source_text(chunk)
        decision = json.loads(json.dumps(original_decision, ensure_ascii=False))
        normalize_adjudication_status(decision)
        quorum = (witness_gate or {}).get("quorum") or (witness_gate or {}).get(
            "status", "not_recorded"
        )
        mode = (witness_gate or {}).get("mode")
        allowed_bases = list(
            (witness_gate or {}).get("allowed_base_witnesses") or []
        )
        degraded = mode == "degraded" or quorum in {
            "single_valid_a",
            "single_valid_b",
            "single_valid_witness",
        }
        automatic_acceptance_allowed = bool(
            (witness_gate or {}).get(
                "automatic_acceptance_allowed", quorum == "both_valid"
            )
        )
        decision["witness_quorum"] = quorum
        decision["automatic_acceptance_allowed"] = automatic_acceptance_allowed
        quorum_enforcement: dict[str, Any] = {
            "mode": mode or ("degraded" if degraded else "normal"),
            "quorum": quorum,
            "allowed_base_witnesses": allowed_bases,
            "automatic_acceptance_allowed": automatic_acceptance_allowed,
            "invalid_witness_output_is_evidence": False,
            "rejected_base_witness": None,
            "invalid_witness_citations": [],
            "downgraded_decision_basis_indices": [],
        }

        if degraded:
            decision["status"] = "human_review"
            decision.setdefault("human_review_requests", []).append(
                {
                    "latin": "",
                    "english": "",
                    "issue": (
                        "The chunk has a degraded single-valid witness quorum "
                        f"({quorum}); automatic acceptance is disabled."
                    ),
                    "action": (
                        "Review the valid-base draft and all substantive findings "
                        "before editorial acceptance."
                    ),
                }
            )
        elif not witness_gate or quorum != "both_valid":
            decision["status"] = "human_review"
            decision.setdefault("human_review_requests", []).append(
                {
                    "latin": "",
                    "english": "",
                    "issue": (
                        "The adjudicated draft lacks a normal both-valid witness "
                        f"quorum ({quorum})."
                    ),
                    "action": "Inspect the witness validation lineage before approval.",
                }
            )

        selected_base = (decision.get("coverage") or {}).get("base_witness")
        if degraded and selected_base not in allowed_bases:
            fallback_base = allowed_bases[0] if len(allowed_bases) == 1 else None
            fallback_text = (
                witness_a
                if fallback_base == "a"
                else witness_b if fallback_base == "b" else None
            )
            quorum_enforcement["rejected_base_witness"] = selected_base
            quorum_enforcement["fallback_base_witness"] = fallback_base
            if isinstance(fallback_text, str):
                decision["final_draft"] = fallback_text
                coverage = decision.setdefault("coverage", {})
                coverage["original_rejected_base_witness"] = selected_base
                coverage["base_witness"] = fallback_base
                coverage["applied_edits"] = []
                coverage["edit_application_mode"] = "quorum_fallback_no_model_edits"
            else:
                # A malformed historical lineage must not leave an invalid
                # witness as the displayed derived final.
                decision["final_draft"] = ""
                coverage = decision.setdefault("coverage", {})
                coverage["original_rejected_base_witness"] = selected_base
                coverage["base_witness"] = None
                coverage["applied_edits"] = []
                coverage["edit_application_mode"] = "quorum_fallback_unavailable"
            decision["status"] = "human_review"
            decision.setdefault("human_review_requests", []).append(
                {
                    "latin": "",
                    "english": "",
                    "issue": (
                        f"Adjudicator selected witness {selected_base!r}, which is "
                        f"not permitted by quorum {quorum}."
                    ),
                    "action": (
                        "Discard the model edits and review the sole valid witness "
                        f"{fallback_base!r} as the provisional base."
                    ),
                }
            )

        invalid_witnesses = set((witness_gate or {}).get("invalid_witnesses") or [])
        invalid_aliases = {
            alias
            for name in invalid_witnesses
            for alias in (
                name.casefold(),
                name.replace("_", " ").casefold(),
                name.removeprefix("witness_").casefold(),
            )
        }

        def cites_invalid(value: Any) -> bool:
            if not isinstance(value, str):
                return False
            folded = value.casefold()
            return any(
                alias in folded
                if alias.startswith("witness")
                else bool(re.search(rf"\bwitness[ _-]+{re.escape(alias)}\b", folded))
                for alias in invalid_aliases
            )

        for index, basis in enumerate(decision.get("decision_basis", [])):
            if not isinstance(basis, dict) or not cites_invalid(basis.get("claim")):
                continue
            quorum_enforcement["invalid_witness_citations"].append(
                {"location": f"decision_basis[{index}]", "witnesses": sorted(invalid_witnesses)}
            )
            basis["grade"] = "D"
            basis["evidence_ids"] = []
            quorum_enforcement["downgraded_decision_basis_indices"].append(index)
        for field, text_field in (
            ("findings", "reason"),
            ("findings", "resolution"),
            ("coverage.applied_edits", "reason"),
        ):
            items = (
                (decision.get("coverage") or {}).get("applied_edits", [])
                if field == "coverage.applied_edits"
                else decision.get(field, [])
            )
            for index, item in enumerate(items):
                if isinstance(item, dict) and cites_invalid(item.get(text_field)):
                    quorum_enforcement["invalid_witness_citations"].append(
                        {"location": f"{field}[{index}].{text_field}", "witnesses": sorted(invalid_witnesses)}
                    )
        if cites_invalid(decision.get("summary")):
            quorum_enforcement["invalid_witness_citations"].append(
                {"location": "summary", "witnesses": sorted(invalid_witnesses)}
            )
        if quorum_enforcement["invalid_witness_citations"]:
            decision["status"] = "human_review"
            decision.setdefault("human_review_requests", []).append(
                {
                    "latin": "",
                    "english": "",
                    "issue": "Adjudicator attempted to use an invalid witness as support.",
                    "action": (
                        "Ignore the invalid-witness citation and verify the claim "
                        "from visible Latin, deterministic checks, or retrieved evidence."
                    ),
                }
            )
        decision["quorum_enforcement"] = quorum_enforcement
        pending = decision.get("evidence_requests", [])
        if pending:
            decision["research_limit_reached"] = True
            if decision.get("status") in {"accepted", "corrected"}:
                decision["status"] = "human_review"
                decision.setdefault("human_review_requests", []).append(
                    {
                        "latin": "",
                        "english": "",
                        "issue": "Adjudicator requested evidence after the configured research limit",
                        "action": "Resolve the listed targeted evidence requests before approval",
                        "pending_evidence_requests": pending,
                    }
                )
        decision["evidence_requests"] = []
        final_base = (decision.get("coverage") or {}).get("base_witness")
        base_witness_text = (
            witness_a if final_base == "a" else witness_b if final_base == "b" else None
        )
        final_checks = run_final_draft_checks(
            chunk,
            decision["final_draft"],
            applied_edits=decision.get("coverage", {}).get("applied_edits", []),
            base_witness_text=base_witness_text,
            edit_budget=edit_budget,
        )
        witness_uncertainties = [
            {"witness": label, "marker": marker}
            for label, text in (("a", witness_a), ("b", witness_b))
            if isinstance(text, str)
            for marker in re.findall(r"\[UNCERTAIN:[^\]]+\]", text)
        ]
        dropped_uncertainties = [
            item for item in witness_uncertainties
            if item["marker"] not in decision["final_draft"]
        ]
        decision["uncertainty_disposition"] = {
            "witness_markers": witness_uncertainties,
            "dropped_markers": dropped_uncertainties,
        }
        if dropped_uncertainties:
            decision["status"] = "human_review"
            decision.setdefault("human_review_requests", []).append({
                "latin": "",
                "english": "",
                "issue": "A witness uncertainty marker disappeared in consolidation.",
                "action": "Resolve the marked source phrase against the Latin and record the reason before approval.",
                "markers": dropped_uncertainties,
            })
        blocking = [
            finding
            for finding in final_checks["findings"]
            if finding.get("status") in {"warning", "failure"}
            and finding.get("severity") == "high"
        ]
        if blocking:
            decision["status"] = "human_review"
            for finding in blocking:
                evidence = finding.get("evidence", {})
                source_form = evidence.get("source_phrase") or (
                    (evidence.get("curated_mismatches") or [{}])[0].get(
                        "source_form", ""
                    )
                )
                decision.setdefault("human_review_requests", []).append(
                    {
                        "latin": source_form,
                        "english": evidence.get("matched_wrong_rendering")
                        or evidence.get("final_phrase", ""),
                        "issue": finding.get("message", ""),
                        "action": evidence.get("expected")
                        or "Resolve the deterministic high-severity finding before approval.",
                    }
                )
        all_evidence = prosecutor_evidence + adjudicator_evidence
        evidence_validation = assess_adjudication_evidence(
            decision,
            all_evidence,
            deterministic_findings=deterministic_findings,
        )
        decision["evidence_validation"] = evidence_validation
        if evidence_validation["issues"]:
            decision["status"] = "human_review"
            invalid = [
                receipt
                for issue in evidence_validation["issues"]
                for receipt in issue["invalid_receipts"]
            ]
            labels = list(
                dict.fromkeys(
                    f"{item.get('evidence_id') or '[missing]'} ({item.get('status')})"
                    for item in invalid
                )
            )
            decision.setdefault("human_review_requests", []).append(
                {
                    "latin": "",
                    "english": "",
                    "issue": (
                        "Adjudicator positive evidence claims cite receipts "
                        "that cannot support them: " + ", ".join(labels)
                    ),
                    "action": (
                        "Inspect the cited receipts and revise or reject the "
                        "claim; no-hit, unavailable, invalid, error, unknown, "
                        "or research-lead receipts are not positive evidence."
                    ),
                }
            )
        unsupported_high = [
            (index, finding)
            for index, finding in enumerate(decision.get("findings", []))
            if isinstance(finding, dict)
            and finding.get("severity") == "high"
            and not evidence_validation["finding_support"].get(index)
        ]
        if unsupported_high:
            decision["status"] = "human_review"
            for _, finding in unsupported_high:
                decision.setdefault("human_review_requests", []).append(
                    {
                        "latin": finding.get("latin", ""),
                        "english": finding.get("english", ""),
                        "issue": (
                            "High-severity correction lacks either a "
                            "source-verifiable Grade-A basis or a directly "
                            "cited supporting evidence receipt."
                        ),
                        "action": (
                            "Verify this correction against deterministic/source "
                            "evidence or a successful retrieved receipt before approval."
                        ),
                    }
                )
        decision["final_checks"] = final_checks
        enrich_adjudication_offsets(decision, source_text)
        validate_adjudication(decision)
        return {
            "final_status": decision["status"],
            "final_draft": decision["final_draft"],
            "decision": decision,
            "human_review_requests": decision["human_review_requests"],
            "unresolved_issues": decision["unresolved_issues"],
            "evidence_ids": [item.get("evidence_id") for item in all_evidence],
            "final_checks": final_checks,
            "witness_validation_gate": witness_gate,
            "witness_quorum": quorum,
            "witness_mode": mode,
            "permitted_base_witness_ids": allowed_bases,
            "automatic_acceptance_allowed": automatic_acceptance_allowed,
            "publication_eligible": (
                decision["status"] in {"accepted", "corrected"}
                and automatic_acceptance_allowed
            ),
            "quorum_enforcement": quorum_enforcement,
        }

    def refinalize_chunk(
        self, chunk: dict[str, Any], *, force: bool = False
    ) -> dict[str, Any]:
        """Reapply local acceptance policy to latest complete cached records.

        This path never traverses upstream stages and therefore cannot call a
        model provider. It exists specifically for policy upgrades and audits.
        """

        eligible = []
        for record in self.cache.inspect(
            chunk_id=chunk["chunk_id"], include_attempts=True
        ):
            if record.get("execution_profile", "production") != self.model_profile:
                continue
            fingerprint = (record.get("cache_material") or {}).get(
                "source_fingerprint"
            )
            if fingerprint and fingerprint != chunk.get("source_fingerprint"):
                continue
            eligible.append(record)
        adjudicator_candidates = [
            record
            for record in eligible
            if record.get("stage") == "adjudicator"
            and record.get("status") == "complete"
        ]
        if not adjudicator_candidates:
            raise ValueError("Cannot re-finalize without a complete cached adjudicator")
        adjudicator_record = max(
            adjudicator_candidates,
            key=lambda item: str(item.get("finished_at", "")),
        )
        latest, missing_dependencies = self._dependency_chain(
            eligible, adjudicator_record
        )
        required = {
            "research_prosecutor",
            "research_adjudicator",
            "adjudicator",
            "witness_a",
            "witness_b",
        }
        missing = sorted(
            stage
            for stage in required
            if latest.get(stage, {}).get("status") != "complete"
        )
        if missing or missing_dependencies:
            raise ValueError(
                "Cannot re-finalize without latest complete cached stages: "
                + ", ".join(missing)
                + ("; dependency lineage is incomplete" if missing_dependencies else "")
            )
        prosecutor_evidence = (
            latest["research_prosecutor"].get("output") or {}
        ).get("evidence", [])
        adjudicator_evidence = (
            latest["research_adjudicator"].get("output") or {}
        ).get("evidence", [])
        witness_gate_record = self._witness_gate_for_lineage(eligible, latest)
        witness_a_record = latest["witness_a"]
        witness_b_record = latest["witness_b"]
        witness_a = (witness_a_record.get("output") or {}).get("translation")
        witness_b = (witness_b_record.get("output") or {}).get("translation")
        output = lambda: (
            self._finalize_output(
                chunk,
                adjudicator_record["output"],
                prosecutor_evidence,
                adjudicator_evidence,
                (witness_gate_record or {}).get("output"),
                witness_a,
                witness_b,
                (latest.get("deterministic_checks", {}).get("output") or {}).get(
                    "findings", []
                ),
                self.adjudicator_edit_budget,
            ),
            None,
            None,
            [],
            [
                {
                    "kind": "deterministic_refinalization",
                    "provider_called": False,
                    "source_adjudicator_key": adjudicator_record["cache_key"],
                }
            ],
        )
        result = self._stage(
            stage="finalize",
            chunk=chunk,
            inputs=self._finalization_inputs(
                adjudicator_record,
                prosecutor_evidence,
                adjudicator_evidence,
                witness_gate_record,
                witness_a_record,
                witness_b_record,
                self.adjudicator_edit_budget,
            ),
            dependencies=[
                adjudicator_record,
                *([witness_gate_record] if witness_gate_record else []),
                witness_a_record,
                witness_b_record,
            ],
            operation=output,
            force=force,
            retry_failed=True,
        )
        final = result.record["output"]
        return {
            "chunk_id": chunk["chunk_id"],
            "status": final["final_status"],
            "cached": result.cached,
            "provider_called": False,
            "human_review_requests": final["human_review_requests"],
            "unresolved_issues": final["unresolved_issues"],
        }

    def _validate_witnesses(
        self,
        chunk: dict[str, Any],
        records: dict[str, dict[str, Any]],
        *,
        force_stage: str | None = None,
        retry_failed: bool = False,
    ) -> None:
        validations: dict[str, dict[str, Any]] = {}
        for witness in ("witness_a", "witness_b"):
            validation_stage = f"{witness}_validation"
            witness_record = records[witness]

            def operation(
                witness: str = witness,
                witness_record: dict[str, Any] = witness_record,
            ):
                return (
                    validate_witness_record(chunk, witness_record, witness=witness),
                    None,
                    None,
                    [],
                    [
                        {
                            "kind": "deterministic_witness_validation",
                            "policy_version": WITNESS_VALIDATION_POLICY_VERSION,
                            "provider_called": False,
                            "raw_response_preserved_in": witness,
                        }
                    ],
                )

            result = self._stage(
                stage=validation_stage,
                chunk=chunk,
                inputs={
                    "witness_key": witness_record["cache_key"],
                    "policy_version": WITNESS_VALIDATION_POLICY_VERSION,
                },
                dependencies=[witness_record],
                operation=operation,
                force=force_stage == validation_stage,
                retry_failed=retry_failed,
            )
            records[validation_stage] = result.record
            validations[witness] = result.record["output"]

        receipt = witness_gate_receipt(validations)

        def gate_operation():
            if not receipt["proceed"]:
                raise WitnessGateError(receipt)
            return (
                receipt,
                None,
                None,
                [],
                [
                    {
                        "kind": "witness_validation_gate",
                        "policy_version": WITNESS_VALIDATION_POLICY_VERSION,
                        "provider_called": False,
                    }
                ],
            )

        result = self._stage(
            stage="witness_gate",
            chunk=chunk,
            inputs={
                "validation_keys": [
                    records[name]["cache_key"]
                    for name in ("witness_a_validation", "witness_b_validation")
                ],
                "policy_version": WITNESS_VALIDATION_POLICY_VERSION,
                "quorum_policy_version": WITNESS_QUORUM_POLICY_VERSION,
            },
            dependencies=[
                records["witness_a_validation"],
                records["witness_b_validation"],
            ],
            operation=gate_operation,
            force=force_stage == "witness_gate",
            retry_failed=retry_failed,
        )
        records["witness_gate"] = result.record

    def validate_cached_witnesses(
        self, chunk: dict[str, Any], *, force: bool = False
    ) -> dict[str, Any]:
        """Validate the latest compatible cached pair without provider calls."""

        eligible = [
            record
            for record in self.cache.inspect(
                chunk_id=chunk["chunk_id"], include_attempts=True
            )
            if record.get("execution_profile", "production") == self.model_profile
            and (
                not (record.get("cache_material") or {}).get("source_fingerprint")
                or (record.get("cache_material") or {}).get("source_fingerprint")
                == chunk.get("source_fingerprint")
            )
            and record.get("status") == "complete"
        ]
        candidates = {
            witness: [item for item in eligible if item.get("stage") == witness]
            for witness in ("witness_a", "witness_b")
        }
        if any(not candidates[name] for name in candidates):
            raise ValueError(
                "Cannot validate cached witnesses without complete records: "
                + ", ".join(name for name in candidates if not candidates[name])
            )
        pairs = []
        identity_keys = [
            "source_text" if self.task.is_modernization else "target_latin",
            "context_before",
            "context_after",
            "request_context_before",
            "request_context_after",
            "prompt_digest",
            "response_schema_digest",
        ]
        if self.task.is_modernization:
            identity_keys.append("task_type")
        for witness_a in candidates["witness_a"]:
            inputs_a = (witness_a.get("cache_material") or {}).get("inputs") or {}
            for witness_b in candidates["witness_b"]:
                inputs_b = (witness_b.get("cache_material") or {}).get("inputs") or {}
                if all(inputs_a.get(key) == inputs_b.get(key) for key in identity_keys):
                    pairs.append((witness_a, witness_b))
        if not pairs:
            raise ValueError("No compatible cached Witness A/B prompt pair is available")
        witness_a, witness_b = max(
            pairs,
            key=lambda pair: max(
                str(pair[0].get("finished_at", "")),
                str(pair[1].get("finished_at", "")),
            ),
        )
        records = {"witness_a": witness_a, "witness_b": witness_b}
        try:
            self._validate_witnesses(
                chunk,
                records,
                force_stage="witness_gate" if force else None,
                retry_failed=True,
            )
        except StageIncomplete as exc:
            records[exc.record["stage"]] = exc.record
        gate = records.get("witness_gate") or {}
        return {
            "chunk_id": chunk["chunk_id"],
            "status": (gate.get("output") or {}).get("status", gate.get("status")),
            "provider_called": False,
            "witness_a": (records.get("witness_a_validation") or {}).get("output"),
            "witness_b": (records.get("witness_b_validation") or {}).get("output"),
            "gate": gate.get("output"),
        }

    def run_chunk(
        self,
        chunk: dict[str, Any],
        *,
        through: str = "finalize",
        force_stage: str | None = None,
        retry_failed: bool = False,
    ) -> dict[str, Any]:
        if through not in STAGE_ORDER:
            raise ValueError(f"Unknown stage {through!r}; choose from {STAGE_ORDER}")
        source_text = self.task.source_text(chunk)
        stop_index = STAGE_ORDER.index(through)
        records: dict[str, dict[str, Any]] = {}
        shadow_decisions: list[RoutingDecision] = []
        self._progress({
            "event": "chunk_start",
            "chunk_id": chunk["chunk_id"],
            "through": through,
            "profile": self.model_profile,
        })

        def should_run(stage: str) -> bool:
            return STAGE_ORDER.index(stage) <= stop_index

        def force(stage: str) -> bool:
            return force_stage == stage

        try:
            if should_run("morphology"):
                if self.task.morphology_enabled:
                    morphology_inputs = {
                        "target_latin": chunk["target_latin"],
                        "backend": self.lexicon.contract_version,
                    }
                    def morphology_operation():
                        return (
                            {
                                "backend": {
                                    "name": self.lexicon.backend_name,
                                    "contract": self.lexicon.contract_version,
                                },
                                "morphology": analyze_morphology(
                                    source_text, self.lexicon
                                ),
                                "flags": flags_to_json(
                                    analyze_chunk(source_text, self.lexicon)
                                ),
                            },
                            None,
                            None,
                            [],
                            [
                                {
                                    "kind": "lexicon",
                                    "backend": self.lexicon.backend_name,
                                    "contract": self.lexicon.contract_version,
                                }
                            ],
                        )
                else:
                    morphology_inputs = {
                        "source_text": source_text,
                        "task_type": self.task.task_type,
                        "stage_policy": "disabled",
                    }
                    def morphology_operation():
                        return (
                            self.task.skipped_morphology_output(),
                            None,
                            None,
                            [],
                            [
                                {
                                    "kind": "stage_policy",
                                    "stage": "morphology",
                                    "enabled": False,
                                }
                            ],
                        )
                morphology = self._stage(
                    stage="morphology",
                    chunk=chunk,
                    inputs=morphology_inputs,
                    dependencies=[],
                    operation=morphology_operation,
                    force=force("morphology"),
                    retry_failed=retry_failed,
                )
                records["morphology"] = morphology.record
            if through == "morphology":
                return self._summary(chunk, records)

            lexical = records["morphology"]["output"]
            if should_run("structural_parse"):
                if self.task.structural_enabled:
                    spec = self._structural_model(chunk)
                    prompt = structural_prompt(
                        chunk,
                        lexical["morphology"],
                        max_forms=int(
                            self.config.section("evidence").get(
                                "morphology_prompt_forms", 180
                            )
                        ),
                    )
                    response_schema = structural_wire_schema(source_text)
                    structural_inputs = {
                        "target_latin": chunk["target_latin"],
                        "context_before": chunk.get("context_before"),
                        "context_after": chunk.get("context_after"),
                        "morphology_cache_key": records["morphology"]["cache_key"],
                        "prompt_digest": self._prompt_digest(prompt),
                        "response_schema_digest": self._prompt_digest(
                            json.dumps(response_schema, sort_keys=True)
                        ),
                    }
                    def structural_operation():
                        return self._structured_call(
                            spec,
                            prompt,
                            lambda value: expand_structural_wire(
                                value, source_text
                            ),
                            response_schema=response_schema,
                        )
                else:
                    spec = None
                    structural_inputs = {
                        "source_text": source_text,
                        "context_before": chunk.get("context_before"),
                        "context_after": chunk.get("context_after"),
                        "morphology_cache_key": records["morphology"]["cache_key"],
                        "task_type": self.task.task_type,
                        "stage_policy": "disabled",
                    }
                    def structural_operation():
                        return (
                            self.task.skipped_structural_output(chunk),
                            None,
                            None,
                            [],
                            [
                                {
                                    "kind": "stage_policy",
                                    "stage": "structural_parse",
                                    "enabled": False,
                                }
                            ],
                        )
                result = self._stage(
                    stage="structural_parse",
                    chunk=chunk,
                    inputs=structural_inputs,
                    dependencies=[records["morphology"]],
                    operation=structural_operation,
                    model=spec,
                    force=force("structural_parse"),
                    retry_failed=retry_failed,
                )
                records["structural_parse"] = result.record
            if through == "structural_parse":
                return self._summary(chunk, records)

            # Witness prompts deliberately depend only on source/context and
            # their own role configuration. Neither witness receives the
            # structural result or the other witness.
            for stage in ("witness_a", "witness_b"):
                if not should_run(stage):
                    continue
                spec = self._model(stage)
                prompt = witness_prompt(chunk, self.task)
                output_budget = estimate_witness_output_budget(
                    chunk,
                    prompt,
                    max_output_tokens=spec.max_output_tokens,
                    context_window=spec.context,
                )

                def witness_operation(
                    spec: ModelSpec = spec,
                    prompt: str = prompt,
                    output_budget: dict[str, Any] = output_budget,
                ):
                    if not output_budget["proceed"]:
                        raise WitnessOutputBudgetError(output_budget)
                    response = self.provider.chat(
                        spec,
                        prompt,
                        json_mode=False,
                    )
                    proposal = parse_plain_witness_proposal(response.content)
                    return (
                        proposal,
                        response.content,
                        response.used_model,
                        response.attempts,
                        [],
                    )

                result = self._stage(
                    stage=stage,
                    chunk=chunk,
                    inputs=(
                        {"target_latin": chunk["target_latin"], "context_before": chunk.get("context_before"), "context_after": chunk.get("context_after"), "request_context_before": "", "request_context_after": "", "context_policy": "auxiliary_latin_withheld_from_witness", "prompt_digest": self._prompt_digest(prompt), "request_prompt": prompt, "response_contract": "witness_plain_v4", "request_schema": None, "output_budget": output_budget, "blind_to": ["other_witness", "prosecutor", "adjudicator", "external_english"]}
                        if self.task.is_translation
                        else {"source_text": source_text, "context_before": chunk.get("context_before"), "context_after": chunk.get("context_after"), "request_context_before": "", "request_context_after": "", "context_policy": "auxiliary_context_withheld_from_witness", "task_type": self.task.task_type, "prompt_digest": self._prompt_digest(prompt), "request_prompt": prompt, "response_contract": "witness_plain_v4", "request_schema": None, "output_budget": output_budget, "blind_to": ["other_witness", "prosecutor", "adjudicator", "external_target_text"]}
                    ),
                    dependencies=[],
                    operation=witness_operation,
                    model=spec,
                    force=force(stage),
                    retry_failed=retry_failed,
                )
                records[stage] = result.record
                if through == stage:
                    return self._summary(chunk, records)

            if should_run("witness_a_validation"):
                self._validate_witnesses(
                    chunk,
                    records,
                    force_stage=force_stage,
                    retry_failed=retry_failed,
                )
                for stage in (
                    "witness_a_validation",
                    "witness_b_validation",
                    "witness_gate",
                ):
                    if through == stage:
                        return self._summary(chunk, records)

            witness_a = records["witness_a"]["output"]["translation"]
            witness_b = records["witness_b"]["output"]["translation"]
            witness_gate = records["witness_gate"]["output"]
            allowed_base_witnesses = list(
                witness_gate.get("allowed_base_witnesses") or []
            )
            if should_run("deterministic_checks"):
                editorial_precedents = self.editorial_memory.match(
                    source_text
                )
                editorial_memory_identity = self.editorial_memory.cache_identity()

                def deterministic_checks_operation():
                    output = run_deterministic_checks(
                        chunk,
                        witness_a,
                        witness_b,
                        scripture=self.evidence.scripture,
                        witness_gate=records["witness_gate"]["output"],
                    )
                    output["editorial_precedents"] = editorial_precedents
                    output["editorial_precedent_policy"] = {
                        "role": "human_approved_project_consistency",
                        "not_source_evidence": True,
                    }
                    return (
                        output,
                        None,
                        None,
                        [],
                        [
                            {"kind": "deterministic_checks", "version": 2},
                            {
                                "kind": "editorial_precedent_index",
                                **editorial_memory_identity,
                            },
                        ],
                    )

                result = self._stage(
                    stage="deterministic_checks",
                    chunk=chunk,
                    inputs=(
                        {"target_latin": chunk["target_latin"], "checks_version": CHECKS_VERSION, "witness_a_key": records["witness_a"]["cache_key"], "witness_b_key": records["witness_b"]["cache_key"], "witness_gate_key": records["witness_gate"]["cache_key"], "witness_quorum": records["witness_gate"]["output"].get("quorum"), "annotations": chunk.get("annotations", []), "page_markers": chunk.get("page_markers", []), "evidence_service": self.evidence.cache_identity(), "editorial_memory": editorial_memory_identity}
                        if self.task.is_translation
                        else {"source_text": source_text, "task_type": self.task.task_type, "checks_version": CHECKS_VERSION, "witness_a_key": records["witness_a"]["cache_key"], "witness_b_key": records["witness_b"]["cache_key"], "witness_gate_key": records["witness_gate"]["cache_key"], "witness_quorum": records["witness_gate"]["output"].get("quorum"), "annotations": chunk.get("annotations", []), "page_markers": chunk.get("page_markers", []), "evidence_service": self.evidence.cache_identity(), "editorial_memory": editorial_memory_identity}
                    ),
                    dependencies=[records["witness_a"], records["witness_b"], records["witness_gate"]],
                    operation=deterministic_checks_operation,
                    force=force("deterministic_checks"),
                    retry_failed=retry_failed,
                )
                records["deterministic_checks"] = result.record
            shadow_decisions = self._record_shadow_routing_decisions(
                run_id=self.shadow_run_id,
                chunk=chunk,
                records=records,
            )
            if through == "deterministic_checks":
                return self._summary(chunk, records)

            structural = records["structural_parse"]["output"]
            checks = records["deterministic_checks"]["output"]
            if should_run("prosecutor_initial"):
                spec = self._model("prosecutor")
                response_schema = prosecutor_schema()
                budgeted_prompt = budgeted_prosecutor_prompt(
                    chunk,
                    structural,
                    lexical,
                    checks,
                    witness_a,
                    witness_b,
                    max_evidence_requests=max(
                        0,
                        int(
                            self.config.section("evidence").get(
                                "max_requests_per_round", 6
                            )
                        ),
                    ),
                    budget=self.prosecutor_input_budget,
                    witness_gate=witness_gate,
                    task=self.task,
                )

                def initial_prosecutor_operation():
                    if not budgeted_prompt.fits or budgeted_prompt.prompt is None:
                        raise ProsecutorInputBudgetError(budgeted_prompt.receipt)
                    output, raw, actual_model, attempts, provenance = (
                        self._structured_call(
                            spec,
                            budgeted_prompt.prompt,
                            lambda value: validate_prosecutor(value, witness_gate=witness_gate),
                            response_schema=response_schema,
                        )
                    )
                    provenance.append(
                        {
                            "kind": "prosecutor_input_budget",
                            "receipt": budgeted_prompt.receipt,
                            "provider_called": True,
                        }
                    )
                    return output, raw, actual_model, attempts, provenance

                result = self._stage(
                    stage="prosecutor_initial",
                    chunk=chunk,
                    inputs={"prompt_digest": self._prompt_digest(budgeted_prompt.prompt) if budgeted_prompt.prompt is not None else None, "request_prompt": budgeted_prompt.prompt, "input_budget": budgeted_prompt.receipt, "response_schema_digest": self._prompt_digest(json.dumps(response_schema, sort_keys=True)), "witness_quorum": witness_gate.get("quorum"), "valid_witnesses": witness_gate.get("valid_witnesses", []), "invalid_witnesses_supplied_to_model": False if witness_gate.get("mode") == "degraded" else None, "dependency_keys": [records[name]["cache_key"] for name in ("morphology", "structural_parse", "witness_a", "witness_b", "witness_gate", "deterministic_checks")]},
                    dependencies=[records[name] for name in ("morphology", "structural_parse", "witness_a", "witness_b", "witness_gate", "deterministic_checks")],
                    operation=initial_prosecutor_operation,
                    model=spec,
                    force=force("prosecutor_initial"),
                    retry_failed=retry_failed,
                )
                records["prosecutor_initial"] = result.record
            if through == "prosecutor_initial":
                return self._summary(chunk, records)

            initial = records["prosecutor_initial"]["output"]
            if should_run("research_prosecutor"):
                requests = initial.get("evidence_requests", [])
                configured_rounds = self.research_round_limits["prosecutor"]

                def prosecutor_research_operation():
                    if not requests:
                        round_output = {
                            "requests": [],
                            "request_limit": max(
                                0,
                                int(
                                    self.config.section("evidence").get(
                                        "max_requests_per_round", 6
                                    )
                                ),
                            ),
                            "executed_requests": [],
                            "omitted_requests_count": 0,
                            "evidence": [],
                        }
                        mode = "not_requested"
                    elif configured_rounds < 1:
                        round_output = {
                            "requests": requests,
                            "request_limit": 0,
                            "executed_requests": [],
                            "omitted_requests_count": len(requests),
                            "evidence": [],
                        }
                        mode = "disabled_by_round_limit"
                    else:
                        round_output = self.evidence.execute_round(
                            requests,
                            requested_by="prosecutor",
                            chunk=chunk,
                        )
                        mode = "executed"
                    round_output = {
                        **round_output,
                        "round": 1,
                        "mode": mode,
                    }
                    self._require_successful_evidence_round(round_output)
                    return (
                        round_output,
                        None,
                        None,
                        [],
                        [{"kind": "evidence_service", "bounded": True}],
                    )

                result = self._stage(
                    stage="research_prosecutor",
                    chunk=chunk,
                    inputs={"orchestration_version": 2, "requests": requests, "round_limit": configured_rounds, "prosecutor_key": records["prosecutor_initial"]["cache_key"], "evidence_service": self.evidence.cache_identity()},
                    dependencies=[records["prosecutor_initial"]],
                    operation=prosecutor_research_operation,
                    force=force("research_prosecutor"),
                    retry_failed=retry_failed,
                )
                records["research_prosecutor"] = result.record
            if through == "research_prosecutor":
                return self._summary(chunk, records)

            prosecutor_evidence = records["research_prosecutor"]["output"]["evidence"]
            if should_run("prosecutor_grounded"):
                if not initial.get("evidence_requests"):
                    def grounded_without_call():
                        copied = dict(initial)
                        copied["evidence_requests"] = []
                        copied["grounding"] = {"mode": "visible_prompt_evidence_only", "evidence_ids": []}
                        return copied, None, None, [], []

                    operation = grounded_without_call
                    spec = None
                    prompt_digest = None
                else:
                    if configured_rounds < 1:
                        def no_round():
                            copied = dict(initial)
                            copied["status"] = "unresolved"
                            copied["evidence_requests"] = []
                            copied["grounding"] = {"mode": "research_round_disabled", "evidence_ids": []}
                            return copied, None, None, [], []
                        operation = no_round
                        spec = None
                        prompt_digest = None
                    else:
                        spec = self._model("prosecutor")
                        response_schema = prosecutor_schema()
                        budgeted_prompt = budgeted_grounded_prosecutor_prompt(
                            chunk,
                            initial,
                            prosecutor_evidence,
                            response_schema=response_schema,
                            budget=self.prosecutor_input_budget,
                            task=self.task,
                        )
                        prompt = budgeted_prompt.prompt
                        prompt_digest = (
                            self._prompt_digest(prompt) if prompt is not None else None
                        )

                        def validate_grounded_output(value: dict[str, Any]) -> dict[str, Any]:
                            # The bounded grounding round cannot issue requests.
                            # Repair only the observed contradictory status/list
                            # pair; malformed requests and other invalid output
                            # still pass through the ordinary strict validator.
                            if (
                                value.get("status") == "requires_evidence"
                                and value.get("evidence_requests") == []
                            ):
                                value = dict(value)
                                value["status"] = "unresolved"
                                value["grounding_contract_correction"] = {
                                    "from_status": "requires_evidence",
                                    "to_status": "unresolved",
                                    "reason": "bounded_grounding_round_cannot_issue_new_requests",
                                }
                            return validate_prosecutor(value, witness_gate=witness_gate)

                        operation = lambda: self._structured_call(
                            spec,
                            prompt,
                            validate_grounded_output,
                            response_schema=response_schema,
                        )
                        if not budgeted_prompt.fits or prompt is None:
                            def grounded_budget_failure():
                                raise GroundedProsecutorInputBudgetError(
                                    budgeted_prompt.receipt
                                )

                            operation = grounded_budget_failure
                        else:
                            original_grounded_operation = operation

                            def grounded_operation_with_budget_receipt():
                                output, raw, actual_model, attempts, provenance = (
                                    original_grounded_operation()
                                )
                                provenance.append(
                                    {
                                        "kind": "grounded_prosecutor_input_budget",
                                        "receipt": budgeted_prompt.receipt,
                                        "provider_called": True,
                                    }
                                )
                                return output, raw, actual_model, attempts, provenance

                            operation = grounded_operation_with_budget_receipt
                result = self._stage(
                    stage="prosecutor_grounded",
                    chunk=chunk,
                    inputs={"initial_key": records["prosecutor_initial"]["cache_key"], "research_key": records["research_prosecutor"]["cache_key"], "round_limit": configured_rounds, "prompt_digest": prompt_digest, "input_budget": budgeted_prompt.receipt if spec is not None and configured_rounds >= 1 and initial.get("evidence_requests") else None, "response_schema_digest": self._prompt_digest(json.dumps(response_schema, sort_keys=True)) if spec is not None else None},
                    dependencies=[records["prosecutor_initial"], records["research_prosecutor"]],
                    operation=operation,
                    model=spec,
                    force=force("prosecutor_grounded"),
                    retry_failed=retry_failed,
                )
                records["prosecutor_grounded"] = result.record
            if through == "prosecutor_grounded":
                return self._summary(chunk, records)

            grounded = records["prosecutor_grounded"]["output"]
            adjudicator_rounds = self.research_round_limits["adjudicator"]

            adjudicator_dependencies = [
                records[name]
                for name in (
                    "morphology",
                    "structural_parse",
                    "witness_a",
                    "witness_b",
                    "witness_gate",
                    "deterministic_checks",
                    "prosecutor_grounded",
                )
            ]
            if should_run("adjudicator_initial"):
                spec = self._model("adjudicator")
                response_schema = adjudication_schema(allowed_base_witnesses)
                budgeted_prompt = budgeted_adjudicator_prompt(
                    chunk,
                    witness_a,
                    witness_b,
                    structural,
                    lexical,
                    checks,
                    grounded,
                    prosecutor_evidence,
                    response_schema=response_schema,
                    budget=self.adjudicator_input_budget,
                    witness_gate=witness_gate,
                    task=self.task,
                )

                def initial_adjudicator_operation():
                    if not budgeted_prompt.fits or budgeted_prompt.prompt is None:
                        raise AdjudicatorInputBudgetError(budgeted_prompt.receipt)
                    output, raw, actual_model, attempts, provenance = (
                        self._structured_call(
                            spec,
                            budgeted_prompt.prompt,
                            lambda value: self._expand_adjudication_for_task(
                                value,
                                witness_a,
                                witness_b,
                                allowed_base_witnesses=allowed_base_witnesses,
                                task=self.task,
                            ),
                            response_schema=response_schema,
                        )
                    )
                    provenance.append(
                        {
                            "kind": "adjudicator_input_budget",
                            "receipt": budgeted_prompt.receipt,
                            "provider_called": True,
                        }
                    )
                    return output, raw, actual_model, attempts, provenance

                result = self._stage(
                    stage="adjudicator_initial",
                    chunk=chunk,
                    inputs={
                        "round": 0,
                        "adjudication_contract_version": 2,
                        "witness_quorum": witness_gate.get("quorum"),
                        "allowed_base_witnesses": allowed_base_witnesses,
                        "automatic_acceptance_allowed": witness_gate.get(
                            "automatic_acceptance_allowed"
                        ),
                        "prompt_digest": (
                            self._prompt_digest(budgeted_prompt.prompt)
                            if budgeted_prompt.prompt is not None
                            else None
                        ),
                        "input_budget": budgeted_prompt.receipt,
                        "response_schema_digest": self._prompt_digest(
                            json.dumps(response_schema, sort_keys=True)
                        ),
                        "evidence_ids": [
                            item.get("evidence_id") for item in prosecutor_evidence
                        ],
                        "dependency_keys": [
                            record["cache_key"] for record in adjudicator_dependencies
                        ],
                    },
                    dependencies=adjudicator_dependencies,
                    operation=initial_adjudicator_operation,
                    model=spec,
                    force=force("adjudicator_initial"),
                    retry_failed=retry_failed,
                    recover_failed=lambda record: self._recover_adjudication_output(
                        record,
                        witness_a,
                        witness_b,
                        allowed_base_witnesses,
                        self.task,
                    ),
                )
                records["adjudicator_initial"] = result.record
            if through == "adjudicator_initial":
                return self._summary(chunk, records)

            initial_decision = records["adjudicator_initial"]["output"]
            adjudicator_requests = initial_decision.get("evidence_requests", [])
            if should_run("research_adjudicator"):
                def adjudicator_research_operation():
                    if not adjudicator_requests:
                        round_output = {
                            "requests": [],
                            "request_limit": max(
                                0,
                                int(
                                    self.config.section("evidence").get(
                                        "max_requests_per_round", 6
                                    )
                                ),
                            ),
                            "executed_requests": [],
                            "omitted_requests_count": 0,
                            "evidence": [],
                        }
                        mode = "not_requested"
                    elif adjudicator_rounds < 1:
                        round_output = {
                            "requests": adjudicator_requests,
                            "request_limit": 0,
                            "executed_requests": [],
                            "omitted_requests_count": len(
                                adjudicator_requests
                            ),
                            "evidence": [],
                        }
                        mode = "disabled_by_round_limit"
                    else:
                        round_output = self.evidence.execute_round(
                            adjudicator_requests,
                            requested_by="adjudicator",
                            chunk=chunk,
                        )
                        mode = "executed"
                    round_output = {
                        **round_output,
                        "round": 1,
                        "adjudication_contract_version": 2,
                        "mode": mode,
                    }
                    self._require_successful_evidence_round(round_output)
                    return (
                        round_output,
                        None,
                        None,
                        [],
                        [{"kind": "evidence_service", "bounded": True}],
                    )

                research_result = self._stage(
                    stage="research_adjudicator",
                    chunk=chunk,
                    inputs={
                        "orchestration_version": 2,
                        "round": 1,
                        "round_limit": adjudicator_rounds,
                        "requests": adjudicator_requests,
                        "adjudicator_initial_key": records["adjudicator_initial"][
                            "cache_key"
                        ],
                        "evidence_service": self.evidence.cache_identity(),
                    },
                    dependencies=[records["adjudicator_initial"]],
                    operation=adjudicator_research_operation,
                    force=force("research_adjudicator"),
                    retry_failed=retry_failed,
                )
                records["research_adjudicator"] = research_result.record
            if through == "research_adjudicator":
                return self._summary(chunk, records)

            adjudicator_evidence = records["research_adjudicator"]["output"][
                "evidence"
            ]
            if should_run("adjudicator"):
                if not adjudicator_requests or adjudicator_rounds < 1:
                    def retain_initial_decision():
                        decision = json.loads(
                            json.dumps(initial_decision, ensure_ascii=False)
                        )
                        decision["grounding"] = {
                            "mode": (
                                "no_follow_up_requested"
                                if not adjudicator_requests
                                else "research_round_disabled"
                            ),
                            "evidence_ids": [],
                        }
                        return decision, None, None, [], []

                    final_operation = retain_initial_decision
                    final_spec = None
                    final_prompt_digest = None
                else:
                    final_spec = self._model("adjudicator")
                    final_response_schema = adjudication_schema(
                        allowed_base_witnesses
                    )
                    all_evidence = prosecutor_evidence + adjudicator_evidence
                    final_budgeted_prompt = budgeted_adjudicator_prompt(
                        chunk,
                        witness_a,
                        witness_b,
                        structural,
                        lexical,
                        checks,
                        grounded,
                        all_evidence,
                        response_schema=final_response_schema,
                        budget=self.adjudicator_input_budget,
                        witness_gate=witness_gate,
                        task=self.task,
                    )
                    final_prompt_digest = (
                        self._prompt_digest(final_budgeted_prompt.prompt)
                        if final_budgeted_prompt.prompt is not None
                        else None
                    )

                    def guarded_final_adjudicator_operation():
                        if (
                            not final_budgeted_prompt.fits
                            or final_budgeted_prompt.prompt is None
                        ):
                            raise AdjudicatorInputBudgetError(
                                final_budgeted_prompt.receipt
                            )
                        output, raw, actual_model, attempts, provenance = (
                            self._structured_call(
                                final_spec,
                                final_budgeted_prompt.prompt,
                                lambda value: self._expand_adjudication_for_task(
                                    value,
                                    witness_a,
                                    witness_b,
                                    allowed_base_witnesses=allowed_base_witnesses,
                                    task=self.task,
                                ),
                                response_schema=final_response_schema,
                            )
                        )
                        provenance.append(
                            {
                                "kind": "adjudicator_input_budget",
                                "receipt": final_budgeted_prompt.receipt,
                                "provider_called": True,
                            }
                        )
                        return output, raw, actual_model, attempts, provenance

                    final_operation = guarded_final_adjudicator_operation
                result = self._stage(
                    stage="adjudicator",
                    chunk=chunk,
                    inputs={
                        "round": 1,
                        "initial_key": records["adjudicator_initial"]["cache_key"],
                        "research_key": records["research_adjudicator"]["cache_key"],
                        "prompt_digest": final_prompt_digest,
                        "input_budget": (
                            final_budgeted_prompt.receipt
                            if final_spec is not None
                            else None
                        ),
                        "response_schema_digest": (
                            self._prompt_digest(
                                json.dumps(final_response_schema, sort_keys=True)
                            )
                            if final_spec is not None
                            else None
                        ),
                        "evidence_ids": [
                            item.get("evidence_id")
                            for item in prosecutor_evidence + adjudicator_evidence
                        ],
                        "witness_quorum": witness_gate.get("quorum"),
                        "allowed_base_witnesses": allowed_base_witnesses,
                        "automatic_acceptance_allowed": witness_gate.get(
                            "automatic_acceptance_allowed"
                        ),
                    },
                    dependencies=[
                        records["adjudicator_initial"],
                        records["research_adjudicator"],
                    ],
                    operation=final_operation,
                    model=final_spec,
                    force=force("adjudicator"),
                    retry_failed=retry_failed,
                    recover_failed=lambda record: self._recover_adjudication_output(
                        record,
                        witness_a,
                        witness_b,
                        allowed_base_witnesses,
                        self.task,
                    ),
                )
                records["adjudicator"] = result.record
            if through == "adjudicator":
                return self._summary(chunk, records)

            if should_run("finalize"):
                original_decision = records["adjudicator"]["output"]

                def finalize_operation():
                    return (
                        self._finalize_output(
                            chunk,
                            original_decision,
                            prosecutor_evidence,
                            adjudicator_evidence,
                            records["witness_gate"]["output"],
                            witness_a,
                            witness_b,
                            checks.get("findings", []),
                            self.adjudicator_edit_budget,
                        ),
                        None,
                        None,
                        [],
                        [],
                    )

                result = self._stage(
                    stage="finalize",
                    chunk=chunk,
                    inputs=self._finalization_inputs(
                        records["adjudicator"],
                        prosecutor_evidence,
                        adjudicator_evidence,
                        records["witness_gate"],
                        records["witness_a"],
                        records["witness_b"],
                        self.adjudicator_edit_budget,
                    ),
                    dependencies=[
                        records["adjudicator"],
                        records["witness_gate"],
                        records["witness_a"],
                        records["witness_b"],
                    ],
                    operation=finalize_operation,
                    force=force("finalize"),
                    retry_failed=retry_failed,
                )
                records["finalize"] = result.record
            if should_run("semantic_review"):
                finalized = records["finalize"]["output"]
                draft = str(finalized.get("final_draft") or "")
                semantic_config = self.config.section("semantic_review")
                enabled = bool(semantic_config.get("enabled", False) and self.task.is_translation)
                if enabled:
                    verifier_spec = self._model("semantic_verifier")
                    corrector_spec = self._model("semantic_corrector")
                    max_attempts = int(semantic_config.get("max_correction_attempts", 1))
                    max_changed_words = int(semantic_config.get("max_changed_words", 60))
                    raw_calls: list[dict[str, Any]] = []
                    attempts: list[dict[str, Any]] = []

                    def call(spec: ModelSpec, prompt: str, validator, schema):
                        try:
                            value, raw, _used_model, call_attempts, _provenance = self._structured_call(
                                spec, prompt, validator, response_schema=schema
                            )
                        except ModelOutputError as exc:
                            raw_calls.append({"role": spec.role, "response": exc.raw_response,
                                              "error": str(exc)})
                            attempts.extend(exc.response.attempts)
                            raise
                        except ProviderCallError as exc:
                            raw_calls.append({"role": spec.role, "error": str(exc)})
                            attempts.extend(exc.attempts)
                            raise
                        raw_calls.append({"role": spec.role, "response": raw})
                        attempts.extend(call_attempts)
                        return value

                    def semantic_operation():
                        output = run_semantic_review(
                            chunk,
                            draft,
                            lambda english: call(
                                verifier_spec,
                                verification_prompt(chunk, english),
                                lambda value: validate_verification(value, source_text, english),
                                VERIFICATION_SCHEMA,
                            ),
                            lambda english, findings: call(
                                corrector_spec,
                                correction_prompt(chunk, english, findings),
                                lambda value: value,
                                CORRECTION_SCHEMA,
                            ),
                            max_attempts=max_attempts,
                            max_changed_words=max_changed_words,
                            validated_verifier=bool(semantic_config.get("validated_for_publication", False)),
                        )
                        output["source_ingested"] = True
                        output["translation_generated"] = bool(draft)
                        output["structural_validation_passed"] = not any(
                            item.get("severity") == "high"
                            for item in (finalized.get("final_checks") or {}).get("findings", [])
                            if item.get("status") != "pass"
                        )
                        output["semantic_verification_completed"] = True
                        output["model_calls"] = len(raw_calls)
                        return output, json.dumps(raw_calls, ensure_ascii=False), verifier_spec.cache_identity(), attempts, []
                else:
                    verifier_spec = None
                    corrector_spec = None
                    max_attempts = 0
                    max_changed_words = 0

                    def semantic_operation():
                        return ({"semantic_status": "disabled", "final_draft": draft,
                                 "automated_semantic_ready": False,
                                 "human_editorial_approved": False,
                                 "publication_approved": False}, None, None, [], [])

                result = self._stage(
                    stage="semantic_review",
                    chunk=chunk,
                    inputs={
                        "policy_version": REVIEW_POLICY_VERSION,
                        "enabled": enabled,
                        "final_draft": draft,
                        "verifier": verifier_spec.cache_identity() if verifier_spec else None,
                        "corrector": corrector_spec.cache_identity() if corrector_spec else None,
                        "max_attempts": max_attempts,
                        "max_changed_words": max_changed_words,
                        "validated_for_publication": bool(semantic_config.get("validated_for_publication", False)),
                        "initial_prompt_digest": self._prompt_digest(verification_prompt(chunk, draft)) if enabled else None,
                    },
                    dependencies=[records["finalize"]],
                    operation=semantic_operation,
                    model=verifier_spec,
                    force=force("semantic_review"),
                    retry_failed=retry_failed,
                )
                records["semantic_review"] = result.record
            self._record_shadow_final_outcome(
                run_id=self.shadow_run_id,
                chunk=chunk,
                records=records,
                decisions=shadow_decisions,
            )
            summary = self._summary(chunk, records)
            self._progress({
                "event": "chunk_complete",
                "chunk_id": chunk["chunk_id"],
                "status": summary["status"],
                "completed_stages": summary["completed_stages"],
            })
            return summary
        except StageIncomplete as exc:
            records[exc.record["stage"]] = exc.record
            summary = self._summary(chunk, records, incomplete=True, error=str(exc))
            self._progress({
                "event": "chunk_complete",
                "chunk_id": chunk["chunk_id"],
                "status": summary["status"],
                "completed_stages": summary["completed_stages"],
                "failed_stage": summary["failed_stage"],
            })
            return summary

    def run_experimental_witness(
        self,
        chunk: dict[str, Any],
        *,
        role: str = "experimental_translategemma",
        force: bool = False,
        retry_failed: bool = False,
    ) -> dict[str, Any]:
        """Run an isolated optional witness without promoting it to production."""
        spec = self._model(role)
        prompt = witness_prompt(chunk, self.task)
        stage = "experimental_witness_" + "".join(
            char if char.isalnum() or char == "_" else "_" for char in role
        )

        def operation():
            response = self.provider.chat(spec, prompt, json_mode=False)
            rendered = response.content.strip()
            if not rendered:
                raise ModelOutputError(
                    f"Experimental witness returned an empty {self.task.operation_label}",
                    raw_response=response.content,
                    response=response,
                )
            return (
                {"translation": rendered, "production_role": False},
                response.content,
                response.used_model,
                response.attempts,
                [{"kind": "experimental_witness", "not_production_input": True}],
            )

        try:
            if self.task.is_modernization:
                inputs = {
                    "source_text": self.task.source_text(chunk),
                    "task_type": self.task.task_type,
                    "context_before": chunk.get("context_before"),
                    "context_after": chunk.get("context_after"),
                    "blind_to": [
                        "production_witnesses",
                        "prosecutor",
                        "adjudicator",
                        "external_target_text",
                    ],
                }
            else:
                inputs = {
                    "target_latin": chunk["target_latin"],
                    "context_before": chunk.get("context_before"),
                    "context_after": chunk.get("context_after"),
                    "blind_to": [
                        "production_witnesses",
                        "prosecutor",
                        "adjudicator",
                        "external_english",
                    ],
                }
            return self._stage(
                stage=stage,
                chunk=chunk,
                inputs=inputs,
                dependencies=[],
                operation=operation,
                model=spec,
                force=force,
                retry_failed=retry_failed,
            ).record
        except StageIncomplete as exc:
            return exc.record

    @staticmethod
    def _prompt_digest(prompt: str) -> str:
        from .cache import canonical_digest

        return canonical_digest(prompt)

    @staticmethod
    def _summary(
        chunk: dict[str, Any],
        records: dict[str, dict[str, Any]],
        *,
        incomplete: bool = False,
        error: str | None = None,
    ) -> dict[str, Any]:
        final = records.get("finalize", {}).get("output")
        semantic = records.get("semantic_review", {}).get("output")
        status = (final or {}).get("final_status", "partial")
        if (semantic or {}).get("semantic_status") in {"needs_review", "unvalidated_verifier"} and status in {"accepted", "corrected"}:
            status = "human_review"
        return {
            "chunk_id": chunk["chunk_id"],
            "status": "incomplete" if incomplete else status,
            "completed_stages": [name for name in STAGE_ORDER if records.get(name, {}).get("status") == "complete"],
            "failed_stage": next((name for name, value in records.items() if value.get("status") != "complete"), None),
            "error": error,
            "semantic_status": (semantic or {}).get("semantic_status"),
            "records": records,
        }

    def assemble_audit(
        self, chunk: dict[str, Any], *, profile: str | None = None
    ) -> dict[str, Any]:
        selected_profile = profile or self.model_profile
        all_records = self.cache.inspect(
            chunk_id=chunk["chunk_id"], include_attempts=True
        )
        records = [
            record
            for record in all_records
            if (
                not (record.get("cache_material") or {}).get("source_fingerprint")
                or (record.get("cache_material") or {}).get("source_fingerprint")
                == chunk.get("source_fingerprint")
            )
            and (
                record.get("execution_profile", "production") == selected_profile
                or (
                    record.get("stage") == "morphology"
                    and not record.get("model")
                )
            )
        ]
        latest, missing_dependencies, lineage = active_dependency_lineage(records)
        final = latest.get("finalize", {}).get("output", {})
        semantic = latest.get("semantic_review", {}).get("output", {})
        witness_quorum = latest.get("witness_gate", {}).get("output", {})
        # A locally re-finalized historical run may deliberately carry an
        # incomplete witness_gate while still exposing its immutable old draft
        # as human_review. That is a policy outcome, not a missing artifact.
        pipeline_complete = all(
            latest.get(stage, {}).get("status")
            in ({"complete", "incomplete"} if stage == "witness_gate" else {"complete"})
            for stage in STAGE_ORDER
            if stage != "semantic_review" or self.config.section("semantic_review").get("enabled", False)
        ) and not missing_dependencies
        return {
            "schema_version": self.config.schema_version,
            "pipeline_version": self.config.pipeline_version,
            "execution_profile": selected_profile,
            "chunk_id": chunk["chunk_id"],
            "project": {
                "id": self.task.project_id,
                "task_type": self.task.task_type,
                "operation_label": self.task.operation_label,
                "source_language": self.task.source_language,
                "target_language": self.task.target_language,
                "source_label": self.task.source_label,
                "target_label": self.task.target_label,
            },
            "source": chunk["source"],
            "source_units": chunk["source_units"],
            "page_markers": chunk["page_markers"],
            "target_latin": chunk["target_latin"],
            "source_text": self.task.source_text(chunk),
            "context_before": chunk["context_before"],
            "context_after": chunk["context_after"],
            "source_spans": chunk["source_spans"],
            "annotations": chunk["annotations"],
            "witness_quorum": witness_quorum,
            "automatic_acceptance_allowed": witness_quorum.get(
                "automatic_acceptance_allowed", False
            ),
            "stages": latest,
            "audit_lineage": {
                **lineage,
                "missing_dependencies": missing_dependencies,
                "nonselected_history_count": max(0, len(records) - len(latest)),
            },
            "stage_history": sorted(
                records,
                key=lambda item: (
                    item.get("finished_at", ""),
                    item.get("stage", ""),
                    item.get("cache_key", ""),
                ),
            ),
            "final_draft": (
                semantic.get("final_draft", final.get("final_draft")) if pipeline_complete else None
            ),
            "semantic_review": semantic,
            "semantic_review_required": bool(self.config.section("semantic_review").get("enabled", False)),
            "publication": {
                "source_ingested": bool(chunk.get("source_fingerprint")),
                "translation_generated": bool(final.get("final_draft")),
                "structural_validation_passed": bool(semantic.get("structural_validation_passed")),
                "semantic_verification_completed": bool(semantic.get("semantic_verification_completed")),
                "substantive_findings_resolved": semantic.get("semantic_status") == "verified_draft",
                "human_editorial_review_completed": False,
                "publication_approved": False,
            },
            "final_status": (
                (
                    "human_review"
                    if semantic.get("semantic_status") in {"needs_review", "unvalidated_verifier"}
                    and final.get("final_status") in {"accepted", "corrected"}
                    else final.get("final_status", "incomplete")
                )
                if pipeline_complete
                else "incomplete"
            ),
            "human_review_requests": (
                final.get("human_review_requests", []) + [
                    {"latin": item["latin"], "english": item["english"],
                     "issue": item["explanation"], "action": "Review the semantic verifier finding against the Latin."}
                    for item in semantic.get("unresolved_findings", [])
                ] + ([{"latin": "", "english": "",
                       "issue": "The local semantic verifier missed known substantive Book VI errors.",
                       "action": "Obtain qualified editorial review before publication."}]
                     if semantic.get("semantic_status") == "unvalidated_verifier" else [])
                if pipeline_complete else []
            ),
            "unresolved_issues": (
                final.get("unresolved_issues", []) + [
                    {"latin": item["latin"], "english": item["english"],
                     "alternatives": [item["proposed"]] if item["proposed"] else [],
                     "missing_evidence": item["explanation"]}
                    for item in semantic.get("unresolved_findings", [])
                ] if pipeline_complete else []
            ),
        }


def write_audit_jsonl(path: Path, audits: list[dict[str, Any]]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_suffix(path.suffix + ".tmp")
    with temporary.open("w", encoding="utf-8") as handle:
        for audit in audits:
            handle.write(json.dumps(audit, ensure_ascii=False, separators=(",", ":")) + "\n")
    temporary.replace(path)
