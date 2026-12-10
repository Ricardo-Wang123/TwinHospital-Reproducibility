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

All three conditions use one prescribing decision and the same hospital formulary. The pharmacist reviews every signed version. The same physician resolves the concerns on each return, validates the complete prescription, and signs it again. On the structured-order path, OpenHIS links the signatures and reviews and verifies the current approved regimen. In name-based runs, which both ED designs use, OpenHIS receives only the approved names; the reviews and returned versions stay in the trace. [Condition definitions](../simulator/sandbox/experiments/linked/scenario_design.py)

## Documentation

| Condition | Workflow |
| --- | --- |
| C1 · Physician writing | The physician writes and signs the note. |
| C2 · Physician dictation | The physician dictates a summary of the consultation, after prescribing in `emergency-v1` and after the diagnosis in `emergency-v2`. AI drafts the note from that summary and the permitted structured records. The physician edits and signs. |
| C3 · Encounter transcript | AI drafts the note from the complete physician–patient dialogue, the same permitted records and any exam findings or decisions the physician adds after the consultation. In `emergency-v2` the addendum comes before the medication and disposition decisions, so it adds findings only. The physician edits and signs. |

### Documentation inputs

The documentation tool in C2 receives only the physician's dictation and the permitted chart fields. C3 gives the tool the complete consultation transcript and the same chart fields. The physician can add an examination finding that was not spoken aloud, and in `emergency-v1` also a final decision. The addendum can be empty. Both workflows model accurate transcription using text.

The simulator records the physician's dictation (`clinical_brief`, workflow `brief_to_note`) or addendum (`clinical_addendum`, workflow `postvisit`), the source policy (`documentation_source_policy`), draft versions and the signed note. Dictation, supplementation, review and editing contribute to physician workload. The verifier scores the first complete note against the evidence available to its writer and the locked note against the evidence available to the signing physician. Each version retains its own numerator and denominator.

Gładysz et al. (2026, workflows 3–4) describe clinician dictation and full-encounter recording as separate workflows. Palm et al. (2025) evaluate the quality of initial clinical notes.

## Matched comparisons

One assignment is one source case under one three-stage configuration. Stage comparisons pair the same source case and hold the other two conditions fixed. For example, compare A2–B3–C1 with A3–B3–C1 to see how the timing of the intake report changes the physician's questions and any later rework. The name-based report does not yet compute these paired contrasts ([measures](../results/README.md#emergency-department-study)).

In `emergency-v1`, the physician records the disposition after the approved order is signed and before finalizing the note. In `emergency-v2`, the physician signs it with the medication names. Completion requires the same encounter's signed medication orders and locked ED note with the physician's disposition. After closure, the evaluator measures agreement with the reference medication names and with the observed ED destination. The name reference is the documented primary-condition names in `emergency-v1`. In `emergency-v2` it is the clinician medication form, passed with `--medication-reference` alongside `--reference` for the source diagnosis and disposition ([measures](../results/README.md#emergency-department-study)). All configurations share the same source results. Workload includes physician lookups and excludes specimen processing and report turnaround. Same-hospital admission ends at the ED handoff. [Reported outcomes](../results/README.md)

## `emergency-v3`

The [server protocol](EMERGENCY_V3.md) keeps the 27 conditions and adds action-specific response limits, physician confirmation for duplicate primary bindings and bounded formulary-page reuse.

## `emergency-v2`

`emergency-v2` keeps the 27 conditions and changes the order of the decisions. The factors run in the order A → C → B. [SOAP-ordered workflow](SOAP_WORKFLOW.md)

| Step | Change from `emergency-v1` |
| --- | --- |
| Consultation (A1–A3) | The interview ends without a diagnosis. The reassessment results are then released, and the physician records the diagnosis alone. Chart queries are allowed; patient questions are not. |
| Documentation (C1–C3) | The writer drafts S and O as itemized statement lists (`list[string]` per heading) and A as prose before prescribing, and the physician confirms them. The C2 dictation and the C3 addendum follow the diagnosis. The application renders the bulleted sections, the recorded problems and a pending Plan. |
| Prescribing (B1–B3) | Every proposal and signature binds each name to a recorded problem, or to the assigned diagnosis under `--prescribing-diagnosis assigned`. The physician signs the names and the disposition, admit or discharge, together. The pharmacist reviews them against the recorded diagnoses and the confirmed note. |
| Plan and lock | After approval, the system writes the Plan from the approved order and the disposition, and the note is locked. The physician makes no further call. |

The physician's chart leaves out the rows that repeat the patient's story and the reports from ED departure. From the consultation start, every input of the physician, the documentation and prescribing tools and the pharmacist shows the triage vital signs and the released ED results with their values; the reassessment results join them when the interview ends. The intake tool and the patient see none. No role receives other patients' histories, and the diagnosis step does not see the option guide. `--prescribing-diagnosis assigned` is the control setting. It prescribes for the assigned ED diagnosis instead of the recorded diagnoses ([assigned-diagnosis control](SOAP_WORKFLOW.md#assigned-diagnosis-control)).
