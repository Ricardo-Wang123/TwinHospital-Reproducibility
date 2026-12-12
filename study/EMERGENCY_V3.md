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

On main, run `uv sync --frozen` from the repository root. Use `uv run twinhospital-inputs` to pack and configure inputs, then `uv run twinhospital-run --config RUN` for the batch commands. Registered batches use the layout and commands at their release or amendment tags. [Experiment commands](../docs/simulator.md#run-an-experiment)

Each partition has its own runner and native OpenHIS database, backend and gateway. Its model route uses one locally served replica and the approved data policy for that endpoint. A case stays in one partition with all 27 conditions. Intake reports and recovery lineage stay with that case. The scheduler may activate prepared partitions in stages.

For a multi-endpoint run, prepare a single native chain plan before dispatch. The runtime checks the partition, case set, endpoint and data-policy provenance and writes the plan hash into each batch specification. On main, supply the same file to `uv run twinhospital-run --config RUN report --merge … --partition-plan PLAN` and `uv run python -m twinhospital.handoff.timeline --final-batches … --partition-plan PLAN`. A complete multi-part report requires one tip per partition. Code, models, generation settings, catalogue and references must match across parts.

Report the number of planned assignments, terminal outcomes, successful closures, and source-eligible clinical comparisons. Medication names and `catalogue-ingredients-v2` are separate concordance measures, each with its numerator and denominator. Active-ingredient scoring groups products across routes and forms. Clinical appropriateness and disputed groupings require blinded review. Report the note verifier's unresolved items separately. Calibrate physician time on the available final A1–B1–C1 encounters and report the actual number used.

The private run receipt records the release and archive digests, the prospective plan digest, the native instances, endpoints, data-policy hashes, phase start times and observed dispatch. Recovery uses the same frozen release and reruns only assignments without a final result. The one exception is the registered continuation-lock amendment ([Technical losses](#technical-losses-and-the-lock-rerun)). It runs from its own installed release after `native_partition register-amendment` ([code amendments](../docs/simulator.md#recover-an-interrupted-comparison)).

Before starting any part of the paper comparison, run `python -m sandbox.experiments.linked.native_partition register-study --plan PLAN` from the installed release's simulator directory. The module path above belongs to `acl-software-20261210-ed100-v3-srv03` (`6a92a3c`). On main the module is `twinhospital.linked.native_partition`. Registration records the project's study intent locally on the authorized server. It checks the release and preparation receipts, all 100 distinct patients across the 12 native partitions, the four local provider routes, their data policies and both evaluation references. The declaration and its digest are stored alongside the plan. The first batch and its interrupted-assignment recoveries carry the same registration digest. The scored report checks both reference digests.

For these registered batches, `formal_experiment` and `linked_acceptance.counts_as_formal_experiment` identify participation in this prospectively frozen workflow comparison. Engineering pilots and fictional rehearsals retain their original status. Native readback measures workflow execution. Assessment of clinical appropriateness requires separate blinded review.

## Analysis plan

**Status (2026-12-10): confirmed.** The author decided every item ([Decisions](#decisions)).

- **History:** the first version was hashed before any outcome of the study was computed: `study/ANALYSIS_PLAN.md` at commit `a82cd1d`, SHA-256 `45f8c55fee8c5f6623aa6c6d7e1c8abbd27dbf040cfb5bc469b5950e84ea73c0`, 14:38:25 UTC. Two [interim looks](#interim-looks) followed, and a third after the plan was confirmed. [Changes after the interim looks](#changes-after-the-interim-looks) lists every later change and its reason.
- **Confirmation:** once the plan is final, the confirming commit and the SHA-256 of this file are recorded in the study's private records on the server. Only then does the registered `report` run.
- **Hypotheses:** they come from the laptop `emergency-v2` discovery pilot, whose estimates are not evidence for the paper. Drafting from the transcript (B3) raised S/O support. The sign of the recall contrast for AI-first prescribing (C2) depended on the scoring level. Intake reports (A2, A3) lengthened the interview without a clear change in diagnosis agreement.

### Factor letters

This plan, the paper and the study's flowchart letter the factors in visit order. The code, configurations, traces, reports, registered records and the plan hashed at `a82cd1d` keep the code letters. Levels keep their numbers; only the letter of documentation and prescribing changes.

| Factor | This plan | Code and records | AI tool |
| --- | --- | --- | --- |
| Consultation | A1–A3 | A1–A3 | `preconsult_ai` |
| Documentation | B1–B3 | C1–C3 | `scribe` |
| Prescribing | C1–C3 | B1–B3 | `rx_ai` |

A workflow written A2–B3–C1 in the code is A2–B1–C3 here. The all-baseline workflow A1–B1–C1 is the same in both.

### Study

| Item | Value |
| --- | --- |
| Design | `emergency-v3`: 100 MIMIC-IV ED cases (5 groups × 20) × 27 workflows (consultation A × documentation B × prescribing C, 3 levels each) = 2,700 assignments |
| Release | `6a92a3c` (tag `acl-software-20261210-ed100-v3-srv03`) |
| Amendment | `continuation_lock_release_v2`: release `eec6dbb` (tag `acl-software-20261210-ed100-v3-srv03-amend2`), declared on the server at 15:36:58 UTC ([lock rerun](#technical-losses-and-the-lock-rerun)). It replaces `continuation_lock_release_v1` (release `4cd5105`, tag `acl-software-20261210-ed100-v3-srv03-amend1`), declared on the server at 15:16:03 UTC and never run. |
| Registration | 2026-12-10 13:24:15 UTC; plan SHA-256 `b1d1fa15febd57898c93a01476a59d6382278fd3a59bd301ffbf5379c9925723` |
| References | Source ED record, SHA-256 `8624eed9…`: diagnosis and disposition. Blinded clinician medication form, SHA-256 `4d71dbf7…`: medications. |
| Model | Qwen3.8-27B-FP8 on local vLLM, for every role and tool |

### Estimand and estimator

All contrasts use the estimator the registered report implements (`ed_metrics.medication_name_paired_contrasts`, `summarize_paid_runs.matched_effort_interval`).

- **Matched block:** one case and fixed levels of the other two factors. A contrast compares two levels of one factor within each block.
- **Estimate:** average the block differences within each case, then average over cases with equal weight.
- **Interval:** percentile bootstrap with 10,000 resamples, seed 20261107, resampling cases within disease group.
- **Primary contrasts:** each assisted level against the unassisted baseline: A2 − A1, A3 − A1, B2 − B1, B3 − B1, C2 − C1 and C3 − C1. The level 2 − level 3 contrasts are secondary.

### Primary outcomes

One outcome per factor, so six primary contrasts.

| Factor | Primary outcome | Computed by |
| --- | --- | --- |
| A Consultation | Diagnosis group agreement: the physician's primary diagnosis falls in the study group of the source ED diagnosis | Registered report, `initial_diagnosis_group_match` |
| B Documentation | S/O support rate of the signed note: the share of its Subjective and Objective statements that the note verifier finds supported by evidence visible when they were written. The denominator is every S and O statement, including those the verifier cannot resolve. | `note_verifier.py` (commits `e2d7934` and `3634725`), signed version, paired with the same estimator |
| C Prescribing | Primary-problem medication recall against the clinician reference, at the ingredient level (`catalogue-ingredients-v2`): the share of reference ingredients for the primary problem that the physician signed for it | Registered report, `primary_ingredient_recall` |

- **Multiplicity:** the six primary contrasts form one family.
  - Each is reported with its 95% interval and a Bonferroni-adjusted 99.17% interval, both taken from the same bootstrap draws. The registered report gives the 95% intervals of A and C. The post-run analysis repeats the draws with the registered seed for the adjusted intervals and for B.
  - A primary effect counts as supported when its adjusted interval excludes zero.
  - Secondary and sensitivity results are reported with 95% intervals as exploratory, without adjustment.
- **Reading C with precision:** recall rewards signing more drugs. C2 or C3 counts as improving prescribing only if its recall gain comes without a loss in primary-problem precision, judged by whether the 95% interval of the precision contrast lies wholly below zero.

### Secondary outcomes

| Factor | Outcome | Source |
| --- | --- | --- |
| A | Exact diagnosis code agreement; patient reply turns; physician actions | Registered report |
| B | Contradiction-flag rate; draft confirmed unchanged; revision count | Note verifier; registered report |
| B | Physician documentation time, with and without dictation. It comes from the timeline v1.2 reconstruction, calibrated on the study's own A1–B1–C1 encounters. v1.2 predates four emergency-v3 input keys, reports them as unclassified and reads them as chart text: `output_limits` and `catalogue_page_feedback` hold no readable text, `scenario_design` holds the design name, the same in every arm, and `primary_binding_confirmation` holds the binding the physician confirms. The analysis runs v1.2 from `50ed1af`. Timeline v1.3, on main after the cleanup, classifies these keys. | `handoff/timeline.py --calibrate` |
| C | Primary-problem precision, exact match and additional names, at both scoring levels; all-signed agreement; pharmacy returns | Registered report |
| C | The same measures conditioned on a correct diagnosis. The diagnosis is recorded before prescribing, so C cannot change it. | Registered report, `*_given_correct_diagnosis` |
| All | Not-admitted rate; verified closure | Registered report |

### Technical losses and the lock rerun

- The registered release ends some attempts as final technical failures. One cause was a fault in the harness: a forked helper could keep the continuation lock of a finished encounter, and an attempt refused by that lock ended as a technical failure.
- **Lock rerun:** by the author's decision, the declared amendment `continuation_lock_release_v2` reruns each assignment with such an attempt once more. The rerun is a new isolated encounter on the same OpenHIS instance, model replica and data policy, run from the amendment release. Every other final result stays final.
  - The rule selects an attempt that ended with the refusal: a `failed` attempt whose failure reason, in its record or saved run, is the refusal, or a dispatch that the runner recorded as a `driver_error` with that failure reason before the attempt saved a run. It reads only the status and the failure message, never an outcome or an arm.
  - The first declaration, `continuation_lock_release_v1`, selected only `failed` attempts and missed the refusals recorded as driver errors. A check of its rule against the recorded attempts found the gap before it ran. It stays in the record and never runs.
- **Reporting:**
  - Report planned, final, completed with verified closure, technical failure and scoreable counts for every arm.
  - Report losses and reruns by cause and by arm.
- **Primary analysis:** the complete set, with the reruns in place of the lock refusals. It uses every matched block in which both arms have a value, as the registered estimator does. Missing blocks are counted per contrast.
- **Sensitivity:** the study as registered, with the lock refusals as final technical failures; and the cases that completed all 27 workflows.
- **Imbalance:** if losses differ between the two arms of a primary contrast by more than 2 percentage points, say so beside that result.

### Sensitivity analyses

1. **A:**
   - group agreement that counts the reference group anywhere among the recorded problems;
   - group agreement with the reference labels that a clinician blind to arm corrects ([change 2](#changes-after-the-interim-looks));
   - how the misses distribute over cases.
2. **B:**
   - the support rate after removing statements that copy a visible evidence sentence verbatim, ignoring case and spacing;
   - the support rate over resolved statements only, reported beside the unresolved share by arm;
   - the support among unresolved statements, estimated from a random sample that a clinician blind to arm reviews.
3. **C:** the name level: exact catalogue names, `primary_recall` and `primary_precision`.
4. **All primaries:**
   - disease groups weighted equally;
   - the study as registered, and complete cases only, as above.
5. **Physician time:** central parameters instead of the fitted ones.

**Exploratory, C:** by C arm, the share of runs that sign a basal or prandial insulin analogue for a hyperglycemia primary problem.

### Replicate runs

An exploratory addition, made after the third interim look ([change 6](#changes-after-the-interim-looks)). The replicates never enter the primary, secondary or sensitivity analyses, where each case keeps one result per workflow.

- **Purpose:** measure how much two runs of the same case and workflow differ, so that each factor's effect is read beside run-to-run variation. The model samples at temperature 0.2 with no fixed seed.
- **Runs:** each case's A1–B1–C1 workflow runs twice more, in two batches of new isolated encounters. Each batch is a comparison configuration that carries a plan `twinhospital.same-assignment-rerun/1`, attached after `configure` as `plan-recovery` attaches its plans. The release's `configure` accepts a plan only with `--mode repeat`, which refuses name-based runs. Each plan row names the trace of the case's final A1–B1–C1 run in the complete set. A case without that trace is left out and reported. If a later recovery supersedes a named trace, the row's replicates stay and pair with the case's final run.
- **Setup:** the study's frozen inputs, model services, generation settings, data policies and OpenHIS deployment, each case on its partition's model replica. The batches run from the amendment release `eec6dbb`, whose encounter code is the registered release's. They start once the lock reruns are audited and every assignment of the complete set has a final result. The two merged reports may run at the same time, because the replicates read neither.
- **Losses:** a technical failure gets the usual fresh retry. No run is repeated or dropped for its outcome. Losses are reported.
- **Outcomes:** a pair of runs is compared on whether the primary diagnosis code, agreement with the reference diagnosis group, the set of ingredients signed for the primary problem and the disposition differ, and on the absolute difference in primary-problem ingredient recall and in the S/O support rate.
- **Pairs:**
  - replicate pairs: any two of a case's three A1–B1–C1 runs, its final run and the two replicates;
  - single-factor pairs: two factorial runs of a case that differ in one factor only, by factor;
  - natural replicates: two factorial runs of a case that share every factor acting before the outcome is recorded. The diagnosis is recorded after A and before B and C; the S and O sections after A and B and before C.
- **Estimate:** average a case's pair differences, then average over cases with equal weight. The interval is the estimator's bootstrap ([Estimand and estimator](#estimand-and-estimator)).
- **Reading:** descriptive. A factor whose pairs differ about as much as replicate pairs changes that outcome no more than a rerun does.
- **Code:** `handoff/post_run_analysis.py replicates`.

### What the results do not establish

- **Clinical correctness and safety:** these need blinded clinician review. That review covers a sample of flagged and unflagged note statements, the ingredient grouping boundaries, and the Assessment reasoning, which the verifier leaves unresolved.
- **Real physician time:** time comes from human-speed parameters.
- **Other models:** one base model plays every role.
- **Medication appropriateness:** the clinician medication form is one clinician's answer per case, so agreement with it measures concordance, not appropriateness.
- **Medication scope:** the order prompt asks for medications for this ED visit without separating ED treatment from an inpatient regimen. Part of a C disagreement can come from that scope rather than from the choice of drug.

### Interim looks

The plan was hashed before the first look and confirmed before the third. Their results are not study results; their data enter the final analysis only as part of the complete set. All three were made at the author's request: the first two by the session operating the study, the third by the session that owns the plan.

1. **About 14:40 UTC.** It computed the registered primary contrasts with the registered report code on the 669 assignments then complete, from about 30 cases in two disease groups. Under the author's permission, it read the records behind the contradicted note statements, the diagnosis mismatches and the insulin choices.
2. **Reported at about 15:20 UTC.** It cross-checked the verifier, before the rule corrections of change 1, against key-fact checklists drafted from MIMIC-Note-Extract, used without review, on the 1,120 assignments then complete, from 46 cases in three disease groups. With those rules it computed by arm, and as documentation (B) contrasts with the plan's estimator, the S/O support rate after reclassifying the contradictions that restate their own evidence or that a checklist fact covers. It also computed the unresolved share and the checklist coverage by arm.
3. **About 16:35 UTC, after confirmation.** On the 1,897 assignments then complete, from 78 cases in all five groups, it ran the confirmed plan's analysis (`handoff/post_run_analysis.py` at `50ed1af`, with the corrected verifier rules). Its A and C contrasts equalled the registered report's. It also described how each case's runs vary across the 27 workflows, and read the runs of two cases. The plan did not change after it.

The session that corrected the verifier rules saw the results of the first two looks. The author adopted the corrected rules before any arm-level result under them existed; the third look computed them by arm for the first time. The choice therefore rests on rule correctness and the planned clinician sample, not on effect size.

### Changes after the interim looks

1. **B, verifier rules** (commits `e2d7934` and `3634725`, [NOTE_VERIFIER.md](NOTE_VERIFIER.md#offline-scoring-policy)).
   - The looks found that the verifier labelled restatements of visible evidence as contradictions, in shares that differ by documentation arm.
   - Four rules changed. Each change corrects a rule against what it is meant to decide and is tested only on fictional fixtures; none was tuned on study results.
     - A negation does not reach an asserted finding later in an examination list, in a note statement or in a checklist fact.
     - A family-history statement that names no relative is not held to an experiencer.
     - A "No Known Allergies" row is an allergy status, not an allergen.
     - A result row named by one or two letters is not read as a test name.
   - The reviewed key-fact list now keeps each fact's polarity and subject, which the checklist rules read.
   - Decided: the corrected rules score B.
2. **A, reference and scoring checks.** The interim misses clustered in a few cases, where the primary diagnosis was a defensible alternative or the source label disagreed with the chart. Adopted as sensitivity analyses; the primary stays as registered.
   - Group agreement counts the reference group anywhere among the recorded problems.
   - Report how the misses distribute over cases.
   - A clinician blind to arm checks the reference label of each case where most workflows disagree with it.
3. **B, denominator.** The second look found that the share of statements the verifier leaves unresolved differs by arm. With every S and O statement in the denominator, B then partly measures how checkable a note is.
   - Decided: keep the registered denominator, every S and O statement, because a change now would be informed by the interim looks.
   - Two sensitivity analyses are added: the rate over resolved statements, beside the unresolved share by arm; and the support among unresolved statements, estimated from a random sample that a clinician blind to arm reviews.
4. **C, exploratory finding and limitation.** Adopted:
   - Report by C arm the share of runs that sign a basal or prandial insulin analogue for a hyperglycemia primary problem.
   - Report as a limitation that the order prompt asks for medications for this ED visit without separating ED treatment from an inpatient regimen. The prompt does not change in this study.
5. **Factor letters.** A labeling change: the plan letters the factors in visit order ([Factor letters](#factor-letters)). The analyses are the same.
6. **Replicate runs** ([Replicate runs](#replicate-runs)). The third look found that a case's runs differ about as often when only a factor acting after an outcome changes as when the factor before it changes. Two more runs of each case's A1–B1–C1 workflow measure that variation directly, prescribing included, which has no natural replicates. Adopted as an exploratory analysis; the registered analyses do not change. Before any replicate ran, the route changed from `--mode repeat` to a comparison configuration that carries the plan, because the release refuses repeat mode for name-based runs. The start also moved from after both reports to after the audited lock reruns, which the plans need.

### Decisions

| Decision | Choice | By, when |
| --- | --- | --- |
| Medication scoring level | Ingredient (`catalogue-ingredients-v2`) is primary; the name level is a sensitivity analysis. In the ED the physician chooses a drug, and salt, form and strength are pharmacy details. The grouping rule's boundaries get blinded review, reported beside the results. | Author, 2026-12-10 |
| Primary outcomes and multiplicity | One outcome per factor as above, with Bonferroni over the six primary contrasts | Author, 2026-12-10 |
| Continuation-lock losses | Rerun under `continuation_lock_release_v2`. The complete set is primary; the study as registered is a sensitivity analysis. | Author, 2026-12-10 about 14:33 UTC, before the interim looks. `continuation_lock_release_v1` declared on the server at 15:16:03 UTC and replaced before it ran by v2, declared at 15:36:58 UTC. |
| Verifier for B | The corrected rules of change 1 score B. | Author, 2026-12-10 about 15:33 UTC, before any arm-level result under the corrected rules; relayed by the operating session. |
| Denominator of B | Every S and O statement, as registered, with the two sensitivity analyses of change 3 | Author, 2026-12-10 about 15:33 UTC; relayed by the operating session |
| Factor letters | Visit order in study-facing text: A consultation, B documentation, C prescribing. Code and records keep their letters. | Author, 2026-12-10 about 15:33 UTC; relayed by the operating session |
| Additions after the interim looks | Changes 2 and 4 adopted | Author, 2026-12-10 about 15:49 UTC |
| Replicate runs | Each case's A1–B1–C1 workflow twice more, exploratory (change 6) | Author, 2026-12-10 about 17:07 UTC, after the third interim look and before any replicate ran |

## Post-confirmation rescoring

On 2026-12-11, `d4714ea` changed how the offline verifier handles restatements of visible findings. The [v3 results in Chinese](../docs/emergency-v3-case-and-verifier.zh-CN.md) report the signed notes rescored with that revision for documentation (study B, code C). This change concerns offline scoring only. The [confirmed plan](#analysis-plan) records the rules selected on 2026-12-10 (`e2d7934` and `3634725`). The [execution release and lock amendment](#study) identify the code that produced the encounters.
