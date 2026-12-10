# Proposal: SOAP-ordered ED workflow (`emergency-v2`)

**Status:** plan agreed on 2026-12-08. The evaluation references, a clinician medication form and MIMIC-Note-Extract, were added the same day ([References](#references)), and the physician's chart lost the patient's own sentences ([Rules](#rules)). On 2026-12-09: step 2 (the decision chain in `soap_visit.py` and execution checks 1–6 and 8–11), the itemized S/O note format (`list[string]` per heading), the rule-based key-fact checklist drafter (`data/preparation/draft_key_facts.py`), step 3 (dual-reference `emergency-v2` report measures with primary-problem scoring, cross-system ICD group agreement and paired within-case contrasts), step 4 (`local_runtime: "vllm"` and `provider.vllm.example.json`) and step 7 (lightweight offline verifier v3 scorer `note_verifier.py` with 5-error synthetic injection harness) were built and tested with fictional fixtures ([Implementation order](#implementation-order)). The live vLLM probe, the 15-encounter local trial and formal runs follow. Line numbers refer to commit `3f1a2b3`; functions added since then are named without line numbers. A bare module name such as `clinical.py` is in `simulator/sandbox/experiments/linked/`. `emergency-v1` stays unchanged in the code; this design runs as a new design version. The study reports `emergency-v2` alone ([No comparison with `emergency-v1`](#no-comparison-with-emergency-v1)).

Companion proposal: [structured note verification](NOTE_VERIFIER.md).

## Why change the order

In `emergency-v1`, the Plan does not depend on the Assessment, and one documentation condition can change a clinical decision.

| Observation | Where |
| --- | --- |
| The prescribing context tells every prescriber to treat the assigned diagnosis, `ed_prescribing_target`. | `medication_names.py:191-194` |
| The prescribing AI receives the same context. The pharmacist's review input copies it, and its contract asks for review "for the assigned primary ED problem". | `medication_names.py:203-205`, `252-256`; `response_contracts.py:155-158` |
| The legacy structured-order path also substitutes the target for the physician's diagnoses. Name-based runs skip that path. | `clinical.py:1235-1242`, `3743-3745`, `2515` |
| The target is the source's first-ranked ED diagnosis, which is also the evaluation reference. | `data/preparation/freeze_single_prescription.py:67` |
| OpenHIS already stores the physician's diagnoses before any prescribing call. The note text is written only after the order is approved. | `clinical.py:2571`; `simulator/agents/coordinator.py:22-26` |
| In name-based mode, the physician decides the disposition after the first complete draft and receives that draft. In C2 and C3 the AI writes the draft. | `clinical.py:4956-4957`, `5091-5099` |
| Before the disposition, the physician reviews `ed_closing_reports`. The frozen cohort counts these as reports without provable availability before ED departure. | `clinical.py:5081-5089`; `data/preparation/freeze_single_prescription.py:88` |
| The note's Assessment is written after the order is signed, and the system carries the order block into the Plan. | `clinical.py:4981-4985` |

### The assigned diagnosis is the reference answer

In `emergency-v1`, the case carries a copy of the evaluator's diagnosis.
- **Freezing:** the source's first-ranked ED diagnosis (`ed_primary_icd`) is copied into the case as `ed_prescribing_target` (`data/preparation/freeze_single_prescription.py:62-69`).
- **Prescribing:** the physician, the prescribing AI and the pharmacist all receive it.
- **Evaluation:** the evaluator scores the physician's diagnosis against the same `ed_primary_icd` (`simulator/handoff/ed_metrics.py:69-74`), and the medication reference holds the names for that diagnosis.

The target has a purpose. The reference names belong to the source diagnosis, so comparing names is clean only when the prescriber treats that diagnosis. It has four costs.

1. **The Plan does not depend on the Assessment.** The note's Assessment states the physician's diagnosis, while the order treats the target, so a note can contradict itself.
2. **Upstream effects cannot reach the order.** Consultation (A) and documentation (C) can change the diagnosis, but prescribing receives the right diagnosis anyway. Their effect on prescribing outcomes is hidden.
3. **Name agreement overstates end-to-end performance.** It measures prescribing given the right diagnosis, and a real prescriber is not told the answer.
4. **Part of the reference enters role inputs.** The diagnosis measure is not affected, because it uses the assessment made before any prescribing call. The prescribing step, however, sees the answer to the diagnostic question.

A fictional example. A patient has fever and cough. The source diagnosis is pneumonia, and the reference names are antibiotics. The physician assesses a COPD exacerbation.
- **`emergency-v1`:** the prescribing step asks for names for pneumonia. The physician orders ceftriaxone and azithromycin, which agree with the reference, while the note's Assessment says COPD exacerbation.
- **`emergency-v2`:** the physician prescribes for the recorded COPD exacerbation, for example prednisone and albuterol. Name agreement is low. The evaluation counts the encounter as a wrong diagnosis, so it lowers end-to-end agreement but not the prescribing comparison ([Evaluation](#evaluation)).

By default, `emergency-v2` removes the target from every role input and keeps it for evaluation only. Name agreement then covers the whole chain, and the evaluation separates diagnostic error from prescribing error. A control setting restores the target on a subset of encounters and measures the value of being told the diagnosis ([Assigned-diagnosis control](#assigned-diagnosis-control)).

### No comparison with `emergency-v1`

The `emergency-v1` note does not follow SOAP. The order treats the assigned diagnosis, the Assessment is written after the order is signed, and the draft is in view when the disposition is decided. An `emergency-v1` run is therefore not a baseline for `emergency-v2`. The study reports `emergency-v2` alone, and its contrasts are between the 27 workflows within `emergency-v2`.

## Principles

1. **Record before orders.** As in a hospital information system, the physician records the diagnosis and confirms the S, O and A sections of the note before choosing any medication. The medications and the disposition are then decided together, and the Plan section is written from them.
2. **Commits.** The diagnosis, the confirmed S/O/A note and the signed plan are commits: versioned, structured records. Each signed plan line cites the evidence the prescriber saw; the diagnosis and the note carry no evidence IDs ([Commit records](#commit-records)). A step reads only commits made before it.
3. **Ownership.** The treating physician owns every commit. AI tools and the pharmacist propose or object; only the physician commits. In phase 2 each actor writes to OpenHIS under its own account; until then every write uses the `emergency-v1` accounts ([Hospital accounts](#hospital-accounts)).
4. **One pass.** Each encounter has one diagnosis and one confirmed S/O/A note. A pharmacist return leads to a new signature of the names and the disposition; the diagnosis and the note stay.
5. **Information parity.** An AI tool sees the same evidence as the physician at the same step. A factor contrast then does not mix in a difference in information. `emergency-v1` breaks parity in two places when `post_signature_review` is on. AI tool calls retrieve up to two admission histories of other MIMIC patients (`historical_examples`, `clinical.py:737-748`). The physician's `assess` call receives the option guide for the five study groups (`clinical_guidance`, `clinical.py:749-753`), which turns the assessment into a choice among the study's groups. `emergency-v2` gives no role retrieved histories and keeps the guide out of the assessment.
6. **Two release times.** Evidence is released at the same two points in every workflow: the first wave when the consultation opens, the reassessment wave after the consultation and before the diagnosis ([Release timing](#release-timing)). Reports without provable availability before ED departure are not shown.

## Visit sequence

Below, "assessment" means the A of SOAP. A1–A3, B1–B3 and C1–C3 are the experimental factors.

Decisions run through S/O → Assessment → Plan once. The S, O and A sections of the note are written and confirmed between the assessment and the Plan, so the prescriber reads them. Only steps 1–2, 4 and 5 differ between workflows, and the factors run in the order A → C → B.

```mermaid
flowchart TD
    reg["0 · Register patient and encounter"]
    intake["1 · AI intake, A2 and A3 only"]
    consult["2 · S/O: consultation and released results<br/>factor A: A1 · A2 · A3"]
    assess["3 · A: later results released; record the diagnosis, physician alone"]
    soa["4 · Write S, O and A; the physician confirms<br/>factor C: C1 · C2 · C3"]
    select["5 · P: select names for the recorded problems<br/>factor B: B1 · B2 · B3"]
    sign["6 · P: sign the names and whether to admit"]
    review["Pharmacist review against the record"]
    plan["7 · Before the patient leaves the ED: Plan from the order and disposition; signature and lock"]
    readback["8 · Read back the order, note and disposition"]
    leave["Patient leaves the ED, admitted or home; not simulated"]

    reg --> consult
    reg -.->|A2, A3| intake
    intake -->|report| consult
    consult --> assess --> soa --> select --> sign -->|submit| review
    review -->|return| sign
    review -->|approve| plan --> readback -.-> leave
```

| Step | SOAP | Action | Actor | Varies with | Recorded |
| --- | --- | --- | --- | --- | --- |
| 0 | | Register the patient and encounter. | System | — | OpenHIS patient and encounter |
| 1 | S | AI intake. | Intake tool and patient | A2 and A3 only | Intake report |
| 2 | S, O | Consultation: interview the patient; read the triage record, the opening summary and the results released before the decisions; query history. | Physician | A1: no report. A2: report before the interview. A3: report after the first targeted follow-up. | Dialogue, chart reads |
| 3 | O, A | Read the reassessment results, released now in every workflow. Record the diagnosis. Chart queries are allowed; patient questions are not. | Physician alone | — | OpenHIS diagnoses (`consultation.save`) |
| 4 | S, O, A | Write the S, O and A sections. The physician reviews and confirms them. | Physician or documentation tool | C1, C2, C3 | OpenHIS note version |
| 5 | P | Select medication names for the recorded problems. | Physician, with or without the prescribing tool | B1, B2, B3 | Proposals, advice |
| 6 | P | Sign the names and the admission decision, admit or not, together. The pharmacist reviews the names against the record. Returns go to the same physician. The patient is still in the ED: "admit" is the decision to admit, not the stay. | Physician, pharmacist | — | OpenHIS order and disposition record; pharmacist reviews in the trace (in OpenHIS in phase 2) |
| 7 | Record | Before the patient leaves the ED, the system writes the approved names and the disposition into the Plan. The system locks the note under the physician's account; the physician makes no further call. | System | — | OpenHIS locked note |
| 8 | | Read back the order, the note and the disposition. | System | — | Closure |

**S and O inside step 2.** The design does not separate S from O inside step 2. ED physicians see triage vital signs first, then alternate between questions and results. The boundary that matters is the diagnosis in step 3.

**Decisions, note and sources.** Every source case was admitted. The physician makes two decisions, whether to admit and which medications to give, and writes the ED note: S, O and A in step 4, the Plan in step 7. The discharge summary supplies the patient's presentation, released at the start. The note is verified against the released sources, and its S and O key facts are to come from MIMIC-Note-Extract. Clinicians answered the medication reference for each case's principal disease ([References](#references)). The ward stay is not simulated.

**No departure loop.** `emergency-v1` reviews `ed_closing_reports` before the disposition (`prepare_ed_closing_evidence`). This design drops that loop. The reports lack provable availability before ED departure, and every case in the cohort was admitted, so the disposition gains little from them.

### Rules

- **Hidden inputs.** No step sees retrieved histories of other patients, and step 3 does not see the study's option guide. Under the default setting, steps 5 and 6 do not see `ed_prescribing_target`; the target stays evaluator-only. The [assigned-diagnosis control](#assigned-diagnosis-control) is the only exception.
- **Patient story.** In `emergency-v1`, each present-illness sentence of the patient view is also a first-wave chart row of kind `ed_collateral_history` (`simulator/handoff/mimic_ed_note.py:192`), and the physician's referral-record query returns these rows (`clinical.py:1968-1972`). The physician can read the story without asking, which weakens the consultation contrast (A1–A3). `emergency-v2` leaves these rows out of the physician's and the tools' views (decided on 2026-12-08): every `ed_collateral_history` row that shares a source with a patient fact (`soap_visit.physician_chart`). The story then reaches the physician only through the patient or the intake report. The home-medication rows from which the patient's medication facts are built (`patient_medications.py`) stay in the chart.
- **Results shown.** In `ips_on_demand` cases, which include the ED-100 cohort and the fictional case, the opening view gives only the number of current observations and the names of the tests. The `emergency-v1` physician reads a value only through a `read_history` search with a term, and in the first fictional run of `emergency-v2` (2026-12-09) the physician read no result value. `emergency-v2` therefore loads the triage measurement panel (`current_encounter_measurements`) when the consultation opens. It shows the released ED results with their values (`ed_results`, read back with `history.query` from the chart imported at registration) in every later input of the physician, the documentation and prescribing tools and the pharmacist: the presentation block (`ed_workup` without the story rows, and `ed_diagnostic_reports`) from the consultation start, and the reassessment block (`ed_reassessment_workup`, `ed_reassessment_reports`) from its release. The presentation block also holds the home medication history, the triage reason and the repeat vital signs of `ed_workup`. Closing reports stay withheld, and neither the patient nor the intake tool receives the results. The writer's fact index lists them as Objective facts, and each row is an evidence source for the medication rationale.
- **Catalogue names.** A proposed or signed medication name that `available_medication_names` lacks is looked up in the catalogue. That list holds the names proposed earlier in the decision and the names that searches returned. An exact catalogue name is accepted at once, and the lookup records its catalogue entries. For any other name the call is superseded, and the prescriber chooses again from the entries returned for it. A name that was looked up before is an error. Searching first with `search_formulary` remains possible.
- **Prescriber inputs.** Steps 5 and 6 receive the recorded diagnoses, the confirmed S/O/A note and the chart. An error in the note that the physician did not correct can therefore reach the order. The design intends this, and the verifier traces it ([error provenance](NOTE_VERIFIER.md#error-provenance)).
- **Writer inputs.** In step 4, every writer receives the recorded diagnoses, and the A section restates them. Every writer reads the same chart as the C1 physician writer, also with `post_signature_review` on, where `emergency-v1` narrows an AI writer's chart to the demographics and the allergy record. C1–C3 differ in who drafts and in how S and O information reaches the drafter: the physician's own writing, physician dictation, or the full dialogue with a physician addendum.
- **Plan.** The Plan section comes from the approved order and the disposition. It is written after approval, because a pharmacist return can change the names. No factor varies it.
- **Fixed order after approval.** After approval the order is fixed: there is one prescribing decision per encounter, as in `emergency-v1`.

### Release timing

- **First wave.** The first ED results are released when the consultation opens, as in `emergency-v1`. In `emergency-v2` every later input of the physician, the documentation and prescribing tools and the pharmacist shows them with their values ([Rules](#rules)), and so does the reassessment wave once released.
- **Reassessment wave.** It is released after the consultation and before the diagnosis.
  - In `emergency-v1` it arrived with the prescribing decision (`prepare_ed_prescribing`, `clinical.py:3586-3595`). In the ED-100 cohort that decision coincides with ED departure in all 100 cases.
  - Released before the diagnosis, it gives the diagnosis, the note and the order the same evidence: what was known at departure. The factor A interview runs on the first wave.
- **No question after the release.** The patient's facts do not change during the visit, so a later question would reach the same facts.

### Implementation

`soap_visit.run_visit` runs steps 2–8 after registration and intake (`simulator/agents/coordinator.py`). `--scenario-design emergency-v2` requires `--medication-names-only`, and `--prescribing-diagnosis` sets the [prescribing setting](#assigned-diagnosis-control), default `own_assessment`. Name-only runs need `--his-interface native` or `fhir-r4`, because the WS/T 846.8 order message needs a dose. In `emergency-v2` the physician's system prompt also lists the actions `interview` and `record_diagnosis` (`response_contracts.DESIGN_ROLE_ACTIONS`), and the system prompts of the physician and the documentation tool give the S/O/A note order (`SOAP_NOTE_ORDER`, `agents/base_agent.py`); the `emergency-v1` prompts are unchanged. A role input that holds `ed_prescribing_target` stops the visit, unless it is a prescribing input under `assigned` (`soap_visit.finish_role_input`).

| Step | Code | Physician response |
| --- | --- | --- |
| 0 | `register()` imports the chart from `soap_visit.physician_chart`, without the rows that repeat a patient fact and without the closing sections. | — |
| 2 | `soap_visit.consult`, action `interview`. The consultation opens with the triage measurement panel and the presentation results (`soap_visit.release_results`). | `ask` with `recipient: patient`, `read_history` or `end_interview` |
| 3 | `_Execution.release_reassessment_wave` releases the reassessment reports and workup and adds them to `ed_results`, then the action `record_diagnosis`. `soap_visit.record_diagnosis` saves the diagnoses. The problems are the saved diagnoses that the hospital catalogue maps, numbered `p1`…`pn`, primary first; a save without readback stops the visit. | `read_history` or `assessment_complete` |
| 4 | `soap_visit.document_soa`. The writer returns `content.sections` (itemized `list[string]` per Subjective and Objective heading, prose for Assessment) with `content.source_sequences`, and its fact index lists the released results as Objective facts and the recorded problems as Assessment facts. Under C2 the writer sees the brief instead of the dialogue, and `content.source_sequences` may cite only the dialogue turns that the brief cites (`allowed_source_scope.source_sequences_inherited_from: clinical_brief`). The application renders the bulleted sections under fixed headings, the problem lines at the top of A and a pending Plan. | `finalize_note`: accept, or revise the sections |
| 5–6 | `medication_names.sign_and_review`. Each name cites a `problem_id` from `allowed_problem_ids`; under `assigned`, the only problem is `t1`, the assigned diagnosis. On approval, the disposition becomes its own locked record (`encounter.record_disposition`). A format correction keeps each name's `problem_id` and the signed disposition. A name that `available_medication_names` lacks is accepted if it is an exact catalogue name. Any other name is looked up once (`medication_names.lookup_page`), and the next input lists the returned entries with `catalogue_lookup`. Each lookup is recorded as `medication_names_looked_up`. | Names with `problem_id`, reason and evidence, and `disposition: {code: admit or discharge, reason}` |
| 7 | `soap_visit.lock_note`. The system writes the Plan as a new note version and attests the note under the doctor account. The attestation counts as documentation work. | None |
| 8 | `soap_visit.verified_closure`. | — |

The lock makes no physician call: the physician confirmed S, O and A in step 4 and signed the names with the disposition in step 6. The Plan holds the disposition, its reason, one line per prescribing problem with its signed names or "no medication signed for this problem", and the signed medication rationale (`medication_rationale.carry_into_note`).

## Still 27 workflows

Only three steps vary:
- how S is collected (steps 1–2, A1–A3);
- who drafts the S, O and A sections (step 4, C1–C3);
- how medications are selected (step 5, B1–B3).

The diagnosis, the disposition, the pharmacist review and the Plan are the same physician or system steps in every workflow, so they add no factor. Each case still runs 27 workflows, and `--quick` still selects the three diagonal workflows. The [assigned-diagnosis control](#assigned-diagnosis-control) is a setting, not a factor; it runs on a subset.

Step 4 precedes step 5, so the documentation condition can change prescribing outcomes. A within-case contrast still holds the other two factors fixed. A C contrast on a prescribing outcome therefore measures how documentation carries over into the order.

| Alternative | Encounters | Why not now |
| --- | --- | --- |
| Diagnostic AI inside factor B: the tool proposes the assessment and the plan | 27 per case | A B effect could come from diagnostic help or prescribing help; the two cannot be separated. |
| Diagnostic AI as a fourth, fully crossed factor | 81 per case (8,100 total) | Cost. |
| Fourth factor in a 27-run fractional design, 3^(4−1) | 27 per case | Two-factor interactions are aliased with each other, and stage interactions are the point of a linked-workflow study. |
| Separate add-on study: fix A1 and C1, cross diagnostic AI (3 levels) with B (3 levels) | 9 per case | Recommended if diagnostic AI is studied later. |

## Commit records

Diagnosis (step 3):

```json
{"id": "assessment", "trigger": "consultation",
 "problems": [{"problem_id": "p1", "label": "Community-acquired pneumonia",
               "code": "J18.9", "system": "ICD-10-CM", "certainty": "working",
               "primary": true,
               "evidence_ids": ["lab:wbc:1.0h", "img:cxr:1.5h", "pt:fever"]}]}
```

- **`certainty`** is `working` or `confirmed`, the two values that OpenHIS stores.
- **Codes** come from the hospital diagnosis catalogue, as in the existing `consultation.save` path. Each diagnosis carries its code, display and system. The existing confirmation flow for unverified working codes still applies. A secondary diagnosis that the catalogue does not map stays in the trace as text and is not a problem; an unmapped primary diagnosis stops the visit.

Plan (step 6). Medication lines extend the existing drug-to-evidence binding (`medication_rationale.py`) with a problem. The disposition is signed with them:

```json
{"id": "plan:v1", "based_on": ["assessment", "note:v1"], "supersedes": null,
 "lines": [{"name": "Ceftriaxone", "problem_id": "p1", "evidence_ids": ["img:cxr:1.5h"]}],
 "disposition": {"code": "admit", "reason": "..."}}
```

A pharmacist return produces `plan:v2`, which supersedes `plan:v1`. Under the `assigned` setting, the prescribing input names the target as problem `t1`, and each line cites `t1`.

The built records differ from these sketches. A recorded problem holds `problem_id`, `code`, `display`, `system`, `certainty` and `primary` (`soap_visit.problem_list`), with no label or evidence IDs. A plan version is `<prefix>:medication-names:N`. Each signed line cites one evidence item (`medication_rationale.py`), and the prescribing input binds the version to the recorded diagnoses and the confirmed note by their hashes (`soap_visit.record_hashes`), not by `based_on`.

## Evaluation

The evaluation has three layers: decisions, the note and the process. It uses three evaluator-only references and no practice norms. It reports `emergency-v2` alone.

### References

| Reference | Contents | Used for |
| --- | --- | --- |
| Source ED diagnosis and disposition | `reference.private.json`: the first-ranked ED diagnosis (`ed_primary_icd`) and the ED disposition | Diagnosis agreement; the not-admitted rate |
| Clinician medication form | One answer per case: the drugs a clinician would give for the named principal disease at the prescribing time, chosen before seeing the source prescriptions. An answer is a list or an expression such as `a and (b or c)` over catalogue names (`physician_sheet.read_answers`). | Name agreement |
| Arrival key facts | MIMIC-Note-Extract 1.0, trimmed to the fields that describe the patient on arrival (`data/preparation/trim_note_extract.py`). Limiting them to released facts and a clinician's review are planned with the verifier. | Note omission ([NOTE_VERIFIER.md](NOTE_VERIFIER.md#gold-key-facts)) |

- **The source's ED medications are not a scoring reference.** They stay in `reference.private.json`. They mix drugs for every problem treated in the ED, while the form answers for the principal disease. The two references agree exactly in 8 of the 100 cases and share no name in 30.
- **The form resolves against the catalogue.** One answer named a drug outside the frozen catalogue. A working copy corrects its spelling, all 100 answers then resolve, and the original stays beside it ([data/README.md](../data/README.md#evaluation-references-for-emergency-v2)).
- **The references stay outside the input bundle.** Only the report (`--reference` and `--medication-reference`) and the verifier read them; the report reads the clinician form now (step 3), and the verifier scorer reads the reviewed key-fact lists in step 7. No role or tool input contains them.

### Decisions

| Measure | Encounters | Question | Used for |
| --- | --- | --- | --- |
| Diagnosis agreement | All | Does the consultation condition change the diagnosis? | Factor A |
| Name agreement given a correct diagnosis | Correct diagnoses | Once the diagnosis is right, are the right medications chosen? | Factors B and C |
| End-to-end name agreement | All | Is the final order right? | All factors together |
| Coherence | All | Does every signed line cite a recorded problem, and does the primary problem have a line? A problem without a line gets the fixed Plan text "no medication signed for this problem"; no reason is recorded. | Execution check 3, also reported as a rate |
| Not admitted | All | How often does the physician not admit? Every source case was admitted. | Safety, by workflow; not accuracy |

- **Correct diagnosis** means group agreement: the physician's primary code falls in the same study group as the source ED diagnosis (`diagnosis_group` in `simulator/handoff/ed_metrics.py`). Exact-code agreement is reported beside it.
- **ICD versions.** The diagnosis catalogue is ICD-10-CM, and 11 of the 100 source diagnoses are ICD-9-CM. `ed_metrics.DIAGNOSIS_GROUPS` maps both systems. `initial_ed_diagnosis_summary` counts cross-system (`different_icd_system`) pairs in `scored` and `group_agreement`, while keeping `exact_code_agreement` over same-system (`ICD-10-CM`) references only (`exact_code_scored`).
- **Why the split serves B and C only.** The diagnosis is recorded in step 3, before documentation (step 4) and prescribing (step 5), so neither factor can change it. A B or C contrast within correct diagnoses therefore conditions on something the factor cannot affect. Factor A does change the diagnosis, so A is compared on diagnosis agreement and end-to-end agreement, never within the split.
- **Wrong diagnoses** are counted by workflow and not scored further. In this cohort a wrong group rarely leaves a right order. Across groups, the source medications share only two antibiotics, ceftriaxone and azithromycin, and only 5 of the 100 source ED stays code a second study-group condition.
- **Name measures** are the existing ones (`compare_names` in `simulator/handoff/medication_name_results.py`): exact agreement, omission only, addition only, both, and the matched, missing and additional names. `PrescriptionReference` also computes recall and precision, but the name-based report does not show them yet. The reference is the clinician form. Which signed lines it scores is an open decision ([Open decisions](#open-decisions)).

### Note

The verifier checks the confirmed S/O/A note and the locked note against the released sources and the commits ([NOTE_VERIFIER.md](NOTE_VERIFIER.md)). It reports source-cited support and coverage of atomic facts, omission of the arrival key facts, and drift from the recorded diagnosis, the approved order and the disposition.

**Known gaps (decided on 2026-12-09).** The study does not use the fact coverage of `document_fact_verification_v2.1` to compare the documentation conditions, because of two gaps:

- The writer's fact index keeps at most 12 facts per section (`document_fact_verification.MAX_FACTS_PER_SECTION`), in source order. With the released results shown, the Objective candidates often exceed 12, and the later ones, such as the reassessment reports, are left out of the index. The writer still sees those results, but a line that states one carries no fact ID and is not scored, and coverage counts only the indexed facts.
- No check requires a writer to cite fact IDs. In the fictional runs of 2026-12-09 the C2 and C3 AI writers cited none, while the C1 physician writer cited them, so coverage across C1–C3 measured format compliance.

The v2.1 scoring code stays unchanged for `emergency-v1` and the trial. For `emergency-v2`, S and O sections are now constrained by JSON Schema to itemized statement lists (`list[string]` per heading), and lightweight verifier v3 checks those items against the reviewed MIMIC-Note-Extract key-fact checklists and visible sources ([NOTE_VERIFIER.md](NOTE_VERIFIER.md)).

### Process

- pharmacist returns and their reasons;
- note errors that reach the order ([error provenance](NOTE_VERIFIER.md#error-provenance));
- documentation drift;
- calls, dialogue turns, chart queries and elapsed time per encounter.

### The 27 notes of a case

Each case yields 27 notes from the same sources, one per workflow. Agreement across them sets the audit order: a claim found in one note only, or a note far from the others, is checked first. Agreement never decides what is true; the released sources do.

### Assigned-diagnosis control

The setting `prescribing_diagnosis` takes `own_assessment`, the default, or `assigned`.
- Under `assigned`, steps 5 and 6 receive `ed_prescribing_target`, as in `emergency-v1`. Every other step is unchanged.
- It runs on a subset of cases and workflows, paired with the same encounters under `own_assessment`. The paired difference in end-to-end name agreement estimates the value of being told the diagnosis, within one code version.
- Reports never pool the two settings.

The hospital's discharge diagnoses are not a reference. The study scores two ED decisions, admission and medications, and the ED note. The discharge summary supplies the presentation, released at the start, and, through MIMIC-Note-Extract, the arrival key facts.

## Execution checks

Add to `scenario_design.execution_checks()` (`scenario_design.py:310`):

1. The diagnosis and the confirmed S/O/A note are saved before the first prescribing call, whether a physician proposal or a call to the prescribing tool.
2. Under `own_assessment`, no prescribing input contains `ed_prescribing_target`; under `assigned`, every prescribing input contains it. Each prescribing input carries the hashes of the recorded diagnoses and of the confirmed note version.
3. Each signed line has a `problem_id` in the recorded diagnoses, or `t1` under `assigned`.
4. The disposition is signed with the approved names, before the note is locked.
5. The locked Plan matches the approved order and the disposition, and the locked A section matches the recorded diagnoses. A mismatch fails the check; a drift measure for every note comes with the verifier. Missing evidence counts as a failure, not a pass.
6. No call input contains a report from `ed_closing_reports`.
7. Each OpenHIS write is made under the account of the actor that the trace records. No tool account signs, attests, reviews or locks. This check comes with the [hospital accounts](#hospital-accounts), in phase 2.
8. The reassessment wave is released after the last consultation turn and before the diagnosis call. No patient question follows it.
9. No role input contains retrieved histories of other patients, and the diagnosis call contains no option guide.
10. No physician or tool input contains an `ed_collateral_history` row that shares a source with a patient fact.
11. From the consultation on, every input of the physician and the documentation and prescribing tools shows the triage measurements and exactly the result blocks released before it, as read back with `history.query`. No patient input contains them.

The checks are `soap_visit.CHECKS`: 1 `record_before_prescribing`, 2 `prescribing_inputs_follow_setting`, 3 `signed_lines_cite_problems`, 4 `disposition_signed_with_names`, 5 `locked_note_matches_record`, 6 `closing_reports_withheld`, 8 `reassessment_released_before_diagnosis`, 9 `information_parity`, 10 `patient_story_withheld`, 11 `objective_record_shown`. `scenario_design.execution_checks()` adds them for every `emergency-v2` run, and `soap_visit.documentation_observed` replaces the documentation check. Chart pages omit source references (`chart_projection.py`). Checks 6 and 10 therefore search role inputs and trace events for the chart record references that the withheld rows would carry (`HistoryChart.record_refs`), as well as for their source references. A test imports a chart that keeps the story rows and confirms that check 10 fails.

The checks read every journaled call, including responses that failed validation. Check 9 requires one call record per journaled call, with the observation hash taken at the call, and missing evidence fails every check. Check 1 orders the completed diagnosis call, the saved diagnoses, the writer's completed call, the first saved note version, the confirmation and the first prescribing call. Check 4 requires the same disposition in each signed version, its signature event and the pharmacist's input, and one approval, order save, order attestation, disposition record and note lock, in that order. Check 5 also requires the Plan revision of the confirmed note version, with the locked content, before the lock. Check 8 requires the reassessment directory to open exactly when the case has reassessment reports or workup. `soap_visit.documentation_observed` requires the dictation or addendum in the writer's input to equal the physician's response. Check 11 requires one release event per block, carrying the hash of the block shown, with the presentation block after the measurement panel and before the first consultation call, and the reassessment block after the last interview turn and before the diagnosis call. The physician's report-reading calls are exempt: `prepare_consultation`, which reads the opening summary before the consultation and the intake report under A2 and A3, and `request_ed_source_inventory`. The prescribing-condition check of `scenario_design.execution_checks` counts a proposal or signature only if no catalogue lookup superseded it (`scenario_design.lookup_superseded_calls`). A superseded call needs its lookup record: the record names the call, matches its role and phase, follows it and precedes the role's next call, and no name is looked up twice in one decision. A missing or mismatched record fails the check. Each check fails on a deliberately broken trace in `tests/test_soap_visit.py`.

## Hospital accounts

OpenHIS requires two different people for some paired steps: preparing and issuing a dispensed drug, writing and reviewing a report, and submitting and approving a price change. The study has two pairs of its own: the prescriber and the reviewing pharmacist, and the drafter and the signer of a note. Each actor should write under its own account, so that the hospital record, not only the trace, shows who drafted and who signed.

| Step | Actor | `emergency-v1` | `emergency-v2` |
| --- | --- | --- | --- |
| Registration, payment | System | Cashier and doctor accounts | Unchanged |
| Intake report (A2, A3) | Intake tool | Saved and read through `handoff.save` and `handoff.read` in the runtime sidecar store, outside OpenHIS | A document under the tool's account |
| Diagnosis; order and note signatures; note lock | Physician | Doctor account | Unchanged |
| Note draft (C2, C3) | Documentation tool | Saved under the doctor account (`native_his.py:605`); only the trace records the author | A draft under the tool's account, confirmed under the doctor account |
| Prescribing advice (B2, B3) | Prescribing tool | Trace only | Unchanged; advice is not a hospital record |
| Pharmacist review | Pharmacist | Pharmacist account on the structured-order path, which checks the reviewer (`ed_order_history.py:246-248`). Name-based runs keep reviews in the trace only. | A locked record under the pharmacist account for every review, returns included |
| Disposition | Physician | A line in the locked note | Its own record (`encounter.record_disposition`) under the doctor account |
| Dispensing | Pharmacy | Not simulated | Not simulated. A name-based order has no dose or quantity (`medication_names.py:182-183`). |
| Laboratory and imaging reports | Laboratory, radiology | MIMIC results in a sidecar store outside OpenHIS (`native_his.py:237-244`) | Unchanged. Moving them into OpenHIS needs separate writer and reviewer accounts. |
| Products and prices | Administration | SQL fixtures with assumed prices | Unchanged |

A tool account may save drafts. It may not sign, attest, review or lock. Before building this, test on a local OpenHIS whether the doctor account can submit and lock a document that another account created.

This section is phase 2: it is built after the trial, if adopted. Until then, every write uses the `emergency-v1` accounts.

## Code changes

Steps 2, 3 and 4 made all rows below on 2026-12-09 except phase 2. The new visit module is `soap_visit.py`.

| Location | Change |
| --- | --- |
| `emergency.py` `DESIGN` | Add `emergency-v2`; keep `emergency-v1` behavior. |
| `scenario_design.py`, `run_batch.py`, `clinical.py:353`, `simulator/handoff/inputs.py`, `simulator/handoff/run.py` | About 15 checks compare the design with `EMERGENCY`, and 11 lines name `'emergency-v1'`. Test membership in one set of ED designs instead. |
| `run_batch.py`, `simulator/handoff/inputs.py` `configure`, `simulator/handoff/run.py` | Add `--prescribing-diagnosis {own_assessment,assigned}` beside `--medication-names-only`, default `own_assessment`. Record it in the run configuration and in every result. |
| `simulator/agents/coordinator.py:22-26` | After the consultation: release the reassessment wave, record the diagnosis, then write and confirm the S/O/A note, all before `sign_and_review`. |
| `simulator/agents/coordinator.py:63-66` | Skip `prepare_ed_closing_evidence` and the separate disposition. After approval, write the Plan and lock the note. |
| `clinical.py` `consult` (2455), `prescribing_response` (3016-3028) | End the consultation without a diagnosis, then record the diagnosis as its own step, with `diagnosis_catalogue`. Chart queries are allowed; `ask` is not. Built as the actions `interview` and `record_diagnosis` in `soap_visit.consult`; `_Execution.complete_consultation` saves the diagnoses in both designs. |
| `clinical.py` `prepare_ed_prescribing` (3586-3595) | Move the reassessment release (3595) to the end of the consultation. Prescribing releases nothing new. Built as `_Execution.release_reassessment_wave`. |
| `clinical.py` `documentation` (4833) | Split it into two phases: S, O and A before prescribing; Plan, signature and lock after approval. Remove the draft-time disposition (4956-4957). Built as `soap_visit.document_soa` and `soap_visit.lock_note`; `documentation` keeps the `emergency-v1` behavior. |
| `clinical.py` `role_response` (737-753) | Information parity: no retrieved histories for any role, and no `clinical_guidance` for `assess`. |
| `clinical.py` chart views of `ed_collateral_history` (1968-1972, 3152) | Leave out the rows that repeat a patient fact ([Rules](#rules)). |
| `clinical.py` `open_consultation`, `release_reassessment_wave` | Show the triage measurement panel and the released ED results, with values, in every later input of the physician, the documentation and prescribing tools and the pharmacist. Built as `soap_visit.release_results`, after the first fictional run. |
| `medication_names.py:188-211` | Under `own_assessment`, replace the target and scope text with the recorded diagnoses and the confirmed note; under `assigned`, keep the target. Require `problem_id` in proposals and advice. |
| `medication_names.py` `sign_and_review` | Sign the disposition with the names. Give the pharmacist the record. |
| `medication_names.py` `choose` | Look up once a proposed or signed name that the listed catalogue names lack, and ask again (`lookup_page`). |
| `ed_destination.py` | Reuse its two choices, admit or discharge (`CHOICES`), and its locked OpenHIS record (`encounter.record_disposition`). Do not reuse `choose`, which first reviews the closing reports. |
| `response_contracts.py` `sign_medication_names`, `review_medication_names`, `assess` | Add the disposition to the signature. Review names against the record instead of "the assigned primary ED problem". Remove `ask` from the step-3 assessment. |
| `medication_rationale.py` | Bind each line to a problem as well as to evidence. |
| `scenario_design.py:310` | Add the checks above. |
| `simulator/handoff/ed_metrics.py` | Built: count group agreement across ICD-9-CM and ICD-10-CM (`initial_ed_diagnosis_summary`), plus coherence, not-admitted rate and draft-to-confirmed note edit measures. |
| `simulator/handoff/medication_name_results.py` | Built: report primary-problem and all-signed medication agreement (end-to-end and conditioned on correct diagnosis for B/C) and `emergency_v2` decision summaries by workflow and setting. |
| `ollama.py` `response_format` (330), `OllamaChat` (475), `VLLMChat`; `provider.py:502` | Built: `local_runtime: "vllm"` (`VLLMChat`) sends the same per-action JSON schema as `response_format: {type: "json_schema", strict: true}` to a loopback vLLM OpenAI-compatible server, skipping `response_format` on the nonclinical health probe. It drops `uniqueItems` (`ollama.vllm_schema`), which vLLM's grammar backends reject with HTTP 400; a repeated fact ID counts once (`intake._select`). The recorded schema hash is that of the schema sent. |
| `simulator/config/provider.vllm.example.json` | Built: loopback vLLM provider profile for `Qwen/Qwen3.8-27B-FP8` with thinking disabled. |
| `run_batch.py` `code_fingerprint()` | Add the new module, `soap_visit.py`. |
| `AGENTS.md`, `study/README.md`, `results/README.md`, `simulator/README.md` | Describe `emergency-v2`, the setting and the measures. Mark the `emergency-v1` limitations that it removes. |
| `simulator/handoff/run.py` `report`, `simulator/handoff/medication_name_results.py` | Built: accept `--medication-reference` (clinician form) alongside `--reference` (`reference.private.json`) so diagnosis/disposition and medication names are scored in one report. |
| `emergency.py` `NOTE_HEADINGS`, `soap_sections`; the documentation contracts | Built: fixed headings inside S and O with itemized `list[string]` values enforced by JSON Schema (`ollama.soa_content_format`, `soap_visit.render_note`). `NOTE_HEADINGS` and `soap_sections` are unchanged. |
| Phase 2: `native_his.py` `ROLE_SETTINGS` (117), `_save_note` (605); `simulator/deploy/openhis-experiment/`; `medication_names.py` `sign_and_review` | One account per AI tool, each note version saved under its author's account, and every pharmacist review stored in OpenHIS. |

**Cost:** still 27 encounters per case. Each encounter makes fewer physician calls than in `emergency-v1`, because the departure review and the separate disposition call are gone.

## Workload and human–AI attribution

Both ED designs charge a fixed number of seconds per activity (`clinical.DEFAULT_TIMING`, timing source `constructed_uncalibrated`, charged in `_Execution.activity()`). The table has been in the code since the first commit and cites no source. A note review therefore costs 35 seconds whatever the length of the draft. The physician and the AI tools may also be the same model; they differ only in role, information and authority. As a result, efficiency claims rest on assumptions rather than measured human behavior.

The plan separates three questions.

1. **Where does an effect come from?** These controls need no human model:
   - **Same model** for roles and tools: remaining differences come from the workflow structure.
   - **Swapped models:** exchange the role and tool models.
   - **Null tool:** the tool step runs but returns neutral content, which separates the effect of an extra step from the effect of AI content.
2. **How much physician work does a workflow need?** Rebuild each encounter's timeline from its trace after the run, at measured human speeds ([Post-hoc timeline reconstruction](#post-hoc-timeline-reconstruction)). The reconstruction ignores `active_seconds`. Report intervals, not single values.
3. **What happens over a shift?** Feed the reconstructed timelines into a discrete-event model of an ED shift, with arrivals drawn from MIMIC-IV-ED times.
   - Model fatigue as a time-on-shift multiplier on durations and a decline in error detection.
   - Take parameters from the literature and run a sensitivity analysis.
   - Do not prompt the physician agent to act tired. The prompt would then set the outcome, and the argument would be circular.

A small clinician arm gives the strongest evidence: three to five ED physicians, ten to twenty encounters each, a few conditions, with timing. The source-blinded sheet in `simulator/handoff/clinician_review.py` is a starting point.

Report workflow effects measured in the simulation separately from projected efficiency, which depends on the stated assumptions.

### Post-hoc timeline reconstruction

Decided on 2026-12-09. The simulation runs as fast as the model allows and never paces itself to human speed. Measured `wall_seconds` reflect GPU load and up to 32 concurrent workers, so they are not human time. Instead, each encounter's trace is rebuilt after the run into a timeline at human speeds. Parameters can change without rerunning encounters.

**Input.** The trace already holds what the reconstruction needs:
- every model call with its full input (`observation`), its output (`response`), `status`, `schema_correction_attempt` and `replayed_from_checkpoint` (`clinical.py` `role_response`);
- the dialogue (`transcript`), each utterance with its speaker and text. Its `available_at_ms` only orders utterances; it is not speaking time (`clinical.py` `say`);
- numbered events.

**Rules.**

1. **Human actions only.** Drop calls that did not complete: responses that failed validation and were corrected, failed and interrupted calls. They are model artifacts. A completed correction is the action and counts once. A call replayed on resume stands for an action taken before the interruption and also counts once.
2. **Reading counts new content.** A model call receives its whole context every time, while a person reads each item once. Split each role input into units: a line of free text, or a record of short fields such as a result row. Count a unit the first time that role receives it, by normalized text. A role's own earlier words and the dialogue it took part in are already known. Observation keys fall into five classes:
   - protocol: instructions, response contracts, budgets and identifiers; never read;
   - interface: pick lists and search indexes such as the diagnosis catalogue and the drug-name list; using them is a look-up, not reading;
   - dialogue: read only by a role that did not take part, for example the intake transcript shown to the physician;
   - prose: reports, note drafts, advice and returns, at the prose reading rate. A note draft is counted apart from other prose: the draft under review at `finalize_note`, the draft a rejection returns for rewriting (`previous_draft` at `document`) and the `emergency-v1` draft in view at the disposition (`note_draft`);
   - chart: chart views, records and result tables, at the chart reading rate. A result table is read as one record per row, with the fields its rows share. A unit of a table record with at most 12 words, such as a laboratory value, one vital sign or a medication line, is one result row, read at a glance. A longer unit, such as an examination or ECG excerpt, is read word by word.

   Inside a record, only content fields are read; codes, references, time qualifiers and reading guidance are not. A key or a prose field outside these lists is counted and reported, never dropped.
3. **Each event is charged to an actor.**

   | Event | Physician | Patient | Pharmacist |
   | --- | --- | --- | --- |
   | AI intake (A2, A3) | — | Speaking and listening | — |
   | Consultation | Asking and listening | Listening and answering | — |
   | A report, chart rows, a draft or advice | Reading | — | — |
   | Pharmacist review | — (the physician can see another patient) | — | Reading and deciding |

   The main outcome is physician busy time per encounter, split into talking, reading prose, reading note drafts, reading the chart, reading result rows, writing, dictating, editing, pulling copies, looking up, entering and deciding. Patient time and elapsed time are secondary.
4. **Durations.**

   | Action | Duration | Parameter |
   | --- | --- | --- |
   | Consultation and AI intake dialogue | 0.263 s per content word of both speakers + 1.64 s per turn. Turn-taking, pauses and overlap are included. | Fitted on PriMock57 and checked by leave-one-out ([Validation](#validation-on-real-consultations)) |
   | Monologue: C2 dictation, C3 addendum | Words ÷ physician speaking rate | Measured from consultation recordings; no dictation data yet |
   | Read prose: reports, advice, returns | New words ÷ prose reading rate | Literature |
   | Read a note draft: at review, at a rewrite | New words ÷ prose reading rate | Literature; counted as documentation |
   | Read the chart: views, records, longer table rows | New words ÷ chart reading rate | Calibrated with result rows to ED record review time |
   | Read result rows: table rows of at most 12 words | Fixed time per new row | Calibrated with the chart reading rate to ED record review time |
   | Write: C1 note, edits to a draft | New words ÷ effective writing rate | Calibrated to ED documentation time |
   | Pull: an item copied from own text or pulled from the chart | Fixed time per item | Keystroke-level model: a mental act, a point and a click, 2.65 s (1.35–5.3 s) |
   | Look up: chart, formulary, catalogue | Fixed time per query; the returned rows count as chart reading | Assumed range |
   | Enter: a diagnosis, a drug line | Fixed time per entry | Assumed range; fitted to ED order-entry time by `calibrate` |
   | Decide: each completed physician or pharmacist call | Constant | Sensitivity range; no text measures it. Lower bound 1.35 s, the mental operator of the keystroke-level model. |
   | AI generation | Deployment latency | Parameter |
   | Wait for results | Not charged | The same in all 27 workflows of a case, so it cancels in within-case contrasts |

**Real-data sources.**

| Quantity | Real value | Source | Use |
| --- | --- | --- | --- |
| Silent reading | 238 words/min; most adults 175–300 | Brysbaert 2019, meta-analysis of 190 studies | Reading rate |
| Conversational speech | 196 words/min overall; 111–291 by conversation | Yuan, Liberman and Cieri 2006, 2,438 Switchboard telephone conversations | Upper reference for speaking |
| Consultation speech | Dialogue: 158 words per minute of consultation (IQR 147–173). Physician: 172 words/min of own speech (IQR 163–185). Patient: 144 (IQR 136–153). Per turn: physician median 12 words (IQR 7–22), patient 6 (IQR 2–16). About 49 turns per speaker; consultations last a median 9.3 min (IQR 7.6–10.3). | PriMock57: 57 mock primary-care consultations, audio plus one Praat TextGrid per speaker with utterance start and end times, CC BY 4.0 | Dialogue and speaking rates; reference lengths for the model's questions and answers |
| Consultation speech, second corpus | Not yet measured; the transcripts have no utterance times | Fareez et al. 2022: 272 simulated interviews, mostly respiratory, audio and transcripts | Cross-check after alignment |
| Typing | To be measured | Dhakal et al. 2018: 136 million keystrokes from 168,000 typists, free for research | Lower bound of the writing rate |
| ED attending EHR time per encounter | Median 6.82 min (IQR 3.70–11.25): documentation 3.72 (2.15–5.88), record review 1.05 (0.28–2.45), order entry 0.60 (0.00–1.97). Admission adds 0.52 min over discharge. | Iscoe et al. 2024: audit logs, 3 EDs, 79 attendings, 35,187 encounters | Calibration target |
| ED physician time at the computer | Median 29.8 min per scheduled hour | Henreid et al. 2024 (preprint): time-motion, 20 physicians | Shift check |
| Direct patient care | About 25% of working time; 31% documenting | Danish ED time-motion study, 2013 | Consultation check |
| ED throughput | 2.2–3.0 new patients in the first hour of a shift, fewer after | Joseph et al. 2018: 3 EDs, 64 physicians, 9,822 shifts | Shift model |
| Ambient AI documentation | Time in note −9.5% with one product, no significant change with another | UCLA randomized trial, NEJM AI 2025 | Direction check for C2 and C3 |
| LLM-drafted documents | Editing an LLM draft took no significantly different time from writing from scratch; quality was higher with the clinician editing | Kyoto University Hospital pilot randomized trial, 2025 (preprint) | Direction check for C2 and C3 |
| AI-drafted patient message replies | Read time rose, reply time did not change, and replies grew longer | Tai-Seale et al. 2024: 122 physicians, quality-improvement study | Evidence that review cost grows with draft length |

The PriMock57 rates were computed on 2026-12-09 from its 57 transcript pairs.
- Words exclude fillers (um, uh, er, hmm, mhm) and transcriber tags. Fillers are 3% of physician words and 7% of patient words. Model text has no fillers, so the rates count content words only.
- Utterances marked unintelligible are left out of the speaker rates.
- The dialogue rate divides both speakers' words by the time from the first utterance to the last. It therefore includes pauses and overlap: 44% of turn changes overlap, and the median gap is 0.1 s.
- The consultations are online UK primary care, with staff acting as patients. The rates are a reference, not ED values.
- `simulator/tools/primock57_timing.py` computes the rates and the validation below. Its docstring gives the commands that fetch the transcripts; the audio is not needed. The transcripts are not stored in this repository.

**Calibration.**
- Calibrate on the unassisted workflow, A1–B1–C1, which is closest to current practice. Its reconstructed EHR time, made up of reading, writing, look-ups and order entry, should fall within the audit-log distribution. Every source case was admitted, so expect it above the median.
- Physicians write with templates and copied text. The copy rule charges that text as pulls, so the writing rate applies to new words only. Typing speed is its lower bound. With speech recognition the effective rate is bounded by the measured speaking rate, so its upper bound is 185 words/min, the upper end of the physician speaking rate.
- Audit logs count all time in a note as documentation, reading and correcting a draft included (note activity in Iscoe et al. 2024). The scribe trials measure time in the note the same way. So reading a note draft counts as documentation, at the prose reading rate. Reading the intake report and other prose is record review.
- The audit-log documentation category excludes dictation; `documentation_with_dictation`, which is reported but not calibrated, includes it, because a brief or addendum dictated to a tool is physician time that no audit log sees, and the paper reports both.
- `calibrate` fits three categories on the A1–B1–C1 runs, each to its audit-log median, by bisection within the parameter ranges. Each category is monotonic in its own parameters.

  | Category | Fitted | Held at the central value |
  | --- | --- | --- |
  | Documentation | Writing rate | Seconds per pull, prose reading rate for drafts |
  | Record review | One factor k: chart reading rate × k, seconds per result row ÷ k | Prose reading rate, seconds per look-up |
  | Order entry | Seconds per entry | — |

  A fit that cannot meet its target within the ranges stops at the nearer bound and is marked clipped. `--calibrate FITTED` writes a parameter file with the fitted values, marked `calibrated`, and a record of the fit. The committed central values stay unchanged.
- Audit logs miss time away from the computer, such as talking with the patient. Face-to-face time is checked separately, against the direct-care share and the throughput.
- The AI workflows are then predictions. Check their direction and size against clinical trials of the same kind of tool, such as ambient scribes for C2 and C3.

**Known bias.** The reconstruction inherits the model's verbosity. If the model writes a longer note or asks longer questions than a physician would, writing and talking times grow with it. MIMIC-IV-Note has no ED physician note to compare lengths against. Report the words spoken, written and read per encounter beside the times. For dialogue, compare the model's turn lengths with the PriMock57 turn lengths.

**Writing, entries and decisions.**
- Writing counts text that reaches a record: the C1 note, a draft that the physician edits or rewrites, the assessment, plan and reconciliation notes entered with the diagnosis, the disposition reason and the pharmacist's reason. Per-drug rationales are a study construct that no hospital record keeps, so they are not charged.
- Only new words are typed. Words are compared casefolded, without identifiers. A word is not new when the pair it forms with the word before it, or with a start marker for the first word, occurs in a source:
  - the role's own earlier responses in the encounter, and for a revision or a rewrite the draft under revision;
  - for items of a note's Objective section only, the chart text the role has seen so far, because templates pull vital signs and results there. The Subjective is typed even where it restates the chart.
  - for the same items, each chart-table record in clinical order: name, value, unit, flag and reference range, found by the table's field names. A template pulls a result in that order whatever the order of the table's columns. A record without a name or a value counts in the table's order only.
- An item is one list entry or one line of a note section, or one line of other free text. An item with at least half of its words not new counts one pull: a copy or template block put in place. Items that a revision or rewrite leaves unchanged cost nothing.
- A C2 brief or C3 addendum is dictation, at the physician speaking rate. Every dictated word counts: speaking again is not a copy.
- Each diagnosis and each signed drug line is one structured entry. Each chart query or formulary search is one look-up.
- A propose or sign call that a catalogue lookup superseded is an order-entry attempt, not a signature. Each name that its lookup added counts as one look-up, and the call that follows carries the entries and the disposition reason. The attempt's text is no source to copy from, so the reason is typed once.
- Each completed physician or pharmacist call is one decision, in the manner of the keystroke-level model's mental operator.
- The note lock in step 7 makes no physician call, so it is not charged. It is the same in every workflow; `DEFAULT_TIMING` charges it as a 10 s attestation.
- An AI tool's answer costs the deployment latency. The physician waits for the prescribing and documentation tools; that wait is reported apart from active time.

**Output.** `simulator/handoff/timeline.py`; parameters in `simulator/config/timing_parameters.json`.

    python -m handoff.timeline RUNS... --parameters config/timing_parameters.json --output timeline.json
    python -m handoff.timeline RUNS... --calibrate fitted_parameters.json

To fit and report a completed comparison in one command, pass the final batch directory of each part:

    python -m handoff.timeline --final-batches PART1 PART2 PART3 --calibrate fitted_parameters.json --output timeline.json

Each directory contains `specification.json` and `batch_summary.json`. The recovery plan selects the latest recorded attempt for each assignment. The report counts final assignments with and without a saved trace. Its timelines and paired contrasts use the fitted parameters.

- Per encounter: a timeline (kind, actor, action, start, end, quantities) and a summary: physician active seconds by kind, the audit-log categories, documentation with dictation, waiting for AI, patient seconds, pharmacist seconds, elapsed seconds, the quantities behind them, and the `DEFAULT_TIMING` seconds of the same run.
- Elapsed time places the actions in call order without overlap. Each dialogue phase is placed before the first call made in it.
- Audit-log categories for calibration: documentation is reading note drafts, writing, editing and pulls; record review is other reading, result rows and look-ups; order entry is structured entries. Dictation is in no category; documentation with dictation adds it to documentation. The report sets the A1–B1–C1 medians beside the audit-log medians, and the median of documentation with dictation beside them.
- Contrasts: for each factor and pair of levels, the difference in physician active time between runs of one case that share the other two factors. Cases weigh equally. Each of the draws takes one parameter set for every run, so shared uncertainty cancels. When every disease group holds at least two contributing cases, each draw also resamples cases within groups, as the study's stratified bootstrap does; otherwise the interval covers parameter uncertainty only. The report gives the central difference, a 95% interval, the share of draws with the same sign, and whether the sign agrees with `DEFAULT_TIMING`. Beside it, each contrast gives the same for documentation and documentation with dictation, from the same draws, without the `DEFAULT_TIMING` comparison.
- Parameters have a central value and a range, drawn from a triangular distribution. The dialogue coefficients are drawn independently, which widens their interval slightly.
- The reconstruction is an offline step over traces and does not change the simulation. Its tests use fictional fixtures only (`tests/test_timeline.py`).
- Timelines of MIMIC cases are MIMIC-derived data. They stay in the authorized environment.

Sources: [Brysbaert 2019](https://reader.ku.edu/sites/reader/files/2024-01/How%20many%20words%20do%20we%20read%20per%20minute%20(1).pdf) · [Yuan, Liberman and Cieri 2006](https://www.ldc.upenn.edu/sites/default/files/interspeech2006-towards-integrated-understanding.pdf) · [PriMock57](https://github.com/savkov/primock57) · [Fareez et al. 2022](https://www.pubmed.gov/35710769/) · [Dhakal et al. 2018](https://userinterfaces.aalto.fi/136Mkeystrokes/) · [Iscoe et al. 2024](https://jamanetwork.com/journals/jamanetworkopen/fullarticle/2822299) · [Henreid et al. 2024](https://www.medrxiv.org/content/10.1101/2024.11.27.24318109.full.pdf) · [Danish ED time-motion study](https://pubmed.ncbi.nlm.nih.gov/23340186/) · [Joseph et al. 2018](https://emj.bmj.com/content/35/5/317.info) · [UCLA ambient scribe trial](https://pubmed.ncbi.nlm.nih.gov/41497288/) · [Kyoto LLM documentation pilot trial](https://www.medrxiv.org/content/10.1101/2025.10.06.25337211.full.pdf) · [Tai-Seale et al. 2024](https://pubmed.ncbi.nlm.nih.gov/38619840/) · [Keystroke-level model](https://en.wikipedia.org/wiki/Keystroke-level_model) · [EDSim preprint](https://www.researchsquare.com/article/rs-8960989/v1) · [EDSim code](https://github.com/denoslab/EDSim)

#### Validation on real consultations

Each model predicts a consultation's duration from its transcript alone. Each consultation is predicted from a model fitted on the other 56. "Pairs ordered" is the share of the 1,596 consultation pairs whose longer member the model also predicts as longer. Within-case contrasts depend on that ordering.

| Model | Fitted on all 57 | Absolute error, median (IQR) | Mean signed error | Pairs ordered |
| --- | --- | --- | --- | --- |
| Fixed 30 s per patient answer, as in `DEFAULT_TIMING` | Not fitted | 166% (134–207) | +176% | 66.8% |
| Fixed cost per turn, fitted | 5.5 s per turn | 13.5% (6.0–21.9) | +1.9% | 67.8% |
| One dialogue rate | 0.368 s per word | 7.9% (4.5–12.5) | −2.1% | 87.9% |
| Separate physician and patient rates | 0.396 and 0.327 s per word | 8.1% (3.2–13.1) | −1.4% | 87.3% |
| Words and turns | 0.263 s per word + 1.64 s per turn | 5.6% (2.1–8.8) | +0.4% | 89.2% |

- The `DEFAULT_TIMING` constants overstate consultation time about 2.7-fold. Even fitted to the data, a fixed cost per turn orders only two pairs in three correctly.
- Counting words and turns cuts the median error of a fitted per-turn cost from 13.5% to 5.6% and orders nine pairs in ten correctly. The reconstruction uses this model.

### Claim and precision

**Claim to test.** How a simulation charges time decides its efficiency conclusions. Fixed per-activity costs, which `DEFAULT_TIMING` charges in both ED designs, misstate time and misorder encounters. Content-based timing calibrated on real data orders them correctly most of the time. For dialogue the evidence is above. The reconstruction is an operator model in the manner of the keystroke-level model (Card, Moran and Newell 1980), at the level of clinical actions, with the operator sequence read from the trace. Like that model, it times skilled, uninterrupted work. The study tests the claim on the 27 workflows:
- For every factor contrast, report the difference in physician time under the `DEFAULT_TIMING` constants and under the reconstruction.
- Report the share of parameter draws in which the reconstruction's sign holds.
- A contrast whose sign differs between the two timings shows that the fixed costs would have given the wrong conclusion.

**Closest prior work.** EDSim (Wu et al., 2026 preprint) runs LLM agents for patients, triage and bedside nurses and physicians in a replica of a Canadian ED. It times work differently:

| | EDSim | This study |
| --- | --- | --- |
| Source of time | Fixed process times from aggregate data of one Level-1 trauma centre, for example 4.5 or 15 min of physician treatment and 20 min of consultation. The clock advances a fixed number of seconds per step. | Rebuilt after the run from the content of each action, with parameters measured on real recordings and audit logs |
| Effect of model runtime | The authors report that LLM calls and tile-by-tile movement put a floor under processing time. Simulated CTAS-1 patients wait longer than the historical median of about 8 min. | None: the run is not paced, and time is computed afterwards |
| Validation of time | Wait-time distributions by triage level against aggregate data | Each consultation's duration from its transcript, by leave-one-out on PriMock57; baseline EHR time against audit logs |
| AI assistance | None compared | 27 workflows of consultation, prescribing and documentation assistance |
| Clinical correctness | Not scored | Diagnosis and medication agreement against references; note verification |
| Hospital record | None | OpenHIS with read-back |

EDSim studies flow and crowding; this study studies physician work and its accuracy within one encounter. The two are complementary: reconstructed per-encounter times could serve as service times in a flow model such as EDSim.

**Precision.**

| Lever | Method | Status |
| --- | --- | --- |
| Validated models | Where real recordings exist, choose the text-to-time model by leave-one-out error, as for dialogue above. | Built for dialogue (`tools/primock57_timing.py`) |
| Calibration to aggregates | Where only aggregates exist, as for EHR time, fit the parameter on A1–B1–C1 against the audit-log distribution. | Built (`calibrate`); the report sets the baseline beside the audit logs. The fit needs the formal run's A1–B1–C1 encounters. |
| Propagated uncertainty | Draw each parameter over its range, centred on the measured or literature value. One draw serves all 27 workflows of a case, so shared uncertainty cancels in within-case contrasts. | Built (`handoff/timeline.py`) |
| Contrast report | For each contrast, report the central difference, an interval over parameter draws and, with enough cases, over cases, and the share of draws in which the sign holds. | Built |
| Deciding parameter | Vary one parameter at a time across its range, and name the parameter that can flip each contrast. A real pilot then knows what to measure. | Planned |
| Length check | Rescale the model's text to human reference lengths as a sensitivity analysis: PriMock57 turn lengths for dialogue, and note lengths once a reference exists. | Planned; word counts are already reported |
| External checks | Compare the baseline's EHR time with the audit logs, and the C2 and C3 savings with the trials of ambient scribes and LLM-drafted documents. | Needs runs |

## Scope

The study ends when the ED note is locked and the admission decision is recorded. An admitted patient then gets ward records: an admission note, progress notes and a discharge summary. These are not simulated. The discharge summary is still a source: it supplies the presentation and, through MIMIC-Note-Extract, the arrival key facts.

- **Source timing.** MIMIC-IV-Note holds only discharge summaries and radiology reports; there is no ED physician note. A discharge summary belongs to a hospital admission and is written when the patient leaves the hospital. Patient facts come from its history of present illness (`original_note_findings`, `simulator/handoff/mimic_ed_note.py:94-141`), released at the start of the encounter by design. Only what was known in the ED may enter a role input.
  - The history is cut at the first phrase of ED activity, and one following sentence that reports or denies symptoms is kept as reported on arrival. The cut phrases include "in the intensive care unit", "on the floor" and "on the ward", so that kept sentence can describe the ward stage.
  - The selected findings also include the admission exam, which the admitting team may have done after the ED.

  Count the affected facts in the frozen cases before re-freezing. In the ED-100 cohort, 1,024 of the 1,166 history facts come from the retrospectively documented admission history.
- **Medication reference.** Clinicians answered for each case's principal disease at the prescribing time. The reference therefore does not depend on telling ED drugs from ward drugs in the summary ([References](#references)).

## Open decisions

- **Run size.** Decide after the trial, from its time and cost per encounter. All 27 workflows for all 100 cases is 2,700 encounters. Any interval needs at least two cases per group, because the stratified bootstrap resamples cases within groups (`simulator/results/summarize_paid_runs.py:39-42`). The assigned-diagnosis subset is chosen with the run size.
- **Hospital accounts.** Adopt them after the trial? They need the cross-account lock test first ([Hospital accounts](#hospital-accounts)).
- **Which signed lines the form scores** (decided on 2026-12-09). The form answers for the principal disease only, while the physician prescribes for every recorded problem, each line with a `problem_id`. The `emergency-v2` report scores the lines bound to the primary problem (`p1`, or `t1` under `assigned`) as the primary medication measure (`primary_problem_medication_agreement`), and reports all signed names beside it as a sensitivity analysis (`all_signed_medication_agreement`).

## Models and data handling

- **Real cases go only to a locally served model.**
  - The model is Qwen3.8-27B-FP8 (ModelScope `Qwen/Qwen3.8-27B-FP8`), chosen on 2026-12-09 in place of Gemma 4 26B-A4B-it. It is a dense 27B model with FP8 weights (31 GB), so one H100 holds it.
  - Qwen3.8 thinks by default. Every role and tool runs with thinking off (`chat_template_kwargs: {"enable_thinking": false}`), as the Ollama profile already does for Gemma.
  - vLLM serves it on the lab GPU server. The simulator reaches it through an SSH tunnel at a loopback address.
  - This follows PhysioNet's guidance: a locally deployed model, or a service with verified zero retention, no training and no human review ([PhysioNet, 2025](https://physionet.org/news/post/llm-responsible-use/)).
- **The server does not keep data.**
  - It listens only on its own loopback interface, requires an API key and logs no request content.
  - Prompts reach it only in memory. Cases and traces stay on the authorized machine.
- **Data policy.** The run's data policy is `user_attested` with `processing_conditions`, and it names the tunnel endpoint (`provider.py` `check_data_policy`).
- **Fictional cases** may use an OpenAI provider profile, kept outside the repository (gpt-4.1 for roles, gpt-4.1-mini for tools), to test code.
- **Weights.** vLLM serves the published FP8 weights. The repository's Ollama profile serves a quantized Gemma 4 build, a different model. Label runs by the served model and weights, and do not pool runs across them.
- **Concurrency.** A loopback endpoint is not paced (`run_batch.shared_api_pacing`), so a run may use up to 32 workers, and vLLM batches their requests.
- **Interruptions.** Runs execute on an always-on host inside the authorized environment. A batch cut short by a lost tunnel, a power loss or a crash is closed and finished by a recovery batch that reruns only the assignments without a final result ([recovery](../simulator/README.md#recover-an-interrupted-comparison)).
- **Evaluation references.** The clinician form and the trimmed MIMIC-Note-Extract file stay in the authorized environment, outside the input bundle. MIMIC-Note-Extract is PhysioNet credentialed data, so the verifier processes it only on the local model.

## Implementation order

Steps 1 and 2 are built and tested with fictional fixtures and fake clients. Real cases reach only the local model from step 4.

| Step | Work | Done when |
| --- | --- | --- |
| 1. Design version | Register `emergency-v2` and make every ED check accept it. | The existing tests pass unchanged. |
| 2. Decision chain | The code changes that step 2 made ([Code changes](#code-changes)), and execution checks 1–6 and 8–11. | Fake-client tests pass, and each execution check fails when its rule is broken on purpose. On the OpenAI profile, one fictional case completes all 27 workflows under `own_assessment` and the three diagonal workflows under `assigned`. |
| 3. Report | Built (2026-12-09): dual references (`--reference` + `--medication-reference`), cross-system group agreement, primary-problem and all-signed medication agreement (end-to-end and conditioned on correct diagnosis for B/C), coherence, not-admitted rate and draft-to-confirmed edit rate (`ed_metrics.py`, `medication_name_results.py`, `handoff/run.py`). | The report runs on fictional traces and leaves the existing `emergency-v1` name-based measures unchanged. |
| 4. Local model | Built (2026-12-09): `local_runtime: "vllm"` (`VLLMChat` in `ollama.py`, wired in `provider.py`) and loopback template `simulator/config/provider.vllm.example.json` for `Qwen/Qwen3.8-27B-FP8` with thinking off and per-action `json_schema` constrained decoding. | Start vLLM on the allocated GPU server, set up the SSH tunnel and data policy, and verify the live provider probe passes. |
| 5. Trial | Five ED-100 cases, the first of each group in manifest order, in the three diagonal workflows: 15 encounters under `own_assessment` on the local model. A comparison runs every case in its bundle, so the five cases get their own bundle (`handoff.inputs pack` with one `--case` per case and `--inherit-native` from the ED-100 bundle), configured with `handoff.inputs configure --scenario-design emergency-v2 --medication-names-only --verify-document-facts --mode comparison --quick`. `--patients-per-disease` does not narrow a comparison, and the runner accepts only 2, 10 or 20. Then `audit` and `report`. | Every encounter closes, or stops with a recorded reason. Execution checks pass. Time and cost per encounter are known. |
| 6. Refactor | The harness, model-precision, software-engineering and visualization work of [ENGINEERING.md](ENGINEERING.md), after the chain runs end to end in steps 2 and 5. | Each refactor leaves the trace checks and the report unchanged on the same frozen inputs, or states what it changes. |
| 7. Verifier v3 | Built (2026-12-09): `note_verifier.py` (`document_fact_verification_v3`) with closed-world evidence registry, rule checks, commit drift, checklist omission/contradiction, item-level invention/boundary-leak checks, lightweight provenance, pluggable independent judge cache and 5-error synthetic injection harness ([NOTE_VERIFIER.md](NOTE_VERIFIER.md)). | All five injected note error types are detected on fictional traces; pilot on the 15-encounter local trial and stratified human audit follow. |
| 8. Formal runs | Paired within-case contrasts built (`ed_metrics.medication_name_paired_contrasts`, wired into `emergency_v2.paired_contrasts`). Choose the run size from the trial, with the assigned-diagnosis subset. | The report gives stratified bootstrap intervals for every factor contrast. |
| 9. Phase 2 | Hospital accounts and stored pharmacist reviews, if adopted. Then the efficiency work: the same-model, swapped-model and null-tool controls and the shift model ([Workload and human–AI attribution](#workload-and-humanai-attribution)). The post-hoc timeline reconstruction is already built (`handoff/timeline.py`); `--calibrate` fits its calibration-pending parameters and the entry time on the A1–B1–C1 runs. | As stated in that section. |
