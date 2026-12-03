# Prescribing agreement

Each verified assignment contributes the drug names read back from its physician-signed OpenHIS order. The evaluator converts the signed and reference names to lowercase and counts each distinct name once. OpenHIS receipts retain the original spelling and product ID. Let **S** be the resulting signed set.

For the historical comparison, **R** is the set of recorded MIMIC names. A physician reference can allow multiple sets. Each `and` clause contributes one required drug, and adjacent alternatives joined by `or` form a single clause. For example, `a or b and c` permits exactly {a, c} and {b, c}. Signing both alternatives adds one drug. For partial agreement, **R** is the permitted set with the fewest missing plus extra names. Ties favor more matched names and then lexical order. The private report includes the original choice groups and the particular set used for each comparison.

| Measure | Definition |
| --- | --- |
| Reference-name recall | Number of names in both sets divided by the size of R, for nonempty R |
| Exact-set agreement | 1 if S equals R, otherwise 0 |
| Signed-name precision | Number of names in both sets divided by the size of S |
| Four discrepancy categories | Exact, omissions only, additions only, or both. An omission is a name in R absent from S. An addition is a name in S absent from R. |

Each workflow's agreement measures are averaged over patients with a verified signed prescription and an evaluable reference, with one observation per patient. Catalogue coverage is computed for the supplied reference. A physician's explicit decision to prescribe no drug makes any issued drug an addition. Insufficient evidence is reported as a separate case count and excluded from reference-based comparisons. All 18 paired workflow contrasts use 2,000 disease-stratified patient bootstrap draws. A partial dataset reports planned and verified assignments and the number of scored patients in each workflow. The single-round design estimates agreement at the fixed seed. Across-seed repeatability is available only for archived three-seed plans.

The historical report and the primary physician report have independent reference digests and output directories. For an unchanged set of completed runs, both reports carry the same signed-readback digest. The scorer reads persisted encounters and verifies native receipts without calling a model or writing a new order. [Scorer](../simulator/handoff/rx_scores.py) · [Run instructions](../simulator/README.md)
