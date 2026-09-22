# Decision Router Shadow Mode

Interpres may use a lightweight decision router as an advisory risk classifier,
but the router is not a translator, adjudicator, or textual authority.

## Intended Role

The router consumes existing pipeline artifacts and predicts what it would have
done:

```text
source / witnesses
        |
deterministic checks
        |
decision router
        |
shadow log only
```

Initial router output must not bypass prosecutor, research, adjudication, final
checks, or human review. The normal pipeline remains authoritative.

## First Integration Point

The safest first shadow point is after `deterministic_checks` and before
`prosecutor_initial`.

At that point the router can inspect:

- source text;
- witness A and B;
- witness validation/quorum;
- deterministic findings;
- task/project metadata;
- compact annotation metadata and source fingerprints.

For older-English modernization this is enough to classify bounded risk
signals, such as unchanged text, punctuation-only edits, archaic residue,
reverse modernization, protected quotations, Scripture references, theological
terms, and possible meaning changes.

For Latin translation, the same point is possible only after morphology,
structural parse, source evidence, and candidate translations already exist.
The router may classify risk over those artifacts, but must not independently
interpret Latin.

## Current Phase

The Chrysostom project enables the deterministic router in shadow mode. The
pipeline invokes it after `deterministic_checks` and before
`prosecutor_initial`, then continues through every existing stage regardless of
the routing result. Router or telemetry failures are non-authoritative and do
not interrupt the pipeline.

Configuration is project-local:

```yaml
decision_router:
  shadow_enabled: true
paths:
  routing_shadow_log: "artifacts/decision-router-shadow.jsonl"
```

Projects without `decision_router.shadow_enabled: true` retain the existing
behavior and produce no router telemetry. The implementation also restricts
this phase to the `chrysostom-homilies` modernization task.

`interpres.decision_router` provides:

- `RoutingContext`;
- `RoutingDecision`;
- `DecisionRouter` protocol;
- `DeterministicDecisionRouter`;
- optional `LayaDecisionRouter`;
- append-only JSONL shadow-event helpers;
- final-outcome summarization for false-safe evaluation.

Each configured router writes a `routing_decision` event followed, after
finalization, by a `final_outcome` event. Events are joined by
`(run_id, unit_id, router)`: `run_id` identifies the pipeline instance and
`unit_id` is the existing chunk ID. Logged context contains hashes, lengths,
allowlisted gate fields, compact deterministic findings, and routing metadata;
it does not duplicate source or witness text. Routing decisions carry stable
reason codes alongside human-readable explanations.

The Chrysostom project runs the deterministic and Laya routers side by side.
Laya receives bounded head/tail excerpts plus compact structured findings and
answers all routing questions in one non-generative forward pass. Install it
with `pip install -e .[laya]`. Its import, model loading, inference, output
validation, and logging are isolated from the deterministic router and normal
pipeline execution.

No pipeline stage is replaced, skipped, or controlled by either router.

## Evaluation

The raw safety metric is `false_safe`:

```text
router says low risk / would skip expensive review
but the completed pipeline or human review says review was required
```

Review-required outcomes include:

- final status `human_review` or `unresolved`;
- human-review requests;
- unresolved issues;
- high-severity final deterministic checks;
- evidence-validation issues;
- later human/editorial rejection or substantive correction;
- a final `corrected` status, applied edit, or meaningful prosecutor/adjudicator
  finding.

Raw `false_safe` remains an immutable mechanical comparison. A separate
evaluation classification distinguishes `genuine_router_miss`,
`downstream_model_failure`, `deterministic_false_positive`,
`genuine_escalation`, `matched_safe`, and `unclear`. It uses only structured
review causes and returns `unclear` when those records cannot establish whether
a real pre-prosecutor defect existed.

Secondary metrics include false-review rate, avoidable prosecutor calls,
avoidable research calls, agreement with final adjudication, and behavior by
task type, Scripture references, theological terminology, and witness quorum.

Router confidence is advisory until local editorial labels have been collected,
held-out evaluation has been run, and probabilities have been calibrated against
project data.
