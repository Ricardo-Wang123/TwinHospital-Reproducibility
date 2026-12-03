# Prescribing agreement and repeatability

Each verified assignment contributes the distinct, exactly spelled medication names returned from the physician-signed OpenHIS order. Let **R** denote the independent physician's reference set for the principal ED condition and **S** the agent's issued selection. The historical analysis substitutes the documented MIMIC set for **R** and labels the output separately.

| Measure | Definition |
| --- | --- |
| Reference-name recall | Number of names in both sets divided by the size of R, for nonempty R |
| Exact-set agreement | 1 if S equals R, otherwise 0 |
| Signed-name precision | Number of names in both sets divided by the size of S |
| Four discrepancy categories | Exact, omissions only, additions only, or both. An omission is a name in R absent from S. An addition is a name in S absent from R. |
| Repeat disagreement | Mean Jaccard distance across the three unordered pairs of repeated signed sets for one patient and workflow |
| All three identical | 1 if the three repeats issued exactly the same names, otherwise 0 |

Agreement measures are averaged across three repeats within each patient and then across patients. Catalogue coverage is computed for the supplied reference. A physician's explicit decision to prescribe no drug makes any issued drug an addition. Insufficient evidence is reported as a separate case count and excluded from reference-based comparisons. All 18 paired workflow contrasts use 2,000 disease-stratified bootstrap draws. A partial dataset reports planned, verified and complete-triplet counts.

The historical report and the primary physician report have independent reference digests and output directories. For an unchanged set of completed runs, both reports carry the same signed-readback digest. The scorer reads persisted encounters and verifies native receipts without calling a model or writing a new order. [Scorer](../simulator/handoff/rx_scores.py) · [Run instructions](../simulator/README.md)
