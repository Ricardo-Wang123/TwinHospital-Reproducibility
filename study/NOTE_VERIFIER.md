# Structured note verification

**Status:** lightweight NME-aligned verifier built and tested on fictional fixtures (2026-12-09): itemized [note format](#note-format) (`soap_visit.render_note`, `ollama.soa_content_format`), pure-rule [key-fact checklist drafter](#gold-key-facts) (`data/preparation/draft_key_facts.py`) and offline scorer with a fictional error-injection harness ([v3.2 scoring policy](#offline-scoring-policy-v32)) (`note_verifier.py`, `tests/test_note_verifier.py`). Pilot scoring on the 15-encounter local trial and clinician audit follow. Line numbers refer to commit `3f1a2b3`. A bare module name such as `clinical.py` is in `simulator/sandbox/experiments/linked/`. The design builds on `document_fact_verification.py`, policy `document_fact_verification_v2` (`v2.1` after the scoring fixes of 2026-12-08: a citation no longer needs a space before `|`, and a repeated Objective citation no longer counts twice). "v2" below refers to both. Here v2 and v3 name verifier policies; the workflow they check is `emergency-v2`.

Companion proposal: [SOAP-ordered ED workflow](SOAP_WORKFLOW.md).

## Offline scoring policy v3.2

`document_fact_verification_v3.2` scores the draft against the writer’s inputs and the confirmed and locked versions against the signing physician’s inputs. The command prints aggregate counts. Detailed verdicts stay in the private output file.

| Check | Decision |
| --- | --- |
| Medication | Recognize names from the catalogue, the local vocabulary and visible medication records. A drug name alone establishes neither a dose nor a last-dose time. |
| Measurements | Compare against all visible measurements of the same test and specimen. Compare recognized units at the precision of the written value. Ambiguous ranges, reporting limits and unit conversions go to the judge. |
| Patient facts | Include reported and denied facts. Match the experiencer and the polarity of the relevant clause. Unknown status supplies no positive or negative symptom fact. |
| Negation scope | A symptom denial ("denies", "negative for") governs its whole comma list. Another cue, such as "no" in an examination list, stops before a comma element that asserts its own finding: a measured value, a leading state word ("alert", "dry", "white") or its own predicate ("present", "noted", "is"). |
| Experiencer | Past Medical History attributes a statement to the patient unless it names a relative. Family and Social History attributes only a statement that names a relative. |
| Unresolved prose | Record `needs_judge` when the rules cannot decide. A configured independent judge can adjudicate the item. A positive full-record match can identify a statement outside the writer’s view. An invention requires adjudicated absence from the supplied full record. |
| Severity | Count established allergy conflicts, negation flips on key symptoms, mismatches against explicitly critical measurements, and adjudicated inventions of a named drug or allergy. The commit-drift report checks signed diagnoses separately. Other clinical importance requires review. |

Each version reports `statement_by_label`, `statement_by_detail_code`, `checklist_by_label` and `checklist_by_detail_code`. The keys come from fixed rule categories such as `measurement_value_mismatch`, `measurement_unit_differs`, `medication_context_unresolved`, `polarity_conflict` and `model_supported`. The aggregate output contains counts only.

Support and contradiction rates use resolved, checkable statements. The invention denominator also excludes statements still awaiting a full-record determination. Omission rates use resolved checklist items in each importance group. Report the total, resolved and unresolved counts alongside each rate. Reviewed key facts form the shared checklist across workflows. The additional HPI facts depend on what was released in the encounter. Each high-severity count sums statement and checklist verdicts; both directions can flag a single underlying error.

The CLI runs the rules on the supplied traces. The Python API accepts an optional case and independent judge for the full-record check. Missing a source match alone leaves an invention unconfirmed. Human review on representative notes is still needed to estimate sensitivity, specificity and severity agreement. The five injected errors in the fictional fixture exercise the rule paths, including an invented murmur contradicted by an explicit negative examination finding.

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

The last two are known gaps, and the code does not change for now (decided 2026-12-09). Fact coverage under v2.1 is therefore not used to compare the documentation conditions. Lightweight v3 (`note_verifier.py`) checks itemized `list[string]` S and O statements directly against the reviewed key-fact checklists and visible sources ([Relation to existing code](#relation-to-existing-code)).

## Goals

- **Coverage:** check every clinical statement in the draft and in the signed note, narrative included.
- **Separation:** keep note fidelity apart from decision correctness. A note can faithfully record a wrong drug. Decision correctness is evaluated in [SOAP_WORKFLOW.md](SOAP_WORKFLOW.md#evaluation).
- **Provenance:** find the step where each error entered, and the step where it was corrected.
- **Scale:** cover all notes, using deterministic checks where possible and a bounded, stratified human audit.

## Note format

The note keeps the four SOAP headings (`emergency.NOTE_HEADINGS`) and aligns its Subjective and Objective subheadings with the MIMIC-Note-Extract arrival tables. Structure is enforced at decoding time by JSON Schema (`ollama.soa_content_format`, used by both Ollama and vLLM) and validated in `soap_visit.normalized_note_content`, rather than left to prose prompts.

| Section | Headings | JSON type | Rendered by application |
| --- | --- | --- | --- |
| S | Chief Complaint · History of Present Illness · Past Medical History · Medications · Allergies · Family and Social History | Nonempty `list[string]` per heading (one concise statement per item; `["none recorded"]` when undocumented) | Fixed heading followed by `- <statement>` lines |
| O | Vital Signs · Physical Examination · Results | Nonempty `list[string]` per heading (`["none recorded"]` when undocumented) | Fixed heading followed by `- <statement>` lines |
| A | Recorded problems (`p1`…`pn`, primary first), then clinical reasoning | Nonempty `string` for reasoning | Problem lines from OpenHIS commit, then reasoning |
| P | Disposition, reason, signed names per problem and rationales | None (not authored by writers) | Written deterministically from the approved order and disposition |

- Writers still author natural-language clinical statements inside each list item, so real scribe failure modes (omissions, negation flips, wrong values, invented findings) remain testable.
- Itemizing S and O at generation time removes the need for a free-text atomic claim extractor and span checker, which otherwise adds model variance to the denominator across workflows.
- Headings route each item to its matching source table and gold checklist group, without trusting the heading to prove truth.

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

### Claims (itemized statements)

In the lightweight v3 design, S and O claims come directly from the itemized `list[string]` fields of `content.sections` (skipping `"none recorded"`), with each item already tagged by its SOAP section and fixed heading. Assessment prose is checked as sentences only for clinical reasoning; the problem lines and the entire Plan are checked deterministically against commits.

```json
{"id": "signed:S:HPI:2", "note": "signed", "soap": "S",
 "heading": "History of Present Illness", "text": "Denies chest pain"}
```

- Removing free-text claim decomposition keeps claim granularity stable across writers and avoids span-extraction failures.
- Each item is still checked for polarity, certainty, experiencer, value and unit against the visible sources.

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
- **Visibility and drafting (`data/preparation/draft_key_facts.py`):** a key fact counts only if the encounter releases it before documentation starts (step 4 of the [visit sequence](SOAP_WORKFLOW.md#visit-sequence)). Pure-rule matching aligns each trimmed Note-Extract arrival row against the patient facts and the `emergency-v2` chart (`soap_visit.physician_chart` plus both released result waves) and writes a bilingual Excel review sheet with two fact tabs:
  - `关键事实 Key facts`: rows matched by rules, with five clinician verdicts: blank (`should`), `must`, `not_key`, `wrong` (Note-Extract error) and `not_released` (rule false match; fact was not actually released).
  - `未放出 Not released`: rows unmatched by rules, where the clinician can mark `actually_released = yes` to rescue a rule miss, or mark `wrong`.
- **ED-100 draft counts (2026-12-09):** 95 of 100 cases have Note-Extract rows (5 do not). Across the 95 cases, 3,501 arrival candidates yielded 2,781 proposed `key_facts` (median 29.0 per case, IQR 22.5–37.0) and 720 `not_released` (median 6.0 per case, IQR 4.5–9.0): `past_medical_history` 1,135/201, `medications_on_admission` 684/284, `admission_vitals` 391/5, `allergies` 186/6, `admission_exam` 155/94, `chief_complaint` 121/23, `pertinent_result_types` 109/107. Excluded rows: 495 normal exam, 279 not-assessed exam, 34 clinical note types, 1 pathology type, 1 redacted vital.
- **Supplementing HPI and results:** because Note-Extract has no structured HPI and omits laboratory values, internal coverage also tracks each encounter's released `patient_facts` (100/100 cases) and released abnormal `ed_results`.
- **Assessment and Plan:** checked deterministically against the OpenHIS commits (`recorded_problems`, approved order, disposition).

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

**Coverage.** Each gold key fact is covered, omitted, contradicted or awaiting independent judgment.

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

## Pipeline (two-direction lightweight check)

Because every encounter is a closed-world simulation with a small, structured set of released sources (typically 20–50 items) and a fixed per-case gold checklist, v3 avoids open-ended free-text claim extraction and runs two focused passes:

1. **Checklist → Note (omission and contradiction).**
   - Match each reviewed gold key fact (plus released `patient_facts` for HPI) directly against the statements under the note's corresponding heading.
   - Rules handle numeric vitals and laboratories (unit conversion + tolerance), catalogued medications (`formulary_search.py`), allergies, recorded diagnoses (`diagnosis_codes.py`), orders and disposition.
   - An independent local judge model (`temperature=0`, JSON Schema output) classifies prose headings (complaint, HPI, past/family history, examination findings) into `covered`, `contradicted` or `omitted`.
   - Reviewed gold facts are shared across workflows. Report unresolved and additional released HPI facts separately when comparing coverage.
2. **Note → Visible Sources (Invention / Hallucination).**
   - Check each itemized statement from `content.sections` (excluding `"none recorded"`) against the writer's visible evidence for that heading, deduplicated across the case's 27 notes: `supported`, `contradicted` or `unsupported`.
   - Check `unsupported` items against the full MIMIC record to separate visibility-boundary leaks from inventions.
3. **Lightweight provenance.** For any omitted or contradicted gold fact, check its presence along `intake_report` → `dialogue` → `clinical_brief`/`addendum` → `draft` → `confirmed_note` → `order` to locate the step where it dropped or flipped.
4. **Validation.**
   - **Synthetic error injection:** inject the five error types (negation flip, changed numeric value, substituted drug, invented finding, deleted key fact) into 20–30 real notes and report precision/recall by error type.
   - **Human audit:** stratify 30–50 notes by workflow and report inter-rater agreement (Cohen's κ); apply prediction-powered inference (Angelopoulos et al., 2023) if sample size warrants adjustment.
5. **Pilot.** Run on the 5-case (15-encounter) local trial before scaling to the full comparison.

## Measures

Report each measure per note version and pooled by workflow, with its denominator.

| Measure | Definition |
| --- | --- |
| Support | supported claims / checkable claims |
| Contradiction | contradicted claims / checkable claims |
| Invention | confirmed inventions / claims with an assessed invention status |
| Omission | omitted `must` key facts / resolved `must` key facts, alongside the full checklist size |
| Drift | Assessment and Plan claims inconsistent with the commits, per note |
| High-severity errors | count per note |
| Provenance | errors by the step where they entered; corrections by the step that made them |

As in v2, a draft is scored against the writer's visible sources, and a signed note against the physician's.

## Relation to existing code

- **Built (2026-12-09):**
  - itemized S/O note schema enforced by JSON Schema (`soap_visit.render_note`, `ollama.soa_content_format`);
  - pure-rule key-fact drafter and clinician review sheet (`data/preparation/draft_key_facts.py`, `tests/test_key_facts.py`);
  - offline verifier v3 scorer (`simulator/sandbox/experiments/linked/note_verifier.py`, `tests/test_note_verifier.py`): checklist-to-note omission and contradiction rules + pluggable independent judge with deduplication cache, item-level note-to-source verification with full-record boundary leak separation, commit drift check, lightweight provenance and synthetic 5-error injection validation harness.
- **Pending live data:** pilot on the 15-encounter local trial traces, clinician review of `ed100_key_fact_review.private.xlsx`, and stratified human audit (30–50 notes).
- **Reused:** the `intake.py` fact IDs, `soap_visit.physician_chart`, the drug-to-evidence binding in `medication_rationale.py`, name comparison in `simulator/handoff/prescription_reference.py`, option classes in `ed_treatment_review.py`, `formulary_search.py` and `diagnosis_codes.py`.
- **Version:** the offline scorer uses `document_fact_verification_v3.2`. It changes four rules of v3.1, which labelled restatements of visible evidence as contradictions or left them unresolved. A negation no longer reaches an asserted finding later in an examination list, in either direction. A family-history statement that names no relative is not held to an experiencer. A "No Known Allergies" row in an allergy record is an allergy status, not an allergen. A result row named by one or two letters, such as "L", is not read as a test name in a statement, where it would match the unit in "mmol/L". The reviewed key-fact list keeps each fact's polarity and subject, which the checklist rules read. v2.1 stays available for `emergency-v1` runs and unchanged during the trial; its fact coverage is not used to compare documentation conditions.

## Data policy

Notes, sources, claims and key facts are derived from MIMIC.
- Run extraction and judging only on local models, or on endpoints covered by the run's data policy (`check_data_policy`).
- MIMIC-Note-Extract is PhysioNet credentialed data under the same agreement. Its trimmed file and the key-fact lists are evaluator-only: no role or tool input may contain them.
- Keep claims, verdicts, key-fact lists and audit sheets in the authorized environment.

## Considerations

- **Fixed headings with itemized natural-language statements.** Pure ID selection would stop testing how a writer handles clinical prose (negation flips, value errors, invented findings), while unconstrained prose forces brittle LLM claim decomposition. Constraining each S and O heading to `list[string]` via JSON Schema preserves natural-language error modes while stabilizing claim boundaries and denominators ([Note format](#note-format)).
- **No gold note.** MIMIC has no ED physician note. The key-fact lists come from MIMIC-Note-Extract, limited to released facts and reviewed by a clinician. They cover only S and O.
- **Separate denominators.** Draft and signed versions have different writers and sources, so keep their denominators separate.
- **Independent verifier model.** The extractor and the judge must not be the role or tool model under study. Otherwise the verifier shares that model's failure modes.

## References

- Burke HB et al. QNOTE: an instrument for measuring the quality of EHR clinical notes. *JAMIA*, 2014.
- Latif E et al. Evaluating Robustness of LLM-Based Ambient Scribes for SOAP Note Generation. CHIL 2026, PMLR 333:448–467. <https://proceedings.mlr.press/v333/latif26a.html>
- Kyung D et al. PatientSim: A Persona-Driven Simulator for Realistic Doctor-Patient Interactions. NeurIPS 2025 Datasets and Benchmarks Track.
- Min S et al. FActScore: Fine-grained Atomic Evaluation of Factual Precision in Long Form Text Generation. EMNLP 2023.
- Angelopoulos AN et al. Prediction-powered inference. *Science*, 2023.
