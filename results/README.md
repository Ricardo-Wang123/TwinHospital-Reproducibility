# Medication selection and ED disposition agreement

Each verified assignment contributes the drug names read back from its physician-signed OpenHIS order. The evaluator converts the signed and reference names to lowercase and counts each distinct name once. OpenHIS receipts retain the original spelling and product ID. Let **S** be the resulting signed set.

Protocol v3 also records a binary ED disposition for each verified assignment. The evaluator compares the locked choice with the frozen MIMIC-IV-ED `edstays.disposition` label, independently of the medication reference. `summary.json` reports planned, registered and matched counts, agreement among registered choices, and a reference-by-registered count table overall and for each workflow. All 100 reference encounters ended in admission. Earlier protocols have no disposition score.

For the historical comparison, **R** is the set of recorded MIMIC names. A physician reference can allow multiple sets. Each `and` clause contributes one required drug, and adjacent alternatives joined by `or` form a single clause. For example, `a or b and c` permits exactly {a, c} and {b, c}. Signing both alternatives adds one drug. For partial agreement, **R** is the permitted set with the fewest missing plus extra names. Ties favor more matched names and then lexical order. The private report includes the original choice groups and the particular set used for each comparison.

| Measure | Definition |
| --- | --- |
| Reference-name recall | Number of names in both sets divided by the size of R, for nonempty R |
| Exact-set agreement | 1 if S equals R, otherwise 0 |
| Signed-name precision | Number of names in both sets divided by the size of S |
| Four discrepancy categories | Exact, omissions only, additions only, or both. An omission is a name in R absent from S. An addition is a name in S absent from R. |

Each workflow's agreement measures are averaged over patients with a verified signed prescription and an evaluable reference, with one observation per patient. Catalogue coverage is computed for the supplied reference. A physician's explicit decision to prescribe no drug makes any issued drug an addition. Insufficient evidence is reported as a separate case count and excluded from reference-based comparisons. All 18 paired workflow contrasts use 2,000 disease-stratified patient bootstrap draws. A partial dataset reports planned and verified assignments and the number of scored patients in each workflow. The single-round design estimates agreement at the fixed seed. Across-seed repeatability is available only for archived three-seed plans.

The historical report and the primary physician report have independent reference digests and output directories. For an unchanged set of completed runs, both reports carry the same signed-readback digest. The scorer reads persisted encounters and verifies native receipts without calling a model or writing a new order. [Scorer](../simulator/handoff/rx_scores.py) · [Run instructions](../simulator/README.md)

## Workflow activity and elapsed time

Protocol v3 reports 14 descriptive measures for verified encounters, including those without a medication reference. Each workflow reports the number of observations, mean, median and quartiles. Each physician utterance counts as one dialogue turn even if it contains several questions. A2 and A3 use the recorded report-read boundary to count subsequent turns. Timing intervals require two original, verified events on the same workflow clock. Archived v2 reports retain the 12 measures available through medication issuance.

| Measure | Observation |
| --- | --- |
| Physician turns before the first assessment | Physician dialogue turns through the first completed consultation assessment |
| Physician turns after reading the intake report | Physician turns after report reading through that assessment in A2 and A3 |
| Patient dialogue turns | Patient utterances recorded in the encounter transcript |
| Physician actions | Accepted physician actions, including the scripted opening |
| Targeted chart queries | Physician history lookup events carrying a search term |
| Physician catalogue searches | Physician medication-name search requests |
| Intake report read time | Elapsed time of the physician's A2 or A3 report-reading call |
| Cumulative model call time | Sum of the recorded durations of all role calls in the encounter |
| Registration to consultation | Verified registration to verified consultation start |
| Consultation to medication choice | Consultation start to the physician's final medication-name decision |
| Medication choice to verified issuance | Final decision to verified OpenHIS issuance |
| Registration through stage B | Verified registration to medication issuance readback (`registration_to_issue_seconds`) |
| Stage C | Medication issuance readback to disposition registration readback (`issue_to_disposition_seconds`) |
| End-to-end system time | Verified registration to disposition registration readback (`registration_to_disposition_seconds`) |

The elapsed times describe execution of the simulator and OpenHIS. A1 contributes no intake-report observations. Cumulative model time includes recorded unsuccessful model calls on the same assignment. Queue waiting contributes to elapsed encounter time once registration has occurred. On resumption the scorer can recover the original timestamp from the assignment checkpoint by matching the transaction, receipt and encounter clock. The summary reports timing coverage. An otherwise finished panel with missing required boundaries is marked `incomplete_timing`. Its affected assignments are listed in `timing_audit.private.json`; the persisted clinical choices remain available for scoring.
