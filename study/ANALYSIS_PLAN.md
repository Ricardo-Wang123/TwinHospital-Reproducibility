# Analysis plan: ED-100 server study `ed100_v3_srv03`

**Status (2026-12-10): partly confirmed.** The author chose the scoring level and the primary outcomes ([Decisions](#decisions)); the handling of continuation-lock losses is pending. This plan was written while the study ran, before anyone computed an outcome measure of it. Once it is final, the confirming commit and its SHA-256 are recorded in the study's private records on the server, and only then does the registered `report` run. The hypotheses come from the laptop `emergency-v2` discovery pilot ([pilot results](#what-the-pilot-suggests)); this study tests them.

## Study

| Item | Value |
| --- | --- |
| Design | `emergency-v3`: 100 MIMIC-IV ED cases (5 groups × 20) × 27 workflows (consultation A × prescribing B × documentation C, 3 levels each) = 2,700 assignments |
| Release | `6a92a3c` (tag `acl-software-20261210-ed100-v3-srv03`) |
| Registration | 2026-12-10 13:24:15 UTC; plan SHA-256 `b1d1fa15febd57898c93a01476a59d6382278fd3a59bd301ffbf5379c9925723` |
| References | Source ED record, SHA-256 `8624eed9…`: diagnosis and disposition. Blinded clinician medication form, SHA-256 `4d71dbf7…`: medications. |
| Model | Qwen3.8-27B-FP8 on local vLLM, for every role and tool |

## Estimand and estimator

All contrasts use the estimator the registered report implements (`ed_metrics.medication_name_paired_contrasts`, `summarize_paid_runs.matched_effort_interval`).

- **Matched block:** one case and fixed levels of the other two factors. A contrast compares two levels of one factor within each block.
- **Estimate:** average the block differences within each case, then average over cases with equal weight.
- **Interval:** percentile bootstrap with 10,000 resamples, seed 20261107, resampling cases within disease group.
- **Primary contrasts:** each assisted level against the unassisted baseline: A2 − A1, A3 − A1, B2 − B1, B3 − B1, C2 − C1 and C3 − C1. The level 2 − level 3 contrasts are secondary.

## Primary outcomes

One outcome per factor, so six primary contrasts.

| Factor | Primary outcome | Computed by |
| --- | --- | --- |
| A Consultation | Diagnosis group agreement: the physician's primary diagnosis falls in the study group of the source ED diagnosis | Registered report, `initial_diagnosis_group_match` |
| B Prescribing | Primary-problem medication recall against the clinician reference, at the ingredient level (`catalogue-ingredients-v2`): the share of reference ingredients for the primary problem that the physician signed for it | Registered report, `primary_ingredient_recall` |
| C Documentation | S/O support rate of the signed note: the share of its Subjective and Objective statements that verifier v3.1 finds supported by evidence visible when they were written. The denominator is every S and O statement, including those the verifier cannot resolve. | `note_verifier.py` v3.1 in the release, signed version, paired with the same estimator |

- **Multiplicity:** the six primary contrasts form one family.
  - Each is reported with its 95% interval and a Bonferroni-adjusted 99.17% interval, both taken from the same bootstrap draws.
  - A primary effect counts as supported when its adjusted interval excludes zero.
  - Secondary and sensitivity results are reported with 95% intervals as exploratory, without adjustment.
- **Reading B with precision:** recall rewards signing more drugs. B2 or B3 counts as improving prescribing only if its recall gain comes without a loss in primary-problem precision, judged by whether the 95% interval of the precision contrast lies wholly below zero.

## Secondary outcomes

| Factor | Outcome | Source |
| --- | --- | --- |
| A | Exact diagnosis code agreement; patient reply turns; physician actions | Registered report |
| B | Primary-problem precision, exact match and additional names, at both scoring levels; all-signed agreement; pharmacy returns | Registered report |
| B | The same measures conditioned on a correct diagnosis. The diagnosis is recorded before prescribing, so B cannot change it. | Registered report, `*_given_correct_diagnosis` |
| C | Contradiction-flag rate; draft confirmed unchanged; revision count | Verifier v3.1; registered report |
| C | Physician documentation time, with and without dictation. It comes from the timeline v1.2 reconstruction, calibrated on the study's own A1–B1–C1 encounters. | `handoff/timeline.py --calibrate` |
| All | Not-admitted rate; verified closure | Registered report |

## Technical losses and missing data

- The frozen release ends some attempts as final technical failures, among them the continuation-journal lock race. These attempts are not rerun.
- **Reporting:**
  - Report planned, final, completed with verified closure, technical failure and scoreable counts for every arm.
  - Report losses by cause and by arm.
- **Primary analysis:** uses every matched block in which both arms have a value, as the registered estimator does. Missing blocks are counted per contrast.
- **Sensitivity:** repeat the primary contrasts on the cases that completed all 27 workflows.
- **Imbalance:** if losses differ between the two arms of a primary contrast by more than 2 percentage points, say so beside that result.

## Sensitivity analyses

1. **B:** the name level: exact catalogue names, `primary_recall` and `primary_precision`.
2. **C:** the support rate after removing statements that copy a visible evidence sentence verbatim, ignoring case and spacing.
3. **All primaries:**
   - disease groups weighted equally;
   - complete cases only, as above.
4. **Physician time:** central parameters instead of the fitted ones.

## What the results do not establish

- **Clinical correctness and safety:** these need blinded clinician review. That review covers a sample of flagged and unflagged note statements, the ingredient grouping boundaries, and the Assessment reasoning, which the verifier leaves unresolved.
- **Real physician time:** time comes from human-speed parameters.
- **Other models:** one base model plays every role.
- **Medication appropriateness:** the clinician medication form is one clinician's answer per case, so agreement with it measures concordance, not appropriateness.

## What the pilot suggests

The laptop pilot finished 1,865 of 2,700 assignments over 70 cases and ran under several code amendments. Its estimates are hypotheses, not evidence for the paper.
- **C:** C3 had higher S/O support than C1: +8.89 points, 95% CI 6.85 to 11.09.
- **B:** B2 − B1 recall was +4.97 points by name and −4.03 points by ingredient v2, so the sign depends on the scoring level.
- **A:** A2 and A3 increased patient replies by about 3 turns. Diagnosis group agreement changed by +1.4 and +0.8 points, and both intervals included zero.

## Decisions

| Decision | Choice | By, when |
| --- | --- | --- |
| Medication scoring level | Ingredient (`catalogue-ingredients-v2`) is primary; the name level is a sensitivity analysis. In the ED the physician chooses a drug, and salt, form and strength are pharmacy details. The grouping rule's boundaries get blinded review, reported beside the results. | Author, 2026-12-10 |
| Primary outcomes and multiplicity | One outcome per factor as above, with Bonferroni over the six primary contrasts | Author, 2026-12-10 |
| Continuation-lock losses | Pending | |
