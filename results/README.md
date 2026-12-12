# Outcome measures and reports

## Emergency department study

This guide uses the code and report letters **A consultation, B prescribing, C documentation**. The [study and paper](../study/EMERGENCY_V3.md#factor-letters) use B for documentation and C for prescribing. For example, dictation is C2 in a report and B2 in the paper.

| Outcome | Unit and denominator |
| --- | --- |
| Clinical closure | Assignments with a verified nonempty, pharmacy-approved final prescription and a locked note containing the physician's disposition, divided by all planned assignments. |
| Principal-condition regimen | Compare the distinct names on the final approved prescription with the documented names for the principal condition. Recall divides matched names by reference names. Precision divides matched names by signed names. Exact agreement requires equal sets under the frozen name-scoring rule. The name-based report gives exact agreement, the discrepancy category and the matched, missing and additional names. |
| Ingredient agreement | Name-based report. Score the same signed list after replacing each name with the active ingredients of its catalogue products. Another product of the same ingredient then matches, a combination product counts each of its ingredients, and products that share one ingredient count once. Alternatives (`a or b`) apply as at the name level. Recall, precision, exact agreement and the discrepancy category are defined as for names, over ingredients. |
| Disposition agreement | Matching physician decisions divided by closures with a paired reference. The ED-to-ward cohort provides admission positives only. |
| Consultation | Count actions per role and compare the recorded initial diagnosis group with the source diagnosis. |
| Pharmacy review | Count an explicit pharmacist return for each round requiring physician action. Monitoring advice on an approved prescription is retained with the review. Report technical verification blocks separately. Only the approved list reaches OpenHIS; returned versions and reviews stay in the trace. |
| Documentation | Compare the first complete draft with the confirmed S/O/A note. Check the system-written Plan against the approved order and disposition. |
| Encounter time | Report observed intervals from registration through consultation, first signature and approval to note lock. |
| Post-closure fulfilment (v4) | Verified completed dispensing divided by clinically verified closed assignments in each design and configured switch group. Disabled and unsuccessful encounters remain in that denominator. |

The closure denominator includes incomplete assignments. Historical agreement measures concordance with the recorded visit. Workload uses the selected attempt. Elapsed time uses the selected attempt's clock, preserved through continuation. The stage counts include verified prescription and note readbacks from partially completed visits.

With `--medication-names-only`, `uv run twinhospital-run --config RUN report` writes the name-based report (`src/twinhospital/handoff/medication_name_results.py`). It covers closure, name and ingredient agreement, the initial diagnosis group, disposition agreement, pharmacy returns, process counts, action counts, elapsed intervals from registration through consultation, first signature and approval to note lock, and document verification.

For a single batch with both references, keep the hospital running for the native audit. Set `RUN` to its configuration, `ED_COHORT` to the prepared cohort directory and `CLINICIAN_FORM` to the clinician form. For a registered comparison, follow the [v3](../docs/simulator.md#frozen-emergency-v3-server-run) or [v4](../docs/simulator.md#registered-emergency-v4-comparison) instructions for combining partitions.

```sh
uv run twinhospital-run --config "$RUN" audit --observe-native
uv run twinhospital-run --config "$RUN" report --reference "$ED_COHORT/reference.private.json" \
  --medication-reference "$CLINICIAN_FORM"
```

### Emergency-v3 runs

The report uses the SOAP decision order.

- The execution checks add the ten checks of `soap_visit.CHECKS` ([execution checks](../study/SOAP_WORKFLOW.md#execution-checks)). A run that fails one is `verification_failed`.
- The initial diagnosis comes from the `record_diagnosis` call. That call follows the reassessment release and precedes every prescribing call.
- The comparison of authored Plan fields is skipped (`note_comparisons` returns no checks). The draft leaves the Plan pending, and the system writes the Plan from the approved order and the disposition. Execution check 5 verifies it.
- With `--verify-document-facts`, the audit scores the S/O/A draft, the S/O/A note that the physician confirmed and the locked note. The Plan comparison of the locked note is a consistency check, not a writer measure. The report accepts the audit of the confirmed note only when its version and content hash match the confirmed note that the run saved. The batch summary pools the draft and the locked note; the confirmed-note scores appear only in the private assignment report.
- A run whose prescribing setting differs from the batch specification stops the report with an error.

Closure in `emergency-v3` also requires the separately locked disposition record (`encounter.record_disposition`) and the record check of the locked note (`soap_visit.verified_closure`).

The `emergency_v3` block records the prescribing diagnosis setting, coherence, disposition, draft edits and diagnosis discrepancies. Group agreement spans ICD-9-CM and ICD-10-CM. Exact code agreement uses ICD-10-CM. Primary-problem medication agreement appears alongside the all-signed sensitivity analysis. The report gives within-case contrasts with stratified bootstrap intervals. For B and C it also conditions on correct diagnosis. The [offline verifier](../study/NOTE_VERIFIER.md) checks S/O statements against visible sources and compares the note with reviewed key facts.

### Emergency-v4 runs

The `emergency_v4` block uses the same workflow letters and paired comparisons. Seven clinical checks verify the citations, links and physician edits. Account verification and two-person dispensing are reported separately. [Checks and scope](../study/EMERGENCY_V4.md#execution-checks)

The v4 report verifies assisted intake receipts by hash and counts a shared receipt once per case. A cited note that passes trace and locked-readback checks is labelled `structurally_verified`, with clinical support marked `not_scored`. The unchanged-draft indicator compares the typed items, including their citations, and the rendered text.

The separate [v4 field review](../src/twinhospital/linked/v4_field_audit.py) runs at report time. It compares each nonempty measurement in the locked vital signs and results with directly cited structured records visible at final physician review. A match needs a label (full or suffix), unit and value from one record. Equivalent decimal spellings agree. Unit conversions, aliases and indirect sources can require review. Other flags cover an empty vital signs section with visible measurements, a result without a value or finding, and explicit English reports or denials inconsistent with the history item's type.

`cited_field_review` reports notes reviewed, notes with at least one flag, measurement items and flag counts by reason. An item gets at most one measurement flag. Each flag identifies an item or heading in the private report. These counts screen for review. They do not measure clinical correctness, completeness, timing or entailment, and do not affect the run outcome or the registered v3 scores.

Timeline v1.4 reads each typed note by its items and replays the physician's edits against the displayed version. The action records the number of requested edits and displayed citations. Citation inspection and deletion have no separately calibrated time cost. The evidence and review tables are additional views of the same clinical inputs. The emergency-v4 outcome analysis is pending. [V4 trace fields](../study/EMERGENCY_V4.md)

The separate `fulfilment` table gives counts, completed share, failure reasons and the number of results taken in-run, after the fact or absent in an older record. The per-assignment report names the source. A verified backfill counts under the original switch setting. The 27 clinical workflow contrasts end at note lock.

Within completed dispensing, the table counts verified accounts, failed account checks (including missing evidence) and absent check results separately. `verified_account_share_among_completed` divides the first count by completed dispensing and is undefined when none completed. Each assignment's `write_account_details` distinguishes authenticated sessions from exposed authorship and dispensing fields. An account check can fail even if all dispensed lines agree.

### Shared report measures

**Ingredient agreement.** The name-based report scores the same approved lists by literal catalogue name and active ingredient. The source and clinician references use the same catalogue. The identity rule is `catalogue-ingredients-v2`.

- A declared `ingredient` field supplies the ingredients, split at `+`. A name-only entry first uses the existing whole-product mappings, including known brands and combinations. The fallback removes bracketed annotations, recognized strengths, presentation words and trailing drug salts. It keeps mineral salts distinct and retains numbers in drug names such as B-12 and D3. If stripping leaves nothing, the entry keeps its earlier name identity.
- A combination contributes each component, once per prescription. The fallback recognizes combination separators including slashes, conjunctions and hyphens between words. This is a catalogue name rule. Unlisted brands can remain separate, and unfamiliar hyphenated names can split. Dose, release type, formulation and route fall outside the ingredient comparison.
- `scored` counts prescriptions with a medication reference. `eligible_prescriptions` counts those whose reference names are all in the catalogue. Exact agreement and category rates divide by eligible prescriptions. Mean recall omits empty references, and mean precision omits empty signed lists.
- Rows in `assignments.private.json` hold `ingredient_comparison` for all signed names. In both SOAP designs they also hold `primary_problem_ingredient_comparison`.
- In `summary.json`, `medication_ingredient_agreement.identity` gives the rule, catalogue-name count, declared-name count, distinct ingredient-set count and distinct individual-ingredient count. `ingredient.overall` and `ingredient.by_prescribing` give agreement and matched, missing and additional totals.
- The design-specific block (`emergency_v3` or `emergency_v4`) includes `primary_problem_ingredient_agreement` and `all_signed_ingredient_agreement`. Its paired contrasts include ingredient metrics such as `primary_ingredient_exact_match`, with correct-diagnosis measures for factors B and C.
- Run `report` on a finished batch to compute these measures from saved lists. Give `--output` a fresh directory when rescoring a report written with an older identity rule.
- The separate `primary_ingredients` measure compares all signed ingredients with the primary-condition regimen in the source reference when the report runs without `--medication-reference`. It uses the original product-code ingredient mapping.

**Physician time.** The report charges the `DEFAULT_TIMING` constants. `src/twinhospital/handoff/timeline.py` rebuilds physician time offline from a batch's traces at measured human speeds and compares workflows within cases ([post-hoc timeline reconstruction](../study/SOAP_WORKFLOW.md#post-hoc-timeline-reconstruction)). Each timeline and paired contrast reports documentation time both with and without physician dictation. The baseline calibration uses the audit-log category without dictation. For a recovered comparison, pass the terminal batch directories with `--final-batches`. The report lists how many final assignments have a saved trace. For MIMIC runs its output is MIMIC-derived and stays in the authorized environment.

**Workflow halts and anomalies.** The batch's frozen halt policy decides what stops dispatch ([workflow halts](../docs/simulator.md#recover-an-interrupted-comparison)).
- `app_iii_workflow_halts` counts each dispatcher session's halt by category and disease group.
- Under `first_classified_terminal_anomaly_per_session` the first classified anomaly halts, so an encounter's own anomaly appears only as a halt.
- Under `encounter_anomalies_per_assignment_v1` only a model service interruption, an OpenHIS write or readback anomaly and the rate breaker (`encounter_anomaly_rate`) halt. A model call that returned an unusable response counts as a model output format anomaly (`model_output_length_limit`, `model_output_channel_invalid`), and its attempt stays a final failure.
- `app_iii_workflow_anomalies` counts the encounter anomalies that the dispatcher recorded without halting, by category and reason code. Each attempt counts once, and an anomaly that tripped the breaker counts too. A batch under the first-anomaly policy reports `not_recorded_by_policy`.

The final-attempt view follows the batch indexes in lineage order. A later indexed attempt replaces the earlier one even when the later attempt has no trace. Timeline coverage counts that assignment under `without_trace`.

**Interrupted comparisons.** A name-based report on a recovery batch covers the whole source comparison.
- Each planned assignment appears once. Its row comes from the last batch that ran it, and a recovered row records `recovered_in_batch` and its `source_status`.
- The denominator stays the source batch's planned assignments.
- Only assignments without a final result are rerun, so the source batch's completions and failures stay in the denominator unchanged. A technical failure gets one fresh retry across the whole chain.
- An attempt that failed only because another request had quarantined OpenHIS has no final result and is rerun. An OpenHIS reply with an HTTP error status is a technical failure.
- An amendment follows its [registered selection rule](../docs/simulator.md#code-amendments). `v4_result_fields_v1` preserves terminal outcomes. Report `v4_result_fields_supplement_v1` repeats separately and exclude them from the primary chain.
- Workflow halts are summed across batches. Each batch keeps its own dispatch counts under `by_batch`.
- Recorded anomalies are summed across the batches that recorded them. Each batch keeps its counts and halt policy under `by_batch`. When some batches ran under the first-anomaly policy, the status is `partially_recorded` and `batches_without_anomaly_recording` names them.
- `interruption_recovery` lists the batch chain and names any code amendment. [Recovery procedure](../docs/simulator.md#recover-an-interrupted-comparison)
- A merged report (`report --merge`) counts the assignments of all parts of one comparison. Its denominators are those of one batch with every part's cases. `merged_parts` lists the parts, and `interruption_recovery.parts` holds each part's chain.
- `app_iii_workflow_anomalies.by_batch` identifies each batch's part, recording policy, dispatcher session start and finish, workers and code-hash digest where recorded. The merged counts cover attempts from every batch with verified anomaly recording. A missing or incomplete log under the recording policy makes the pooled count unavailable.
- A chain whose batches differ in code, concurrency or anomaly recording has several measurement periods. Compare recorded anomalies within the periods that used the same policy. Batches without anomaly recording contribute closure outcomes and recorded halts. Do not divide pooled anomalies by all planned encounters: that rate would mix measurement periods and units.

## Frozen server comparison

This section describes the registered v3 analysis. For the separate v4 comparison see [Emergency-v4 runs](#emergency-v4-runs).

The report publishes the summary, assignment rows and halt records together. An interrupted update preserves the previous report. Current assignment rows with a trace include its run ID.

The analysis requires a selected trace and a note-scoring record for each completed assignment. Notes explicitly recorded as unsigned remain unscored. Several selections can share a note-score file. The replicate analysis checks that the factorial and repeat inputs identify distinct runs and batch tips.

The `emergency_v3` report block identifies the server design and uses the dual-reference ED measures. Each merged partition uses its declared endpoint and previously confirmed data policy. The summary records the verified plan hash. Keep the discovery pilot and server comparison in separate reports. [Protocol, measures and denominators](../study/EMERGENCY_V3.md)

## Document fact verification

For v4, see [structural verification and field review](#emergency-v4-runs). The following scoring rules apply to v3.

Configure the ED comparison with `--medication-names-only --verify-document-facts`. The run-time check then scores each document against the sources its writer could see. The private assignment report retains the source and content hashes, section counts and individual findings. The main counts distinguish **support** (supported checkable claims divided by checkable claims) from **coverage** (distinct supported source facts divided by eligible source facts). A zero denominator yields an undefined rate. The report accepts an assignment's stored audit when its policy is the current policy of the run-time check and its document versions and content hashes match the saved draft and the locked note. It uses the scores computed at run time. Planned assignments that did not reach the audit are counted as `not_audited`.

| Document | Reference and unit |
| --- | --- |
| A2/A3 intake report | Match each structured fact, including its identifier, topic, status and value, to the patient facts elicited during intake. Correctly recorded unknowns are counted separately. Check the rendered report, risk flags and unanswered questions. A2 and A3 share one frozen report per case. A1 has no separate report. The runtime report is rendered from the fact identifiers that the intake tool selects, so its support is complete by construction. Coverage and the rendering checks are the informative measures. |
| First complete SOAP note | Use only facts available to its writer. C2 receives physician dictation and the common clinical fields. C3 receives the dialogue, physician addendum and common clinical fields. |
| Signed SOAP note | Read the locked document from OpenHIS and score its Subjective, Objective and Assessment sections against the treating physician’s available sources. Preserve both version-specific denominators. |
| Plan | Compare the system-written Plan with the approved order and the signed disposition from the same encounter. |

For each SOAP section, the run-time check indexes up to 12 unique source statements of at most 320 characters each. A checkable line cites a source identifier and its text in the appropriate section. A recorded measurement may omit its time qualifier. A stated time, value and unit must match the source. Repeating a citation earns no additional credit, including an Objective fact cited with and without its recording time. Untagged narrative and malformed identifiers are counted as unscored lines. Assessment support measures faithful reporting of the physician’s recorded diagnosis and certainty. A low coverage score warrants inspection of the narrative before attributing a clinical omission. [Run-time check](../src/twinhospital/linked/document_fact_verification.py)

The study does not compare documentation conditions on this coverage. Sources past the 12-statement index, such as later reassessment results, cannot be cited, and only the instruction asks writers to cite source identifiers. The offline note verifier scores the itemized S and O statements. The study uses all non-placeholder S/O statements as its primary denominator, including unresolved and uncheckable statements ([note verification](../study/NOTE_VERIFIER.md)).
