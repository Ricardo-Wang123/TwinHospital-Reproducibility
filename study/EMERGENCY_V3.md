# Emergency department server comparison

The server rerun uses the `emergency-v3` design. The laptop `emergency-v2` runs are a discovery pilot. The release, prospective batch plan, model-serving settings and endpoint-specific data policy are frozen before the first server assignment.

## Conditions and clinical decisions

Each of 100 ED cases receives the same 27 consultation × prescribing × documentation workflows. The treating physician confirms S/O/A, signs a primary problem for each medication name, and decides the disposition. The pharmacist reviews the signed order. OpenHIS readback verifies closure.

| Pilot finding | Server protocol | Check |
| --- | --- | --- |
| Initial note, physician finalization and pharmacist review can exhaust the output budget | Apply action-specific limits to authored items, free text, source references and review reasons. Use the existing output-token budget and validate the fields locally. | Check the limits visible in the relevant calls, the accepted response, and the locked note. Report output-limit failures and omissions. |
| One drug can be proposed twice against different problems | The same physician receives the conflicting proposed bindings and makes one explicit signing decision on the primary binding. Signature and order issuance require distinct medication names with valid recorded problems. | Trace the confirmation to that physician and check the signed, reviewed order. |
| A prescriber can request the same formulary page repeatedly | Reuse the displayed page for a repeat of the normalized query set and offset. Show returned candidates, the result count and the availability of another page. A persistent repeat or exhausted lookup budget has a recorded terminal reason. | Check the page identity, the previous result, the cache reuse and which action the prescriber took next. |

The single primary binding determines attribution for the primary-problem medication measure. All signed medications are scored separately. A fixed note-length policy may limit how much detail fits under a heading. Evaluate omissions and unresolved evidence alongside document support.

## Server execution and reporting

Each partition has its own runner and native OpenHIS database, backend and gateway. Its model route uses one locally served replica and the approved data policy for that endpoint. A case stays in one partition with all 27 conditions. Intake reports and recovery lineage stay with that case. The scheduler may activate prepared partitions in stages.

For a multi-endpoint run, prepare a single native chain plan before dispatch. The runtime checks the partition, case set, endpoint and data-policy provenance and writes the plan hash into each batch specification. Supply the same file to `handoff.run report --merge … --partition-plan PLAN` and to `handoff.timeline --final-batches … --partition-plan PLAN`. A complete multi-part report requires one tip per partition. Code, models, generation settings, catalogue and references must match across parts.

Report the number of planned assignments, terminal outcomes, successful closures, and source-eligible clinical comparisons. Medication names and `catalogue-ingredients-v2` are separate concordance measures, each with its numerator and denominator. Active-ingredient scoring groups products across routes and forms. Clinical appropriateness and disputed groupings require blinded review. Report note verifier v3.1 unresolved items separately. Calibrate physician time on the available final A1–B1–C1 encounters and report the actual number used.

The private run receipt records the release and archive digests, the prospective plan digest, the native instances, endpoints, data-policy hashes, phase start times and observed dispatch. Recovery uses the same frozen release and reruns only assignments without a final result.

Before starting any part of the paper comparison, run `python -m sandbox.experiments.linked.native_partition register-study --plan PLAN` from the installed release's simulator directory. This records the project's study intent locally on the authorized server. It checks the release and preparation receipts, all 100 distinct patients across the 12 native partitions, the four local provider routes, their data policies and both evaluation references. The declaration and its digest are stored alongside the plan. The first batch and its interrupted-assignment recoveries carry the same registration digest. The scored report checks both reference digests.

For these registered batches, `formal_experiment` and `linked_acceptance.counts_as_formal_experiment` identify participation in this prospectively frozen workflow comparison. Engineering pilots and fictional rehearsals retain their original status. Native readback measures workflow execution. Assessment of clinical appropriateness requires separate blinded review.
