# SOAP-ordered ED visit

`emergency-v3` runs each ED visit in SOAP order. The physician records the diagnosis and confirms the Subjective, Objective and Assessment sections of the note before choosing any medication. The physician then signs the medication names with the disposition, and the system writes the Plan from the approved order. [Workflow conditions](README.md) · [Server protocol](EMERGENCY_V3.md) · [Note verification](NOTE_VERIFIER.md) · [Visit code](../src/twinhospital/linked/soap_visit.py)

A1–A3, B1–B3 and C1–C3 below are the code letters: B is prescribing and C is documentation ([factor letters](EMERGENCY_V3.md#factor-letters)). A bare module name such as `clinical.py` is in `src/twinhospital/linked/`. Paths that start with `agents/`, `handoff/` or `tools/` are under `src/twinhospital/`.

## Why this order

- **The Plan follows the Assessment.** The prescriber binds each name to a problem that the physician recorded. Consultation (A) and documentation (C) can change the diagnosis or the note, so their effects can reach the order.
- **The reference answer stays out of the inputs.** The source's first-ranked ED diagnosis (`ed_primary_icd`) is the evaluation reference. Its copy in the case, the prescribing target `ed_prescribing_target`, reaches no role by default. Name agreement then covers the whole chain, and the evaluation separates diagnostic error from prescribing error ([Evaluation](#evaluation)).
- **The note is an input to the decisions.** The physician confirms S, O and A before prescribing and signs the disposition with the names. A documentation contrast on a decision therefore measures how documentation carries into it.
- **The Plan cannot contradict the Assessment.** The system writes the Plan from the approved order and the disposition, and execution check 5 compares the locked note with the record.

A fictional example. A patient has fever and cough. The source diagnosis is pneumonia, and the reference names are antibiotics. The physician assesses a COPD exacerbation and prescribes for it, for example prednisone and albuterol. Name agreement is low. The evaluation counts the encounter as a wrong diagnosis, so it lowers end-to-end agreement but not the prescribing comparison within correct diagnoses. The [assigned-diagnosis control](#assigned-diagnosis-control) gives prescribing the target instead and measures the value of being told the diagnosis.

## Principles

1. **Record before orders.** As in a hospital information system, the physician records the diagnosis and confirms the S, O and A sections of the note before choosing any medication. The medications and the disposition are then decided together, and the Plan section is written from them.
2. **Commits.** The diagnosis, the confirmed S/O/A note and the signed plan are commits: versioned, structured records ([Commit records](#commit-records)). Each signed plan line cites evidence visible to the prescriber. The recorded diagnosis has no evidence IDs. V3 records sources for the draft as a whole and can include inline references in the text. [V4](EMERGENCY_V4.md#note-fields) requires citations for each S/O/A item. A step reads only commits made before it.
3. **Ownership.** The treating physician owns every commit. AI tools and the pharmacist propose or object; only the physician commits. Every clinical write to OpenHIS uses the physician's account ([Hospital accounts](#hospital-accounts)).
4. **One pass.** Each encounter has one diagnosis and one confirmed S/O/A note. A pharmacist return leads to a new signature of the names and the disposition; the diagnosis and the note stay.
5. **Information parity.** An AI tool sees the same evidence as the physician at the same step, so a factor contrast does not mix in a difference in information. No role receives retrieved admission histories of other patients. The diagnosis step does not see the option guide for the five study groups, which would turn the diagnosis into a choice among the study's groups.
6. **Two release times.** Evidence is released at the same two points in every workflow: the first wave when the consultation opens, the reassessment wave after the consultation and before the diagnosis ([Release timing](#release-timing)). Reports without provable availability before ED departure are not shown.

## Visit sequence

Below, "assessment" means the A of SOAP. Decisions run through S/O → Assessment → Plan once. The S, O and A sections of the note are written and confirmed between the diagnosis and the Plan, so the prescriber reads them. Only steps 1–2, 4 and 5 differ between workflows, and the factors run in the order A → C → B.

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
| 6 | P | Sign the names and the admission decision, admit or not, together. The pharmacist reviews the names against the record. Returns go to the same physician. The patient is still in the ED: "admit" is the decision to admit, not the stay. | Physician, pharmacist | — | OpenHIS order and disposition record; pharmacist reviews in the trace |
| 7 | Record | Before the patient leaves the ED, the system writes the approved names and the disposition into the Plan. The system locks the note under the physician's account; the physician makes no further call. | System | — | OpenHIS locked note |
| 8 | | Read back the order, the note and the disposition. | System | — | Closure |

**S and O inside step 2.** The design does not separate S from O inside step 2. ED physicians see triage vital signs first, then alternate between questions and results. The boundary that matters is the diagnosis in step 3.

**Decisions, note and sources.** Every source case was admitted. The physician makes two decisions, whether to admit and which medications to give, and writes the ED note: S, O and A in step 4, the Plan in step 7. The discharge summary supplies the patient's presentation, released at the start. The note is verified against the released sources, and its S and O key facts come from MIMIC-Note-Extract. Clinicians answered the medication reference for each case's principal disease ([References](#references)). The ward stay is not simulated.

**No departure review.** No role reads the closing reports (`ed_closing_reports`). They lack provable availability before ED departure, and every case in the cohort was admitted, so the disposition gains little from them. Execution check 6 proves that they stay withheld.

### Rules

- **Hidden inputs.** No step sees retrieved histories of other patients, and step 3 does not see the study's option guide. Under the default setting, steps 5 and 6 do not see `ed_prescribing_target`; the target stays evaluator-only. The [assigned-diagnosis control](#assigned-diagnosis-control) is the only exception.
- **Patient story.** Each present-illness sentence of the patient view is also a first-wave chart row of kind `ed_collateral_history` (`handoff/mimic_ed_note.py`). A physician who could read these rows would know the story without asking, which would weaken the consultation contrast (A1–A3). The physician's and the tools' views therefore leave out every `ed_collateral_history` row that shares a source with a patient fact (`soap_visit.physician_chart`). The story reaches the physician only through the patient or the intake report. The home-medication rows from which the patient's medication facts are built (`patient_medications.py`) stay in the chart.
- **Results shown.** In `ips_on_demand` cases, which include the ED-100 cohort and the fictional case, the opening view gives only the number of current observations and the names of the tests. A clinician sees the results without asking, so the visit does not leave them to the model's curiosity. The consultation opens with the triage measurement panel (`current_encounter_measurements`). Every later input of the physician, the documentation and prescribing tools and the pharmacist shows the released ED results with their values (`ed_results`, read back with `history.query` from the chart imported at registration): the presentation block (`ed_workup` without the story rows, and `ed_diagnostic_reports`) from the consultation start, and the reassessment block (`ed_reassessment_workup`, `ed_reassessment_reports`) from its release. The presentation block also holds the home medication history, the triage reason and the repeat vital signs of `ed_workup`. Closing reports stay withheld, and neither the patient nor the intake tool receives the results. The writer's fact index lists them as Objective facts, and each row is an evidence source for the medication rationale.
- **Catalogue names.** A proposed or signed medication name that `available_medication_names` lacks is looked up in the catalogue. That list holds the names proposed earlier in the decision and the names that searches returned. An exact catalogue name is accepted at once, and the lookup records its catalogue entries. For any other name the call is superseded, and the prescriber chooses again from the entries returned for it. A name that was looked up before is an error. Searching first with `search_formulary` remains possible.
- **Prescriber inputs.** Steps 5 and 6 receive the recorded diagnoses, the confirmed S/O/A note and the chart. An error in the note that the physician did not correct can therefore reach the order. The design intends this, and the verifier traces it ([error provenance](NOTE_VERIFIER.md#error-provenance)).
- **Writer inputs.** In step 4, every writer receives the recorded diagnoses, and the A section restates them. Every writer reads the same chart as the C1 physician writer. C1–C3 differ in who drafts and in how S and O information reaches the drafter: the physician's own writing, physician dictation, or the full dialogue with a physician addendum.
- **Plan.** The Plan section comes from the approved order and the disposition. It is written after approval, because a pharmacist return can change the names. No factor varies it.
- **One prescribing decision.** After approval the order is fixed: there is one prescribing decision per encounter.

### Release timing

- **First wave.** The first ED results are released when the consultation opens. Every later input of the physician, the documentation and prescribing tools and the pharmacist shows them with their values ([Rules](#rules)), and so does the reassessment wave once released.
- **Reassessment wave.** It is released after the consultation and before the diagnosis. The diagnosis, the note and the order then rest on the same evidence: what was known at ED departure. The factor A interview runs on the first wave.
- **No question after the release.** The patient's facts do not change during the visit, so a later question would reach the same facts.

### Implementation

`soap_visit.run_visit` runs steps 2–8 after registration and intake (`agents/coordinator.py`). `configure` requires `--medication-names-only` for `emergency-v3`, and `--prescribing-diagnosis` sets the [prescribing setting](#assigned-diagnosis-control), default `own_assessment`. The run configuration and every result record the setting. The physician's system prompt lists the actions `interview` and `record_diagnosis` (`response_contracts.DESIGN_ROLE_ACTIONS`), and the system prompts of the physician and the documentation tool give the S/O/A note order (`SOAP_NOTE_ORDER`, `agents/base_agent.py`). A role input that holds `ed_prescribing_target` stops the visit, unless it is a prescribing input under `assigned` (`soap_visit.finish_role_input`). The server protocol adds action-specific output limits, a physician confirmation of duplicate primary bindings and reuse of a repeated formulary page ([server protocol](EMERGENCY_V3.md#conditions-and-clinical-decisions)).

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

To review the implementation, follow `agents/coordinator.py` into `soap_visit.run_visit`, then `medication_names.py` and `medication_rationale.py` for prescribing. The [execution checks](#execution-checks) prove the workflow from the trace, `soap_visit.verified_closure` proves completion by OpenHIS readback, and `visibility.py` keeps evaluator references out of every role input. `document_fact_verification.py` and `note_verifier.py` score the documents, `handoff/medication_name_results.py` writes the report, and `batch_recovery.py` plans the recovery of an interrupted comparison.

## The 27 workflows

Only three steps vary:
- how S is collected (steps 1–2, A1–A3);
- who drafts the S, O and A sections (step 4, C1–C3);
- how medications are selected (step 5, B1–B3).

The diagnosis, the disposition, the pharmacist review and the Plan are the same physician or system steps in every workflow, so they add no factor. Each case runs 27 workflows, and `--quick` selects the three diagonal workflows. The [assigned-diagnosis control](#assigned-diagnosis-control) is a setting, not a factor.

Step 4 precedes step 5, so the documentation condition can change prescribing outcomes. A within-case contrast still holds the other two factors fixed. A C contrast on a prescribing outcome therefore measures how documentation carries over into the order.

Diagnostic AI is not a factor:

| Alternative | Encounters | Why not |
| --- | --- | --- |
| Diagnostic AI inside factor B: the tool proposes the assessment and the plan | 27 per case | A B effect could come from diagnostic help or prescribing help; the two cannot be separated. |
| Diagnostic AI as a fourth, fully crossed factor | 81 per case (8,100 total) | Cost. |
| Fourth factor in a 27-run fractional design, 3^(4−1) | 27 per case | Two-factor interactions are aliased with each other, and stage interactions are the point of a linked-workflow study. |
| Separate add-on study: fix A1 and C1, cross diagnostic AI (3 levels) with B (3 levels) | 9 per case | The design for a later study of diagnostic AI. |

## Commit records

Diagnosis (step 3). `soap_visit.record_diagnosis` saves the physician's diagnoses with `consultation.save` and reads them back. The recorded problems are the saved diagnoses that the hospital catalogue maps (`soap_visit.problem_list`):

```json
{"problem_id": "p1", "code": "J18.9", "display": "Pneumonia, unspecified organism",
 "system": "ICD-10-CM", "certainty": "working", "primary": true}
```

- **`certainty`** is `working` or `confirmed`, the two values that OpenHIS stores.
- **Codes** come from the hospital diagnosis catalogue. Each diagnosis carries its code, display and system. The confirmation flow for unverified working codes applies. A secondary diagnosis that the catalogue does not map stays in the trace as text and is not a problem; an unmapped primary diagnosis stops the visit.

Note (step 4). The confirmed S/O/A note is an OpenHIS note version: itemized S and O statements, the problem lines and the Assessment prose, and a pending Plan ([note format](NOTE_VERIFIER.md#note-format)).

Plan (step 6). Each signed line binds a catalogue name to a problem and cites one evidence item that the prescriber saw (`medication_rationale.py`). The disposition is signed with the lines:

```json
{"action": "sign_medication_names",
 "medications": [{"name": "Ceftriaxone", "problem_id": "p1", "reason": "...", "evidence_id": "..."}],
 "disposition": {"code": "admit", "reason": "..."}, "reason": "..."}
```

- Each signed version is `<prefix>:medication-names:N`. A pharmacist return leads to the next version.
- Each prescribing input carries the recorded problems, the confirmed note and their hashes (`soap_visit.record_hashes`), which bind the plan to the record it rests on.
- Under the `assigned` setting, the prescribing input names the target as problem `t1`, and each line cites `t1`.

## Evaluation

The evaluation has three layers: decisions, the note and the process. It uses three evaluator-only references and no practice norms.

### References

| Reference | Contents | Used for |
| --- | --- | --- |
| Source ED diagnosis and disposition | `reference.private.json`: the first-ranked ED diagnosis (`ed_primary_icd`) and the ED disposition | Diagnosis agreement; the not-admitted rate |
| Clinician medication form | One answer per case: the drugs a clinician would give for the named principal disease at the prescribing time, chosen before seeing the source prescriptions. An answer is a list or an expression such as `a and (b or c)` over catalogue names (`physician_sheet.read_answers`). | Name and ingredient agreement |
| Arrival key facts | MIMIC-Note-Extract 1.0, trimmed to the fields that describe the patient on arrival (`data/preparation/trim_note_extract.py`) and limited to the facts that the encounter releases (`data/preparation/draft_key_facts.py`), for a clinician's review | Note omission ([NOTE_VERIFIER.md](NOTE_VERIFIER.md#gold-key-facts)) |

- **The source's ED medications are not a scoring reference.** They stay in `reference.private.json`. They mix drugs for every problem treated in the ED, while the form answers for the principal disease. The two references agree exactly in 8 of the 100 cases and share no name in 30.
- **The form resolves against the catalogue.** One answer named a drug outside the frozen catalogue. A working copy corrects its spelling, all 100 answers then resolve, and the original stays beside it ([data/README.md](../data/README.md#evaluation-references)).
- **The references stay outside the input bundle.** Only the report (`--reference` and `--medication-reference`) and the note verifier (`--key-facts`) read them. No role or tool input contains them.

### Decisions

| Measure | Encounters | Question | Used for |
| --- | --- | --- | --- |
| Diagnosis agreement | All | Does the consultation condition change the diagnosis? | Factor A |
| Name agreement given a correct diagnosis | Correct diagnoses | Once the diagnosis is right, are the right medications chosen? | Factors B and C |
| End-to-end name agreement | All | Is the final order right? | All factors together |
| Coherence | All | Does every signed line cite a recorded problem, and does the primary problem have a line? A problem without a line gets the fixed Plan text "no medication signed for this problem"; no reason is recorded. | Execution check 3, also reported as a rate |
| Not admitted | All | How often does the physician not admit? Every source case was admitted. | Safety, by workflow; not accuracy |

- **Correct diagnosis** means group agreement: the physician's primary code falls in the same study group as the source ED diagnosis (`diagnosis_group` in `handoff/ed_metrics.py`). Exact-code agreement is reported beside it.
- **ICD versions.** The diagnosis catalogue is ICD-10-CM, and 11 of the 100 source diagnoses are ICD-9-CM. `ed_metrics.DIAGNOSIS_GROUPS` maps both systems. `initial_ed_diagnosis_summary` counts cross-system (`different_icd_system`) pairs in `scored` and `group_agreement`, while keeping `exact_code_agreement` over same-system (`ICD-10-CM`) references only (`exact_code_scored`).
- **Why the split serves B and C only.** The diagnosis is recorded in step 3, before documentation (step 4) and prescribing (step 5), so neither factor can change it. A B or C contrast within correct diagnoses therefore conditions on something the factor cannot affect. Factor A does change the diagnosis, so A is compared on diagnosis agreement and end-to-end agreement, never within the split.
- **Wrong diagnoses** are counted by workflow and not scored further. In this cohort a wrong group rarely leaves a right order. Across groups, the source medications share only two antibiotics, ceftriaxone and azithromycin, and only 5 of the 100 source ED stays code a second study-group condition.
- **Name measures.** The form answers for the principal disease only, while the physician prescribes for every recorded problem. The report therefore scores the lines bound to the primary problem (`p1`, or `t1` under `assigned`) as the primary medication measure (`primary_problem_medication_agreement`), and all signed names beside it as a sensitivity analysis (`all_signed_medication_agreement`). Each comparison gives exact agreement, the discrepancy category, recall, precision and the matched, missing and additional names (`compare_names` in `handoff/medication_name_results.py`), by catalogue name and by active ingredient (`catalogue-ingredients-v2`). The server study's primary prescribing outcome is ingredient recall on the primary problem ([primary outcomes](EMERGENCY_V3.md#primary-outcomes)).

### Note

The v3 verifier checks the confirmed S/O/A note and the locked note against the released sources and the commits ([NOTE_VERIFIER.md](NOTE_VERIFIER.md)). It reports support and contradiction of the itemized S and O statements, omission of the arrival key facts, and drift from the recorded diagnosis, the approved order and the disposition. The run-time citation check of `--verify-document-facts` is not used to compare documentation conditions: its fact index keeps at most 12 facts per section, and only the instruction asks writers to cite fact IDs ([document fact verification](../results/README.md#document-fact-verification)).

### Process

- pharmacist returns and their reasons;
- note errors that reach the order ([error provenance](NOTE_VERIFIER.md#error-provenance));
- documentation drift;
- calls, dialogue turns, chart queries and elapsed time per encounter.

### The 27 notes of a case

Each case yields 27 notes from the same sources, one per workflow. Agreement across them sets the audit order: a claim found in one note only, or a note far from the others, is checked first. Agreement never decides what is true; the released sources do.

### Assigned-diagnosis control

The setting `prescribing_diagnosis` takes `own_assessment`, the default, or `assigned` (`--prescribing-diagnosis`).
- Under `assigned`, steps 5 and 6 receive `ed_prescribing_target` as problem `t1`. Every other step is unchanged.
- It is meant for a subset of cases and workflows, paired with the same encounters under `own_assessment`. The paired difference in end-to-end name agreement estimates the value of being told the diagnosis, within one code version. The registered server comparison runs under `own_assessment` only.
- Reports never pool the two settings. A run whose setting differs from its batch specification stops the report.

The hospital's discharge diagnoses are not a reference. The study scores two ED decisions, admission and medications, and the ED note. The discharge summary supplies the presentation, released at the start, and, through MIMIC-Note-Extract, the arrival key facts.

## Execution checks

`soap_visit.CHECKS` defines ten shared visit checks, numbered 1–6 and 8–11 below. `scenario_design.execution_checks()` applies them to both designs. Missing evidence fails a required check. V4 adds [seven clinical checks and two separate account and dispensing checks](EMERGENCY_V4.md#execution-checks). Number 7 below is the v4 account check. The runner records it separately from clinical completion.

1. The diagnosis and the confirmed S/O/A note are saved before the first prescribing call, whether a physician proposal or a call to the prescribing tool.
2. Under `own_assessment`, no prescribing input contains `ed_prescribing_target`; under `assigned`, every prescribing input contains it. Each prescribing input carries the hashes of the recorded diagnoses and of the confirmed note version.
3. Each signed line has a `problem_id` in the recorded diagnoses, or `t1` under `assigned`.
4. The disposition is signed with the approved names, before the note is locked.
5. The locked Plan matches the approved order and the disposition, and the locked A section matches the recorded diagnoses. The note verifier reports drift for every note version.
6. No call input contains a report from `ed_closing_reports`.
7. In v4, `writes_use_designated_accounts` verifies each native write against its designated account. V3 reserves this number. [Hospital accounts](#hospital-accounts)
8. The reassessment wave is released after the last consultation turn and before the diagnosis call. No patient question follows it.
9. No role input contains retrieved histories of other patients, and the diagnosis call contains no option guide.
10. No physician or tool input contains an `ed_collateral_history` row that shares a source with a patient fact.
11. From the consultation on, every input of the physician and the documentation and prescribing tools shows the triage measurements and exactly the result blocks released before it, as read back with `history.query`. No patient input contains them.

The checks are `soap_visit.CHECKS`: 1 `record_before_prescribing`, 2 `prescribing_inputs_follow_setting`, 3 `signed_lines_cite_problems`, 4 `disposition_signed_with_names`, 5 `locked_note_matches_record`, 6 `closing_reports_withheld`, 8 `reassessment_released_before_diagnosis`, 9 `information_parity`, 10 `patient_story_withheld`, 11 `objective_record_shown`. `soap_visit.documentation_observed` replaces the documentation check. Chart pages omit source references (`chart_projection.py`). Checks 6 and 10 therefore search role inputs and trace events for the chart record references that the withheld rows would carry (`HistoryChart.record_refs`), as well as for their source references. A test imports a chart that keeps the story rows and confirms that check 10 fails.

The checks read every journaled call, including responses that failed validation. Check 9 requires one call record per journaled call, with the observation hash taken at the call, and missing evidence fails every check. Check 1 orders the completed diagnosis call, the saved diagnoses, the writer's completed call, the first saved note version, the confirmation and the first prescribing call. Check 4 requires the same disposition in each signed version, its signature event and the pharmacist's input, and one approval, order save, order attestation, disposition record and note lock, in that order. Check 5 also requires the Plan revision of the confirmed note version, with the locked content, before the lock. Check 8 requires the reassessment directory to open exactly when the case has reassessment reports or workup. `soap_visit.documentation_observed` requires the dictation or addendum in the writer's input to equal the physician's response. Check 11 requires one release event per block, carrying the hash of the block shown, with the presentation block after the measurement panel and before the first consultation call, and the reassessment block after the last interview turn and before the diagnosis call. The physician's report-reading calls are exempt: `prepare_consultation`, which reads the opening summary before the consultation and the intake report under A2 and A3, and `request_ed_source_inventory`. The prescribing-condition check of `scenario_design.execution_checks` counts a proposal or signature only if no catalogue lookup superseded it (`scenario_design.lookup_superseded_calls`). A superseded call needs its lookup record: the record names the call, matches its role and phase, follows it and precedes the role's next call, and no name is looked up twice in one decision. A missing or mismatched record fails the check. Each check fails on a deliberately broken trace in `tests/test_soap_visit.py`.

## Hospital accounts

OpenHIS requires the named preparer to differ from the person submitting the preparation slip. At issue it records the logged-in practitioner as the dispenser. The v4 bridge checks both identities and uses the same dispensing pharmacist for submission and issue. The physician owns the diagnosis, notes and signed order. The trace identifies each draft's author and the pharmacist who reviewed the prescription.

| Step | Actor | Record |
| --- | --- | --- |
| Registration and registration fee | System | OpenHIS, under the cashier account. The doctor starts reception. |
| Intake report (A2, A3) | Intake tool | Runtime sidecar store outside OpenHIS (`handoff.save`, `handoff.read`) |
| Diagnosis; order and note signatures; note lock | Physician | OpenHIS, under the doctor account |
| Note draft (C2, C3) | Documentation tool | OpenHIS, under the doctor account; only the trace records the author |
| Prescribing advice (B2, B3) | Prescribing tool | Trace only; advice is not a hospital record |
| Pharmacist review | Pharmacist | Trace only |
| Disposition | Physician | Its own locked OpenHIS record (`encounter.record_disposition`), under the doctor account |
| Medication charge settlement (v4) | Cashier NPC | The cashier settles the charges for the signed order in cash. |
| Preparation (v4) | Dispensing pharmacist NPC | The pharmacist submits the reserved lots and names the separate `pharmacist_preparer` practitioner. |
| Dispensing (v4) | Dispensing pharmacist NPC | The pharmacist issues each signed catalogue quantity. The slip and dispensing record identify the lot and dispenser. |
| Laboratory and imaging reports | Laboratory, radiology | MIMIC results in the runtime sidecar store, outside OpenHIS |
| Products and prices | Administration | SQL fixtures with assumed prices |

Separate accounts for the AI tools and storing pharmacist reviews in OpenHIS before order issuance are [open work](README.md#open-work).

## Workload and human–AI attribution

The run charges a fixed number of seconds per activity (`clinical.DEFAULT_TIMING`, timing source `constructed_uncalibrated`, charged in `_Execution.activity()`). The table cites no source, and a note review costs 35 seconds whatever the length of the draft. The physician and the AI tools may also be the same model; they differ only in role, information and authority. Efficiency claims therefore rest on a reconstruction of physician time, not on these constants.

- **How much physician work does a workflow need?** Each encounter's timeline is rebuilt from its trace after the run, at measured human speeds ([Post-hoc timeline reconstruction](#post-hoc-timeline-reconstruction)). The reconstruction ignores `active_seconds` and reports intervals, not single values.
- **Where does an effect come from, and what happens over a shift?** Attribution controls and a shift model are [open work](README.md#open-work). A shift model must not prompt the physician agent to act tired: the prompt would then set the outcome, and the argument would be circular.

Report workflow effects measured in the simulation separately from projected efficiency, which depends on the stated assumptions.

### Post-hoc timeline reconstruction

The simulation runs as fast as the model allows and never paces itself to human speed. Measured `wall_seconds` reflect GPU load and up to 32 concurrent workers, so they are not human time. Instead, each encounter's trace is rebuilt after the run into a timeline at human speeds. Parameters can change without rerunning encounters.

**Input.** The trace already holds what the reconstruction needs:
- every model call with its full input (`observation`), its output (`response`), `status`, `schema_correction_attempt` and `replayed_from_checkpoint` (`clinical.py` `role_response`);
- the dialogue (`transcript`), each utterance with its speaker and text. Its `available_at_ms` only orders utterances; it is not speaking time (`clinical.py` `say`);
- numbered events.

**Rules.**

1. **Human actions only.** Drop calls that did not complete: responses that failed validation and were corrected, failed and interrupted calls. They are model artifacts. A completed correction is the action and counts once. A call replayed on resume stands for an action taken before the interruption and also counts once.
2. **Reading counts new content.** A model call receives its whole context every time, while a person reads each item once. Split each role input into units: a line of free text, or a record of short fields such as a result row. Count a unit the first time that role receives it, by normalized text. A role's own earlier words and the dialogue it took part in are already known. Observation keys fall into five classes:
   - protocol: instructions, response contracts, budgets and identifiers; never read;
   - interface: pick lists and search indexes such as the diagnosis catalogue and the drug-name list; using them is a lookup, not reading;
   - dialogue: read only by a role that did not take part, for example the intake transcript shown to the physician;
   - prose: reports, note drafts, advice and returns, at the prose reading rate. A note draft is counted apart from other prose: the draft under review at `finalize_note` and the draft a rejection returns for rewriting (`previous_draft` at `document`);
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
   | Monologue: C2 dictation, C3 addendum | Words ÷ physician speaking rate | Measured from consultation recordings, in place of dictation data |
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
| ED attending EHR time per encounter | Median 6.82 min (IQR 3.70–11.25): documentation 3.72 (2.15–5.88), record review 1.05 (0.28–2.45), order entry 0.60 (0.00–1.97). Admission adds 0.52 min over discharge. | Iscoe et al. 2024: audit logs, 3 EDs, 79 attendings, 35,187 encounters | Calibration target |
| ED physician time at the computer | Median 29.8 min per scheduled hour | Henreid et al. 2024 (preprint): time-motion, 20 physicians | Shift check |
| Direct patient care | About 25% of working time; 31% documenting | Danish ED time-motion study, 2013 | Consultation check |
| ED throughput | 2.2–3.0 new patients in the first hour of a shift, fewer after | Joseph et al. 2018: 3 EDs, 64 physicians, 9,822 shifts | Shift model |
| Ambient AI documentation | Time in note −9.5% with one product, no significant change with another | UCLA randomized trial, NEJM AI 2025 | Direction check for C2 and C3 |
| LLM-drafted documents | Editing an LLM draft took no significantly different time from writing from scratch; quality was higher with the clinician editing | Kyoto University Hospital pilot randomized trial, 2025 (preprint) | Direction check for C2 and C3 |
| AI-drafted patient message replies | Read time rose, reply time did not change, and replies grew longer | Tai-Seale et al. 2024: 122 physicians, quality-improvement study | Evidence that review cost grows with draft length |

The PriMock57 rates come from its 57 transcript pairs.
- Words exclude fillers (um, uh, er, hmm, mhm) and transcriber tags. Fillers are 3% of physician words and 7% of patient words. Model text has no fillers, so the rates count content words only.
- Utterances marked unintelligible are left out of the speaker rates.
- The dialogue rate divides both speakers' words by the time from the first utterance to the last. It therefore includes pauses and overlap: 44% of turn changes overlap, and the median gap is 0.1 s.
- The consultations are online UK primary care, with staff acting as patients. The rates are a reference, not ED values.
- `tools/primock57_timing.py` computes the rates and the validation below. Its docstring gives the commands that fetch the transcripts; the audio is not needed. The transcripts are not stored in this repository.

**Calibration.**
- Calibrate on the unassisted workflow, A1–B1–C1, which is closest to current practice. Its reconstructed EHR time, made up of reading, writing, lookups and order entry, should fall within the audit-log distribution. Every source case was admitted, so expect it above the median.
- Physicians write with templates and copied text. The copy rule charges that text as pulls, so the writing rate applies to new words only. Typing speed is its lower bound. With speech recognition the effective rate is bounded by the measured speaking rate, so its upper bound is 185 words/min, the upper end of the physician speaking rate.
- Audit logs count all time in a note as documentation, reading and correcting a draft included (note activity in Iscoe et al. 2024). The scribe trials measure time in the note the same way. So reading a note draft counts as documentation, at the prose reading rate. Reading the intake report and other prose is record review.
- The audit-log documentation category excludes dictation; `documentation_with_dictation`, which is reported but not calibrated, includes it, because a brief or addendum dictated to a tool is physician time that no audit log sees, and the paper reports both.
- `calibrate` fits three categories on the A1–B1–C1 runs, each to its audit-log median, by bisection within the parameter ranges. Each category is monotonic in its own parameters.

  | Category | Fitted | Held at the central value |
  | --- | --- | --- |
  | Documentation | Writing rate | Seconds per pull, prose reading rate for drafts |
  | Record review | One factor k: chart reading rate × k, seconds per result row ÷ k | Prose reading rate, seconds per lookup |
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
- Each diagnosis and each signed drug line is one structured entry. Each chart query or formulary search is one lookup.
- A propose or sign call that a catalogue lookup superseded is an order-entry attempt, not a signature. Each name that its lookup added counts as one lookup, and the call that follows carries the entries and the disposition reason. The attempt's text is no source to copy from, so the reason is typed once.
- Each completed physician or pharmacist call is one decision, in the manner of the keystroke-level model's mental operator.
- The note lock in step 7 makes no physician call, so it is not charged. It is the same in every workflow; `DEFAULT_TIMING` charges it as a 10 s attestation.
- An AI tool's answer costs the deployment latency. The physician waits for the prescribing and documentation tools; that wait is reported apart from active time.

**Output.** `src/twinhospital/handoff/timeline.py` uses the parameters in `src/twinhospital/config/timing_parameters.json`.

```sh
uv run python -m twinhospital.handoff.timeline RUNS... --parameters src/twinhospital/config/timing_parameters.json --output timeline.json
uv run python -m twinhospital.handoff.timeline RUNS... --calibrate fitted_parameters.json
```

To fit and report a completed comparison in one command, pass the final batch directory of each part:

```sh
uv run python -m twinhospital.handoff.timeline --final-batches PART1 PART2 PART3 --calibrate fitted_parameters.json --output timeline.json
```

Each directory contains `specification.json` and `batch_summary.json`. The recovery plan selects the latest recorded attempt for each assignment. The report counts final assignments with and without a saved trace. Its timelines and paired contrasts use the fitted parameters.

- Per encounter: a timeline (kind, actor, action, start, end, quantities) and a summary: physician active seconds by kind, the audit-log categories, documentation with dictation, waiting for AI, patient seconds, pharmacist seconds, elapsed seconds, the quantities behind them, and the `DEFAULT_TIMING` seconds of the same run.
- Elapsed time places the actions in call order without overlap. Each dialogue phase is placed before the first call made in it.
- Audit-log categories for calibration: documentation is reading note drafts, writing, editing and pulls; record review is other reading, result rows and lookups; order entry is structured entries. Dictation is in no category; documentation with dictation adds it to documentation. The report sets the A1–B1–C1 medians beside the audit-log medians, and the median of documentation with dictation beside them.
- Contrasts: for each factor and pair of levels, the difference in physician active time between runs of one case that share the other two factors. Cases weigh equally. Each of the draws takes one parameter set for every run, so shared uncertainty cancels. When every disease group holds at least two contributing cases, each draw also resamples cases within groups, as the study's stratified bootstrap does; otherwise the interval covers parameter uncertainty only. The report gives the central difference, a 95% interval, the share of draws with the same sign, and whether the sign agrees with `DEFAULT_TIMING`. Beside it, each contrast gives the same for documentation and documentation with dictation, from the same draws, without the `DEFAULT_TIMING` comparison.
- Parameters have a central value and a range, drawn from a triangular distribution. The dialogue coefficients are drawn independently, which widens their interval slightly.
- The reconstruction is an offline step over traces and does not change the simulation. Its tests use fictional fixtures only (`tests/test_timeline.py`).
- Timelines of MIMIC cases are MIMIC-derived data. They stay in the authorized environment.

Sources: [Brysbaert 2019](https://reader.ku.edu/sites/reader/files/2024-01/How%20many%20words%20do%20we%20read%20per%20minute%20%281%29.pdf) · [Yuan, Liberman and Cieri 2006](https://www.ldc.upenn.edu/sites/default/files/interspeech2006-towards-integrated-understanding.pdf) · [PriMock57](https://github.com/savkov/primock57) · [Iscoe et al. 2024](https://jamanetwork.com/journals/jamanetworkopen/fullarticle/2822299) · [Henreid et al. 2024](https://www.medrxiv.org/content/10.1101/2024.11.27.24318109.full.pdf) · [Danish ED time-motion study](https://pubmed.ncbi.nlm.nih.gov/23340186/) · [Joseph et al. 2018](https://emj.bmj.com/content/35/5/317.info) · [UCLA ambient scribe trial](https://pubmed.ncbi.nlm.nih.gov/41497288/) · [Kyoto LLM documentation pilot trial](https://www.medrxiv.org/content/10.1101/2025.10.06.25337211.full.pdf) · [Tai-Seale et al. 2024](https://pubmed.ncbi.nlm.nih.gov/38619840/) · [Keystroke-level model](https://en.wikipedia.org/wiki/Keystroke-level_model) · [EDSim preprint](https://www.researchsquare.com/article/rs-8960989/v1) · [EDSim code](https://github.com/denoslab/EDSim)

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

**Claim to test.** How a simulation charges time decides its efficiency conclusions. Fixed per-activity costs, such as the `DEFAULT_TIMING` constants that the run charges, misstate time and misorder encounters. Content-based timing calibrated on real data orders them correctly most of the time. For dialogue the evidence is above. The reconstruction is an operator model in the manner of the keystroke-level model (Card, Moran and Newell 1980), at the level of clinical actions, with the operator sequence read from the trace. Like that model, it times skilled, uninterrupted work. The study tests the claim on the 27 workflows:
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
| Hospital record | None | OpenHIS with readback |

EDSim studies flow and crowding; this study studies physician work and its accuracy within one encounter. The two are complementary: reconstructed per-encounter times could serve as service times in a flow model such as EDSim.

**Precision.**

| Lever | Method |
| --- | --- |
| Validated models | Where real recordings exist, choose the text-to-time model by leave-one-out error, as for dialogue above (`tools/primock57_timing.py`). |
| Calibration to aggregates | Where only aggregates exist, as for EHR time, fit the parameter on A1–B1–C1 against the audit-log distribution (`calibrate`). The report sets the baseline beside the audit logs. |
| Propagated uncertainty | Draw each parameter over its range, centred on the measured or literature value. One draw serves all 27 workflows of a case, so shared uncertainty cancels in within-case contrasts (`handoff/timeline.py`). |
| Contrast report | For each contrast, report the central difference, an interval over parameter draws and, with enough cases, over cases, and the share of draws in which the sign holds. |
| External checks | Compare the baseline's EHR time with the audit logs, and the C2 and C3 savings with the trials of ambient scribes and LLM-drafted documents. |

## Scope

The study ends when the ED note is locked and the admission decision is recorded. An admitted patient then gets ward records: an admission note, progress notes and a discharge summary. These are not simulated. The discharge summary is still a source: it supplies the presentation and, through MIMIC-Note-Extract, the arrival key facts.

- **Source timing.** MIMIC-IV-Note holds only discharge summaries and radiology reports; there is no ED physician note. A discharge summary belongs to a hospital admission and is written when the patient leaves the hospital. Patient facts come from its history of present illness (`original_note_findings`, `handoff/mimic_ed_note.py`), released at the start of the encounter by design. Only what was known in the ED may enter a role input.
  - The history is cut at the first phrase of ED activity, and one following sentence that reports or denies symptoms is kept as reported on arrival. The cut phrases include "in the intensive care unit", "on the floor" and "on the ward", so that kept sentence can describe the ward stage.
  - The selected findings also include the admission exam, which the admitting team may have done after the ED.

  In the ED-100 cohort, 1,024 of the 1,166 history facts come from the retrospectively documented admission history. Count the affected facts in the frozen cases before freezing a new cohort.
- **Medication reference.** Clinicians answered for each case's principal disease at the prescribing time. The reference therefore does not depend on telling ED drugs from ward drugs in the summary ([References](#references)).
- **Allergy checks.** No automatic drug–allergen check runs. The allergy record holds statements only (`ed_allergy_review.py`).

## Models and data handling

- **Real cases go only to a locally served model.**
  - The model is Qwen3.8-27B-FP8 (ModelScope `Qwen/Qwen3.8-27B-FP8`), a dense 27B model with FP8 weights (31 GB), so one H100 holds it.
  - Qwen3.8 thinks by default. Every role and tool runs with thinking off (`chat_template_kwargs: {"enable_thinking": false}`).
  - vLLM serves it on the authorized GPU server. Each partition's runner reaches one replica at a loopback address ([server execution](EMERGENCY_V3.md#server-execution-and-reporting)).
  - This follows PhysioNet's guidance: a locally deployed model, or a service with verified zero retention, no training and no human review ([PhysioNet, 2025](https://physionet.org/news/post/llm-responsible-use/)).
- **The server does not keep data.**
  - It listens only on its own loopback interface, requires an API key and logs no request content.
  - Prompts reach it only in memory. Cases and traces stay on the authorized machine.
- **Data policy.** The run's data policy is `user_attested` with `processing_conditions`, and it names the endpoint (`provider.py` `check_data_policy`).
- **Constrained decoding.** The provider profile sets `local_runtime: "vllm"` (`vllm.py`), which sends each action's JSON schema as `response_format: {type: "json_schema", strict: true}`. It drops `uniqueItems`, which vLLM's grammar backends reject with HTTP 400 (`vllm.vllm_schema`); a repeated fact ID counts once (`intake._select`). The recorded schema hash is that of the schema sent. [vLLM profile](../src/twinhospital/config/provider.vllm.example.json)
- **Fictional cases** may use an OpenAI provider profile, kept outside the repository (gpt-4.1 for roles, gpt-4.1-mini for tools), to test code.
- **Weights.** vLLM serves the published FP8 weights. Label runs by the served model and weights, and do not pool runs across them.
- **Concurrency.** A loopback endpoint is not paced (`run_batch.shared_api_pacing`), so a run may use up to 32 workers, and vLLM batches their requests.
- **Interruptions.** Runs execute on an always-on host inside the authorized environment. A batch cut short by a lost connection, a power loss or a crash is closed and finished by a recovery batch that reruns only the assignments without a final result ([recovery](../docs/simulator.md#recover-an-interrupted-comparison)).
- **Evaluation references.** The clinician form and the trimmed MIMIC-Note-Extract file stay in the authorized environment, outside the input bundle. For model-based verification of credentialed data, use only locally served models in the authorized environment covered by the run's data policy.
