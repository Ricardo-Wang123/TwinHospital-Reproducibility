# Proposal: structured note verification (`document_fact_verification_v3`)

**Status:** proposal (2026-12-08). The [note format](#note-format) was built on 2026-12-09 (`soap_visit.render_note`); the rest of verifier v3 is not built. The key-fact lists are drafted from MIMIC-Note-Extract ([Gold key facts](#gold-key-facts)). Line numbers refer to commit `3f1a2b3`. A bare module name such as `clinical.py` is in `simulator/sandbox/experiments/linked/`. The design builds on `document_fact_verification.py`, policy `document_fact_verification_v2` (`v2.1` after the scoring fixes of 2026-12-08: a citation no longer needs a space before `|`, and a repeated Objective citation no longer counts twice). "v2" below refers to both. Here v2 and v3 name verifier policies; the workflow they check is `emergency-v2`.

Companion proposal: [SOAP-ordered ED workflow](SOAP_WORKFLOW.md).

## What v2 checks and what it misses

With `--verify-document-facts`, v2 works in five steps:

1. **Cut the sources into facts.** It keeps at most 12 facts each for S, O and A (`MAX_FACTS_PER_SECTION`, line 14). Each fact ID is the section letter plus a 12-character hash (line 84).
2. **Ask writers to copy facts.** Each fact a writer uses goes on its own line as `ID | exact text`.
3. **Score each fact line** (`_section_score`, line 203):
   - **supported:** the text equals the fact (`_fact_matches`); an Objective line may drop the recording time;
   - **citation mismatch:** the ID exists but the text differs;
   - **unsupported:** the ID is unknown.
4. **Count every other line** as `unscored_lines`, without checking its content.
5. **Check the Plan** only through two system-format lines: the final ED orders and the disposition.

So v2 measures whether cited lines were copied correctly. It has five gaps:
- it does not check free narrative, which is where omissions, negation flips and invented findings appear;
- it does not compare the note with the decisions;
- it does not check unsupported content against the full record;
- the index keeps only the first 12 facts of each section in source order, so a writer cannot cite later sources, and fact coverage is computed over the shortened index. In the first complete fictional `emergency-v2` note, twelve reassessment results were written as uncited lines;
- it scores only writers that follow the `ID | exact text` format. In the fictional runs of 2026-12-09 the AI writers in C2 and C3 cited no facts, so their notes scored fact coverage 0, while the physician's C1 note scored 1.0.

The last two are known gaps, and the code does not change for now (decided 2026-12-09). Fact coverage under v2.1 is therefore not used to compare the documentation conditions. v3 replaces copied lines with selected fact IDs ([Relation to existing code](#relation-to-existing-code)).

## Goals

- **Coverage:** check every clinical statement in the draft and in the signed note, narrative included.
- **Separation:** keep note fidelity apart from decision correctness. A note can faithfully record a wrong drug. Decision correctness is evaluated in [SOAP_WORKFLOW.md](SOAP_WORKFLOW.md#evaluation).
- **Provenance:** find the step where each error entered, and the step where it was corrected.
- **Scale:** cover all notes, using deterministic checks where possible and a bounded, stratified human audit.

## Note format

The note has fixed sections with free text inside. It keeps the four SOAP headings (`emergency.NOTE_HEADINGS`) and adds fixed headings inside S and O. The headings and the [key-fact types](#gold-key-facts) overlap but do not map one to one: History of Present Illness has no key-fact type, and past and family history spans two headings.

| Section | Headings |
| --- | --- |
| S | Chief Complaint · History of Present Illness · Past Medical History · Medications · Allergies · Family and Social History |
| O | Vital Signs · Physical Examination · Results |
| A | One line per recorded problem, primary first, then the reasoning |
| P | Written by the system from the approved order and the disposition |

- Each heading holds free text. A writer may write "none recorded" under a heading.
- A heading tells where a claim belongs, not whether it is true. The verifier still extracts and checks every claim.
- An omission shows up under its heading, and claims are routed by heading first ([Routing by statement type](#routing-by-statement-type)).

## Data model

Four record types are linked by IDs, plus one gold list per case.

```text
evidence ──cited by──> commits ──recorded in──> claims ──judged in──> verdicts
gold key facts (one list per case) ──used for omissions──> verdicts
```

### Evidence

Evidence covers everything a role could see or cite in one encounter.

```json
{"id": "lab:creatinine:3.2h", "kind": "lab",
 "content": {"item": "Creatinine", "value": 2.1, "unit": "mg/dL", "time_h": 3.2},
 "released_h": 3.5,
 "seen_by": ["doctor@consult#4", "scribe@draft#1"],
 "provenance": "mimic:labevents#<row hash>"}
```

- **`kind`** is one of:
  - `patient_fact` (keeps `fact_id` and the `reported` / `denied` / `unknown` status)
  - `vital`, `lab`, `imaging`
  - `med_reconciliation`, `allergy`, `history`
  - `dialogue_turn`
  - `intake_item` (one line of the AI intake report)
  - `dictation_line`
  - `tool_advice`
- **`seen_by`** comes from the trace: the calls whose input contained the item.

### Commits

Commits are the recorded diagnosis, the confirmed S/O/A note and the signed plan ([SOAP_WORKFLOW.md](SOAP_WORKFLOW.md#commit-records)); the plan holds the order and the disposition.

### Claims

Claims are atomic statements extracted from one note version. One claim is one clinically meaningful assertion: a symptom, finding, value, diagnosis or action.

```json
{"id": "signed:c17", "note": "signed", "span": [312, 351], "text": "denies chest pain",
 "soap": "S", "element": "Review_of_Systems", "type": "patient_report",
 "subject": "chest pain", "value": null, "unit": null, "time": null,
 "polarity": "negated", "certainty": "definite", "experiencer": "patient",
 "cited_ids": []}
```

- **`span`** must locate `text` in the note. Extraction output with a mismatched span is rejected, so the extractor cannot invent claims.
- **`element`** uses the 12 QNOTE sections, as in Latif et al.:
  - Chief Complaint, History of Present Illness, Past Medical History, Medications, Adverse Drug Reactions and Allergies, Family History, Social History, Review of Systems, Physical Findings, Assessment, Plan of Care, Follow-up Information.
  - ED notes add **Results** for laboratory and imaging findings, which QNOTE lacks.
  - Follow-up Information holds the disposition.
- **`polarity`, `certainty`, `experiencer` and `time`** are matched separately. "Denies chest pain" therefore differs from "chest pain", and "mother has diabetes" differs from "has diabetes". Latif et al. found that substitution errors such as negation flips propagate most when the conversation does not repeat the information.
- **`cited_ids`** keeps the fact IDs the writer selected, or the `ID | text` citations of a v2 note. Citations narrow the search but are not trusted; v2 already counts citation mismatches.

### Verdicts

```json
{"claim": "signed:c17", "check": "visible_source", "label": "contradicted",
 "matched": ["pt:chest_pain"], "method": "rule",
 "detail": "patient fact status is reported"}
```

`method` is `rule`, `model` or `human`. Model verdicts keep the model ID and the prompt hash.

### Gold key facts

- **One list per case,** not one per note.
- **Contents:** the S and O facts a complete ED note should contain: the complaint, key history, allergies, home medications, and abnormal vital signs and examination findings.
- **Draft source:** MIMIC-Note-Extract 1.0, a PhysioNet credentialed dataset in which a language model structured each MIMIC-IV discharge summary into tables keyed by admission. `data/preparation/trim_note_extract.py` keeps the tables and rows that describe the patient on arrival ([data/README.md](../data/README.md#evaluation-references-for-emergency-v2)).

  | Note-Extract table | Key-fact type | Section | Rows kept |
  | --- | --- | --- | --- |
  | `chief_complaint` | Complaint | S | All |
  | `past_medical_history` | Past and family history | S | All, with subject (patient or family) and temporal status |
  | `allergies` | Allergy | S | All |
  | `medications_on_admission` | Home medication | S | All |
  | `major_procedures` | Earlier procedure | S | Earlier admissions only |
  | `physical_exam_vitals` | Vital sign | O | Timepoint `ADMISSION` |
  | `physical_exam_systems` | Examination finding by body system | O | Timepoint `ADMISSION` |
  | `pertinent_results` | Result type | O | Types only; the passages have no time |

  The trim drops the discharge tables (diagnosis, medications, condition, disposition), the verbatim sections, which include the hospital course, this admission's procedures, and examinations at other timepoints. The extract has no structured history of present illness; the present illness is checked against the patient facts instead.
- **Visibility:** a key fact counts only if the encounter released it before documentation starts (step 4 of the [visit sequence](SOAP_WORKFLOW.md#visit-sequence)). The list is the Note-Extract facts that match a released fact. Facts without a released counterpart are dropped and counted, because they show what the case does not release.
- **Review:** a model produced the extract, so the draft is a silver standard. A clinician reviews each list, removes wrong extractions and marks each fact `must` or `should`.
- **Coverage:** the extract covers 95 of the 100 ED-100 index admissions. The other five get no list. Omission is reported over the cases with a list, and its denominator says so.
- **Assessment and Plan:** their content is not in the gold list; it is checked against the commits.

## Routing by statement type

| Type | Section | Compared with | Method |
| --- | --- | --- | --- |
| Patient report (symptom present or absent, history) | S | Patient fact ID and status | Rule |
| Medication history, allergy | S | Medication reconciliation, allergy record, patient recall | Rule, after mapping names to the catalogue |
| Vital sign, laboratory value | O | Item, value, unit and time | Rule with numeric tolerance |
| Imaging or examination finding | O | Report text | Model entailment |
| Diagnosis | A | Code in the assessment commit; diagnostic criteria for the group | Rule and criteria checklist |
| Medication order, disposition | P | Order and disposition commits | Rule |
| Reasoning ("fever, cough and an infiltrate suggest pneumonia") | A, P | Premises supported; conclusion equals a commit; inference acceptable | Premises and conclusion by rule; inference by model, with human audit |
| Generic statement ("patient seen and examined") | Any | — | Labelled uncheckable |

Most claims go through rules. Models handle prose findings and reasoning. Model checks follow PatientSim's sentence-level procedure: first find the related source items, then classify entailment.

## Labels

Each claim is checked against up to three references.

| Reference | Labels |
| --- | --- |
| Sources visible to the writer of that version | supported, contradicted, not found, uncheckable |
| Commits (Assessment and Plan claims only) | consistent, or drift: added, omitted, changed certainty, changed disposition |
| Full MIMIC record (only claims not found in the visible sources) | present but not visible to the writer (check the visibility boundary); absent (invented; grade by clinical importance); contradicts the record |

**Coverage.** Each gold key fact is `covered`, `omitted` or `covered incorrectly`.

**Severity.** These errors are high severity: wrong allergy, medication, diagnosis or critical value, and negation flips on key symptoms. The auditor grades all other errors.

This follows the two phases of Latif et al.: compare with the gold note, then with the transcript. Here the sources are structured, so most checks are deterministic.

## Error provenance

IDs connect each piece of information along its path:

patient fact → intake report item → dialogue turn → dictation line → draft claim → confirmed claim → order line

The first step where a fact disappears or changes locates the error.

| Pattern | Step responsible |
| --- | --- |
| The fact is in the patient view but is never elicited. | Consultation (factor A) |
| The intake report misstates the fact. | Intake tool (A2, A3) |
| The fact was elicited but is missing from the dictation. | Dictation (C2) |
| The fact was available to the writer but not written. | Writer (C1–C3) |
| The fact was in the draft but removed or changed at signing. | Physician review |
| The fact was wrong in the draft and corrected at signing. | Physician review (counted as a correction) |
| An error left in the confirmed S/O/A note is followed by an order line that depends on it, such as a drug the patient is allergic to after the allergy was dropped from the note. | Physician review (C), carried into prescribing (B) |

A single-stage benchmark cannot produce this measure: where an error entered the encounter and where it was caught.

## Pipeline

1. **Extraction.** Use a local model or an endpoint covered by the run's data policy. Constrain the output to JSON and run the span check.
2. **Normalization.**
   - medication names to the catalogue (`formulary_search.py`);
   - diagnoses to ICD-10 (`diagnosis_codes.py`);
   - laboratory results to item and unit.
3. **Deduplication.** Within a case, judge each normalized claim once across all 27 notes.
4. **Judging.** Rules first. Models only for prose findings and reasoning.
5. **Human audit.** Draw a sample stratified by type and workflow. Correct the model-judged rates with prediction-powered inference (Angelopoulos et al., 2023), and cluster confidence intervals by case.
6. **Validation:**
   - **Extraction:** annotate the claims in about 30 notes and report claim recall and precision.
   - **Judging:** inject known errors into notes and report detection by error type. The error types are a negation flip, a changed value, a substituted drug, an invented finding and a deleted key fact.
   - **Provenance:** inject an error into an intake report and check that it is traced to the intake step.
7. **Pilot.** Run on three to five cases before scaling up.

## Measures

Report each measure per note version and pooled by workflow, with its denominator.

| Measure | Definition |
| --- | --- |
| Support | supported claims / checkable claims |
| Contradiction | contradicted claims / checkable claims |
| Invention | claims absent from the full record / checkable claims |
| Omission | omitted `must` key facts / `must` key facts, over cases with a key-fact list |
| Drift | Assessment and Plan claims inconsistent with the commits, per note |
| High-severity errors | count per note |
| Provenance | errors by the step where they entered; corrections by the step that made them |

As in v2, a draft is scored against the writer's visible sources, and a signed note against the physician's.

## Relation to existing code

- **Changed** (decided 2026-12-09): writers no longer copy `ID | text` lines. They select fact IDs, and the system writes each selected fact's recorded text. The selected IDs become `cited_ids`. Free narrative stays and goes through extraction and judging. Omission is measured against the gold key facts, not against the capped v2 index.
- **New:**
  - narrative extraction, which covers what v2 leaves in `unscored_lines`;
  - Plan claims;
  - consistency with the commits;
  - checks against the full record;
  - provenance.
- **Reused:** the `intake.py` fact IDs, the drug-to-evidence binding in `medication_rationale.py`, name comparison in `simulator/handoff/prescription_reference.py`, option classes in `ed_treatment_review.py`, `formulary_search.py` and `diagnosis_codes.py`.
- **Version:** release this as `document_fact_verification_v3`. v2 stays available for `emergency-v1` runs.

## Data policy

Notes, sources, claims and key facts are derived from MIMIC.
- Run extraction and judging only on local models, or on endpoints covered by the run's data policy (`check_data_policy`).
- MIMIC-Note-Extract is PhysioNet credentialed data under the same agreement. Its trimmed file and the key-fact lists are evaluator-only: no role or tool input may contain them.
- Keep claims, verdicts, key-fact lists and audit sheets in the authorized environment.

## Considerations

- **Fixed sections, free text inside.** Generating notes as structured records would make checking trivial. It would also stop testing how a writer handles free text, which is where ambient scribes fail. Fixed headings keep the free text and give each claim a place ([Note format](#note-format)).
- **No gold note.** MIMIC has no ED physician note. The key-fact lists come from MIMIC-Note-Extract, limited to released facts and reviewed by a clinician. They cover only S and O.
- **Separate denominators.** Draft and signed versions have different writers and sources, so keep their denominators separate.
- **Independent verifier model.** The extractor and the judge must not be the role or tool model under study. Otherwise the verifier shares that model's failure modes.

## References

- Burke HB et al. QNOTE: an instrument for measuring the quality of EHR clinical notes. *JAMIA*, 2014.
- Latif E et al. Evaluating Robustness of LLM-Based Ambient Scribes for SOAP Note Generation. CHIL 2026, PMLR 333:448–467. <https://proceedings.mlr.press/v333/latif26a.html>
- Kyung D et al. PatientSim: A Persona-Driven Simulator for Realistic Doctor-Patient Interactions. NeurIPS 2025 Datasets and Benchmarks Track.
- Min S et al. FActScore: Fine-grained Atomic Evaluation of Factual Precision in Long Form Text Generation. EMNLP 2023.
- Angelopoulos AN et al. Prediction-powered inference. *Science*, 2023.
