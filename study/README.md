# Clinical workflow design

TwinHospital crosses three consultation conditions, three prescribing conditions and three documentation conditions. The full design assigns every source case to each of the 27 combinations. The letters below are the code letters. The server study's analysis plan and the paper letter documentation B and prescribing C, in visit order ([factor letters](EMERGENCY_V3.md#factor-letters)). In every assignment, the same treating physician follows the patient from consultation through the final note. Each assignment has a fresh encounter and separate role contexts.

## Consultation

| Condition | Workflow |
| --- | --- |
| A1 · Direct consultation | The physician interviews the patient directly. |
| A2 · Report before consultation | The patient completes AI intake. The physician reads the report before starting the consultation. |
| A3 · Report during consultation | The patient completes AI intake. After the standard opening exchange, the physician chooses a follow-up question, hears the patient's answer, then reads the report. |

Both assisted conditions use the standard opening followed by a physician-selected question. The intake report is available at that choice in A2 and is released after the answer in A3.

## Prescribing

| Condition | Workflow |
| --- | --- |
| B1 · Physician decision | The physician selects a nonempty prescription after reviewing the eligible evidence and signs it. |
| B2 · AI draft | AI proposes a regimen using the available evidence. The treating physician selects and signs the prescription. |
| B3 · AI feedback | The physician proposes a regimen for AI review, considers the feedback, and signs the prescription. |

All three conditions use one prescribing decision and the same hospital formulary. The pharmacist reviews every signed version. The same physician resolves the concerns on each return, validates the complete prescription, and signs it again. OpenHIS receives only the approved names; the reviews and returned versions stay in the trace. [Condition definitions](../src/twinhospital/linked/scenario_design.py)

## Documentation

| Condition | Workflow |
| --- | --- |
| C1 · Physician writing | The physician drafts and confirms S/O/A. |
| C2 · Physician dictation | After diagnosis the physician dictates a summary. AI drafts S/O/A from the summary and permitted records. The physician reviews the draft, edits it if needed and confirms it. |
| C3 · Encounter transcript | AI drafts S/O/A from the physician–patient dialogue, permitted records and the physician's addendum. The physician reviews the draft, edits it if needed and confirms it. |

### Documentation inputs

The documentation tool in C2 receives only the physician's dictation and the permitted chart fields. C3 gives the tool the complete consultation transcript and the same chart fields. The physician can add an examination finding that was not spoken aloud. The addendum can be empty. Both workflows model accurate transcription using text. In all three conditions, after pharmacist approval the system writes the Plan from the signed order and disposition and locks the note under the physician's account.

The simulator records the physician's dictation (`clinical_brief`, workflow `brief_to_note`) or addendum (`clinical_addendum`, workflow `postvisit`), the source policy (`documentation_source_policy`), draft versions and the signed note. Dictation, supplementation, review and editing contribute to physician workload. The v3 verifier scores the first complete note against the evidence available to its writer and the locked note against the evidence available to the signing physician. Each version retains its own numerator and denominator.

Gładysz et al. (2026, workflows 3–4) describe clinician dictation and full-encounter recording as separate workflows. Palm et al. (2025) evaluate the quality of initial clinical notes.

## Matched comparisons

One assignment is one source case under one three-stage configuration. Stage comparisons pair the same source case and hold the other two conditions fixed. For example, compare A2–B3–C1 with A3–B3–C1 to see how the timing of the intake report changes the physician's questions and any later rework. The name-based report computes within-case contrasts. [Measures](../results/README.md#emergency-department-study)

## Emergency-v3

The [server protocol](EMERGENCY_V3.md) freezes the 27 conditions, action-specific response limits, physician confirmation for duplicate primary bindings and bounded formulary-page reuse.

| Step | Recorded workflow |
| --- | --- |
| Consultation (A1–A3) | The interview ends without a diagnosis. The reassessment results are then released, and the physician records the diagnosis alone. Chart queries are allowed; patient questions are not. |
| Documentation (C1–C3) | The writer drafts S and O as itemized statement lists (`list[string]` per heading) and A as prose before prescribing, and the physician confirms them. The C2 dictation and the C3 addendum follow the diagnosis. The application renders the bulleted sections, the recorded problems and a pending Plan. |
| Prescribing (B1–B3) | Every proposal and signature binds each name to a recorded problem, or to the assigned diagnosis under `--prescribing-diagnosis assigned`. The physician signs the names and the disposition, admit or discharge, together. The pharmacist reviews them against the recorded diagnoses and the confirmed note. |
| Plan and lock | After approval, the system writes the Plan from the approved order and the disposition, and the note is locked. The physician makes no further call. |

The physician's chart leaves out the rows that repeat the patient's story and the reports from ED departure. From the consultation start, every input of the physician, the documentation and prescribing tools and the pharmacist shows the triage vital signs and the released ED results with their values; the reassessment results join them when the interview ends. The intake tool and the patient see none. No role receives other patients' histories, and the diagnosis step does not see the option guide. `--prescribing-diagnosis assigned` is the control setting. It prescribes for the assigned ED diagnosis instead of the recorded diagnoses ([assigned-diagnosis control](SOAP_WORKFLOW.md#assigned-diagnosis-control)).

## Emergency-v4

The same 27 conditions run with cited note items. Each heading grows with the relevant facts documented for that encounter. C1 uses the physician's visible dialogue and chart. C2 uses a cited brief and the chart. C3 uses the dialogue, a cited addendum and the chart. The physician reviews each item against its sources. Medication proposals, signatures and pharmacist concerns carry their own citations. The analysis plan is not yet written. [Design and execution checks](EMERGENCY_V4.md)

| Stage | What the trace records |
| --- | --- |
| Interview | Repeat detection includes the opening questions. In MIMIC encounters the patient can report home medications once reconciliation rows are released. A partial answer remains unresolved even when it includes an allergy history. |
| Evidence | Opening-summary citations retain source status and cutoff. In C2 the physician can cite the entire dictated brief during review. |
| Review | The physician can edit items and must explicitly confirm the note. An edit that leaves the saved note identical retains its version. Diagnoses and codes stay fixed. The reviewer records disagreements in the reason. |
| Prescribing | In B3 the AI tool reviews the proposed names and the physician's initial rationale. The physician signs each version before the pharmacist reviews it. |
| Pharmacy | After verified clinical closure, v4 settles charges and dispenses by default. The report separates clinical closure, completed dispensing and account verification. |

In a comparison that adopts the result-field amendment, retain every terminal outcome from the original release. Record the release used for each batch. If the study adopts `v4_note_item_cutoff_v1`, distinguish requests to shorten fields at the decoding limit from physician edits to a saved note. Report technical repeats of rejected result rows separately, outside the 27 conditions per case. [Result-field limits](EMERGENCY_V4.md)

## Open work

- **Ingredient-and-route prescribing.** The prescriber would choose one active ingredient and one route class per line, and the system would bind a default catalogue product by a frozen rule. It needs a new design version. Both `emergency-v3` and `emergency-v4` sign exact catalogue names.
- **Per-actor tool accounts.** OpenHIS allows only the creator to edit or submit the outpatient note. A tool-owned draft would need a second physician-owned document and a new version and readback protocol. V4 keeps one physician-owned note and records each draft's author in the trace. [Hospital accounts](SOAP_WORKFLOW.md#hospital-accounts)
- **Storing pharmacist reviews in OpenHIS.** The pharmacist reviews each version after physician signing and before order issuance. The simulator keeps these reviews in the trace. OpenHIS records a retrospective review after dispensing. Storing returned versions as orders would require issuing and cancelling them. [OpenHIS roles (Chinese)](../docs/emergency-v4-his-roles.zh-CN.md)
- **Assigned-diagnosis control.** A paired subset under `--prescribing-diagnosis assigned` would estimate the value of being told the diagnosis. The registered comparison runs under `own_assessment` only ([control](SOAP_WORKFLOW.md#assigned-diagnosis-control)).
- **Clinician review.** The drafted key-fact checklists, the blinded workbook that `post_run_analysis review` writes and the ingredient grouping boundaries await clinicians. The note verifier's validation on study notes, by error injection and a stratified audit, follows ([validation](NOTE_VERIFIER.md#pipeline-two-direction-lightweight-check)).
- **Attribution controls and shift model.** Same-model, swapped-model and null-tool runs would separate the workflow structure from the AI content. A discrete-event model of an ED shift, with arrivals from MIMIC-IV-ED and fatigue as a time-on-shift multiplier, would project efficiency over a shift. A small clinician arm, three to five ED physicians with ten to twenty timed encounters each, gives the strongest evidence ([workload](SOAP_WORKFLOW.md#workload-and-humanai-attribution)).
- **Timing precision.** Vary one timing parameter at a time and name the parameter that can flip each contrast. Rescale model text to human reference lengths as a sensitivity analysis. Measure typing speed for the lower bound of the writing rate ([Dhakal et al. 2018](https://userinterfaces.aalto.fi/136Mkeystrokes/)), and cross-check the dialogue rates on [Fareez et al. 2022](https://www.pubmed.gov/35710769/) once its transcripts have utterance times.
- **Harness refactor.** For the next design version, define each tool once (schema, handler, permission, budget) and generate its prompt text, decoding schema and checks from that definition. Keep role charters and action cards as files whose hashes join the code fingerprint, and let models select IDs instead of copying names and codes.
