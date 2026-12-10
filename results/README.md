# Outcome measures and reports

## Emergency department study

| Outcome | Unit and denominator |
| --- | --- |
| Clinical closure | Assignments with a verified nonempty, pharmacy-approved final prescription and a locked note containing the physician's disposition, divided by all planned assignments. |
| Principal-condition regimen | Compare the distinct names on the final approved prescription with the documented names for the principal condition. Recall divides matched names by reference names. Precision divides matched names by signed names. Exact agreement requires equal sets under the frozen name-scoring rule. The product-code report gives recall and precision; the name-based report gives exact agreement, the discrepancy category and the matched, missing and additional names. |
| Ingredient agreement | Name-based report. Score the same signed list after replacing each name with the active ingredients of its catalogue products. Another product of the same ingredient then matches, a combination product counts each of its ingredients, and products that share one ingredient count once. Alternatives (`a or b`) apply as at the name level. Recall, precision, exact agreement and the discrepancy category are defined as for names, over ingredients. |
| Prescribing evidence | The private report joins the available source inventory, chart delivery, reading receipts, medication advice and the physician's signed decision. It preserves reasons at the specificity recorded by the physician. |
| Disposition agreement | Matching physician decisions divided by closures with a paired reference. The ED-to-ward cohort provides admission positives only. |
| Consultation | Count physician questions before the prescription is first signed. In A2 and A3, use the report receipt to count questions after reading. Match the initial assessment with the source ED diagnosis group. |
| Pharmacy review | Count an explicit pharmacist return for each round requiring physician action. Monitoring advice on an approved prescription is retained with the review. Report technical verification blocks separately. On the structured-order path, the version chain retains the initial signature, review findings, revisions, replacement read-back and final approval. In name-based runs only the approved list reaches OpenHIS; returned versions and reviews stay in the trace. |
| Documentation | Compare the first complete draft with the locked physician-confirmed note after whitespace normalization. Count physician text edits from the version chain. Check the authored final-order and disposition entries against the same-encounter OpenHIS read-back. |
| Within-stage time | For A1–A3, measure registration to the physician opening the consultation. For C1–C3, measure the first saved complete draft to the verified lock of the same note. The summary reports the median, quartiles and number of observed pairs in seconds. The end-to-end interval runs directly from verified registration to verified lock of the same encounter’s note. First submission for pharmacy review marks the prescribing boundary. An absent intermediate timestamp leaves only the affected stage intervals unmeasured. All durations use the run clock. Source specimen-processing and report-turnaround intervals add no simulated workload. Physician lookups count as work. |

The closure denominator includes incomplete assignments. Historical agreement measures concordance with the recorded visit. In the product-code report, workload combines all logged attempts for an assignment and includes physician work before consultation, consultation and later review; the name-based report reads the last attempt only. Elapsed time uses the selected attempt's clock, preserved through continuation. The stage counts include verified prescription and note read-backs from partially completed visits.

With `--medication-names-only`, the configuration of the current ED study, `handoff.run report` writes the name-based report (`handoff/medication_name_results.py`). It covers closure, name and ingredient agreement, the initial diagnosis group, disposition agreement, pharmacy returns, process counts, action counts, elapsed intervals from registration through consultation, first signature and approval to note lock, and document verification. It does not yet compute physician question counts by condition before the first signature (the action counts give question totals per role), the unchanged-draft rate, draft-to-lock time, the prescribing evidence join (`ed_metrics.prescribing_evidence`) or paired stage contrasts. Those rows of the table above describe the product-code report (`handoff/emergency_results.py`).

**`emergency-v2` runs.** The name-based report reads them with the same measures, with five differences.
- The execution checks add the ten checks of `soap_visit.CHECKS` ([execution checks](../study/SOAP_WORKFLOW.md#execution-checks)). A run that fails one is `verification_failed`.
- The initial diagnosis comes from the `record_diagnosis` call. That call follows the reassessment release and precedes every prescribing call.
- The comparison of authored Plan fields is skipped (`note_comparisons` returns no checks). The draft leaves the Plan pending, and the system writes the Plan from the approved order and the disposition. Execution check 5 verifies it.
- With `--verify-document-facts`, the audit scores the S/O/A draft, the S/O/A note that the physician confirmed and the locked note. The Plan comparison of the locked note is a consistency check, not a writer measure. The report accepts the audit of the confirmed note only when its version and content hash match the confirmed note that the run saved. The batch summary pools the draft and the locked note; the confirmed-note scores appear only in the private assignment report.
- A run whose prescribing setting differs from the batch specification stops the report with an error.

Closure in `emergency-v2` also requires the separately locked disposition record (`encounter.record_disposition`) and the record check of the locked note (`soap_visit.verified_closure`).

For `emergency-v2` runs, `handoff.run report` accepts `--reference` (source diagnosis and disposition) together with `--medication-reference` (clinician medication form, `.xlsx` or `.json`), counts diagnosis-group agreement across ICD-9-CM and ICD-10-CM while keeping exact-code agreement within ICD-10-CM, and adds an `emergency_v2` block with `prescribing_diagnosis`, coherence, not-admitted rate, draft-to-confirmed note edit rate, wrong-diagnosis counts, medication agreement scored on primary-problem lines (with all signed names reported beside it as a sensitivity analysis), both end-to-end and conditioned on a correct diagnosis for factors B and C only, and within-case paired contrasts with stratified bootstrap intervals (`ed_metrics.medication_name_paired_contrasts`). Offline note verification v3 (`sandbox/experiments/linked/note_verifier.py`) scores itemized S/O statements against visible sources and reviewed MIMIC-Note-Extract key-fact checklists.

**Ingredient agreement.** The name-based report scores the same approved lists by literal catalogue name and active ingredient. The source and clinician references use the same catalogue. The identity rule is `catalogue-ingredients-v2`.

- A declared `ingredient` field supplies the ingredients, split at `+`. A name-only entry first uses the existing whole-product mappings, including known brands and combinations. The fallback removes bracketed annotations, recognized strengths, presentation words and trailing drug salts. It keeps mineral salts distinct and retains numbers in drug names such as B-12 and D3. If stripping leaves nothing, the entry keeps its earlier name identity.
- A combination contributes each component, once per prescription. The fallback recognizes combination separators including slashes, conjunctions and hyphens between words. This is a catalogue name rule. Unlisted brands can remain separate, and unfamiliar hyphenated names can split. Dose, release type, formulation and route fall outside the ingredient comparison.
- `scored` counts prescriptions with a medication reference. `eligible_prescriptions` counts those whose reference names are all in the catalogue. Exact agreement and category rates divide by eligible prescriptions. Mean recall omits empty references, and mean precision omits empty signed lists.
- Rows in `assignments.private.json` hold `ingredient_comparison` for all signed names. In `emergency-v2` they also hold `primary_problem_ingredient_comparison`.
- In `summary.json`, `medication_ingredient_agreement.identity` gives the rule, catalogue-name count, declared-name count, distinct ingredient-set count and distinct individual-ingredient count. `ingredient.overall` and `ingredient.by_prescribing` give agreement and matched, missing and additional totals.
- The `emergency_v2` block includes `primary_problem_ingredient_agreement` and `all_signed_ingredient_agreement`. Its paired contrasts include ingredient metrics such as `primary_ingredient_exact_match`, with correct-diagnosis measures for factors B and C.
- Run `report` on a finished batch to compute these measures from saved lists. Give `--output` a fresh directory when rescoring a report written with an older identity rule.
- The separate `primary_ingredients` measure compares all signed ingredients with the primary-condition regimen in the source reference when the report runs without `--medication-reference`. It uses the original product-code ingredient mapping.

**Physician time.** The report charges the `DEFAULT_TIMING` constants. `handoff/timeline.py` rebuilds physician time offline from a batch's traces at measured human speeds and compares workflows within cases ([post-hoc timeline reconstruction](../study/SOAP_WORKFLOW.md#post-hoc-timeline-reconstruction)). Each timeline and paired contrast reports documentation time both with and without physician dictation. The baseline calibration uses the audit-log category without dictation. For a recovered comparison, pass the terminal batch directories with `--final-batches`. The report lists how many final assignments have a saved trace. For MIMIC runs its output is MIMIC-derived and stays in the authorized environment.

**Workflow halts and anomalies.** The batch's frozen halt policy decides what stops dispatch ([workflow halts](../simulator/README.md#recover-an-interrupted-comparison)).
- `app_iii_workflow_halts` counts each dispatcher session's halt by category and disease group.
- Under `first_classified_terminal_anomaly_per_session` the first classified anomaly halts, so an encounter's own anomaly appears only as a halt.
- Under `encounter_anomalies_per_assignment_v1` only a model service interruption, an OpenHIS write or readback anomaly and the rate breaker (`encounter_anomaly_rate`) halt. A model call that returned an unusable response counts as a model output format anomaly (`model_output_length_limit`, `model_output_channel_invalid`), and its attempt stays a final failure.
- `app_iii_workflow_anomalies` counts the encounter anomalies that the dispatcher recorded without halting, by category and reason code. Each attempt counts once, and an anomaly that tripped the breaker counts too. A batch under the first-anomaly policy reports `not_recorded_by_policy`.

**Interrupted comparisons.** A name-based report on a recovery batch covers the whole source comparison.
- Each planned assignment appears once. Its row comes from the last batch that ran it, and a recovered row records `recovered_in_batch` and its `source_status`.
- The denominator stays the source batch's planned assignments.
- Only assignments without a final result are rerun, so the source batch's completions and failures stay in the denominator unchanged. A technical failure gets one fresh retry across the whole chain.
- An attempt that failed only because another request had quarantined OpenHIS has no final result and is rerun. An OpenHIS reply with an HTTP error status is a technical failure.
- A batch under a code amendment also reruns the assignments the amendment could have altered, whatever their result. Their rows come from the amended code. All other rows come from code that the amendment leaves unchanged on their path.
- Workflow halts are summed across batches. Each batch keeps its own dispatch counts under `by_batch`.
- Recorded anomalies are summed across the batches that recorded them. Each batch keeps its counts and halt policy under `by_batch`. When some batches ran under the first-anomaly policy, the status is `partially_recorded` and `batches_without_anomaly_recording` names them.
- `interruption_recovery` lists the batch chain and names any code amendment. [Recovery procedure](../simulator/README.md#recover-an-interrupted-comparison)
- A merged report (`report --merge`) counts the assignments of all parts of one comparison. Its denominators are those of one batch with every part's cases. `merged_parts` lists the parts, and `interruption_recovery.parts` holds each part's chain.
- `app_iii_workflow_anomalies.by_batch` identifies each batch's part, recording policy, dispatcher session start and finish, workers and code-hash digest where recorded. The merged counts cover attempts from every batch with verified anomaly recording. A missing or incomplete log under the recording policy makes the pooled count unavailable.
- The pilot changed code, concurrency and anomaly recording during its run. Compare recorded anomalies within the periods that used the same policy. Earlier batches contribute closure outcomes and recorded halts. Using all planned encounters as the denominator for a pooled per-attempt anomaly rate would mix measurement periods and units.

The indication is fixed when the physician signs the order. Older runs without signed indications use the legacy scoring method in a separate batch. In the product-code report, execution signals are counted across attempts. A recovery links an observed repair to its triggering event.

```sh
python -m handoff.run --config "$RUN" audit --observe-native
python -m handoff.run --config "$RUN" report --reference "$ED_COHORT/reference.private.json"
```

## Frozen server comparison

The `emergency_v3` report block identifies the server design and uses the dual-reference ED measures. Each merged partition uses its declared endpoint and previously confirmed data policy. The summary records the verified plan hash. Keep the discovery pilot and server comparison in separate reports. [Protocol, measures and denominators](../study/EMERGENCY_V3.md)

## Document fact verification

Configure either ED design with `--medication-names-only --verify-document-facts`. The private assignment report retains the source and content hashes, section counts and individual findings. The main counts distinguish **support** (supported checkable claims divided by checkable claims) from **coverage** (distinct supported source facts divided by eligible source facts). A zero denominator yields an undefined rate. The report accepts an assignment's stored audit when its policy (`document_fact_verification_v2.1`), document versions and content hashes match the saved draft and the locked note. It uses the scores computed at run time. Planned assignments that did not reach the audit are counted as `not_audited`.

| Document | Reference and unit |
| --- | --- |
| A2/A3 intake report | Match each structured fact, including its identifier, topic, status and value, to the patient facts elicited during intake. Correctly recorded unknowns are counted separately. Check the rendered report, risk flags and unanswered questions. A2 and A3 share one frozen report per case. A1 has no separate report. The runtime report is rendered from the fact identifiers that the intake tool selects, so its support is complete by construction. Coverage and the rendering checks are the informative measures. |
| First complete SOAP note | Use only facts available to its writer. C2 receives physician dictation and the common clinical fields. C3 receives the dialogue, physician addendum and common clinical fields. |
| Signed SOAP note | Read the locked document from OpenHIS and score its Subjective, Objective and Assessment sections against the treating physician’s available sources. Preserve both version-specific denominators. |
| Plan | In `emergency-v1`, compare authored medication names and disposition to the approved order and the same encounter’s recorded destination. The stored Plan also carries a separately checked order block written by the system. In `emergency-v2` the system writes the whole Plan, so the comparison is a consistency check. |

For each SOAP section, the verifier indexes up to 12 unique source statements of at most 320 characters each. A checkable line cites a source identifier and its text in the appropriate section. A recorded measurement may omit its time qualifier. A stated time, value and unit must match the source. Repeating a citation earns no additional credit, including an Objective fact cited with and without its recording time. Untagged narrative and malformed identifiers are counted as unscored lines. Assessment support measures faithful reporting of the physician’s recorded diagnosis and certainty. A low coverage score warrants inspection of the narrative before attributing a clinical omission. [Verifier](../simulator/sandbox/experiments/linked/document_fact_verification.py)

## Metrics for `outpatient-v2`

The comparison writes a Markdown report and a JSON summary. The JSON records the workflow version, hospital interface, and model IDs.

| Measure | Calculation |
| --- | --- |
| Clinical artifacts | For each condition, count observed encounter traces, signed prescriptions, and locked notes. The JSON also counts runs with an original prescription candidate. The encounter files retain the intake report when present, prescription versions and pharmacist decisions, and note drafts. |
| History collection | Count direct physician questions in the consultation record frozen at the first submitted prescription. Count patient answers during AI intake, consultation and medication reconciliation separately. |
| Pharmacist returns | Among encounters that reached pharmacist review, report first-round returns, encounters ever returned, and total and mean returned rounds. Each blocking pharmacist decision counts once. Encoding-only revisions and verified payments after a return are reported separately. |
| Documentation edits | Compare successive saved versions. Count physician edits and rewrites that changed the note text. An unchanged signature adds no edit. |
| Modeled workload | Apply the configured activity weights to the physician and pharmacist separately and sum their work for each visit. Patient turns and API latency are reported separately. C3 supplementation is charged when the physician supplies an addendum. |
| Elapsed execution | Per visit, partition registration read-back to medication payment at the first submitted candidate, signed order and locked note. Each interval requires observed endpoints on one clock. |
| Matched workload | Within verified-paid visits, compare the assisted condition with its baseline for the same case and the same other two conditions. Average the differences within each source history, then weight each contributing history equally. When each represented diagnosis stratum has at least two contributing histories, the report adds a 95% interval from resampling histories within strata. |
| Encounter completion | For each whole-visit configuration, divide visits that pass the workflow checks and have a verified signed order, locked note, and matching medication payment in OpenHIS by all assigned visits. The denominator includes unpaid, unfinished, and undispatched assignments. |

The report derives these measures from the run traces and the OpenHIS audit. [Per-encounter measures](../simulator/sandbox/experiments/linked/scenario_design.py) · [Activity weights](../simulator/sandbox/experiments/linked/clinical.py) · [Matched workload calculation](../simulator/results/summarize_paid_runs.py)

### Score clinical content for your cases

Before running, identify the required facts, acceptable values, and source for each case. Store the references in `evaluation` for use with the saved artifacts. Apply the same criteria to every condition being compared. [Case and evaluation fields](../data/README.md#runtime-case-json)

| Measure | Scoring procedure |
| --- | --- |
| History coverage and contradictions | Evaluate the physician's history at first candidate submission in all three conditions. Divide correctly captured required facts by assessable required facts. Divide contradictory assertions by assessable assertions. Score the original AI report separately in A2 and A3. |
| Note quality | Score the first full draft and the physician-signed note separately against the accessible case facts, actual dialogue, observed findings and signed prescription. Record contradictory, unsupported and indeterminate assertions separately. |
| Prescription content | Apply the frozen medication and case criteria to the first submitted candidate. Divide satisfied criteria by assessable criteria and report coverage. Keep the final order and all revisions available for comparison. |

These content measures require an assessment of the artifacts using the reference you supply. `handoff.run report` generates the operational measures above.

## Generate an outpatient comparison report

From the simulator directory, run the commands below for a completed outpatient comparison batch. `RUN` points to the batch's `run.local.json`. Keep the OpenHIS instance available for the state read-back.

```sh
.venv/bin/python -m handoff.run --config "$RUN" audit --observe-native
.venv/bin/python -m handoff.run --config "$RUN" report
```

The runner writes `reader_results/REPORT.md` and `reader_results/summary.json` in the run configuration directory. [Report implementation](../simulator/handoff/reader_report.py) · [Run configuration](../simulator/README.md#run-the-comparison)
