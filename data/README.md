# Case data

The three-stage ED study uses the aligned single-prescription cohort, its shared directory and its frozen historical reference. Each patient has one case-specific principal-condition prescribing target; `emergency-v3` gives it to the prescriber only under `--prescribing-diagnosis assigned`. `emergency-v3` scores names against a clinician medication form via `--medication-reference` alongside `--reference` for diagnosis and disposition ([Evaluation references](#evaluation-references-for-emergency-v3)). [Study design](../study/README.md) · [Run instructions](../docs/simulator.md)

## Index ED encounter

Each source patient contributes one emergency department (ED) stay. Link `ed.edstays`, `ed.triage` and `ed.diagnosis` by patient and ED stay, then link the corresponding hospital admission by patient and admission ID. The unique first-ranked **ED** diagnosis defines the disease group. The triage complaint is required. An earlier eligible stay may be selected when the last ED visit cannot supply the required evidence. [MIMIC-IV-ED 2.2](https://physionet.org/content/mimic-iv-ed/2.2/) · [MIMIC-IV 2.2](https://physionet.org/content/mimiciv/2.2/)

| Record | Source and intended use |
| --- | --- |
| Longitudinal patient record | All patient rows from the local hospital, ICU and ED tables, with the dictionary rows needed to interpret them. A visit index links each row to its ED stay, hospital admission or ICU stay when the source provides a link. Unassigned rows remain at patient level. |
| FHIR archive | Apply the MIMIC-IV on FHIR 2.1 mappings to the source data. Package the patient resources and their referenced shared resources as one R4 `Bundle` with `type: collection`. Native rows preserve source fields outside the published mappings. [MIMIC mapping](https://physionet.org/content/mimic-iv-fhir/2.1/) · [R4 Bundle](https://hl7.org/fhir/R4/bundle.html) |
| Opening view | The triage record supplies the presenting complaint and vital signs. The patient role receives separately attributed statements when available. In this cohort, the complaint is attributed to staff triage. The IPS-based physician summary includes medication reconciliation recorded by arrival and the simulation's fixed longitudinal allergy history. [Opening-summary sections](MIMIC_FHIR.md) |
| Patient medication recall | The patient can recall the documented discharge medication list from the latest prior encounter when it ended within 90 days. The 90-day window is a simulation parameter. Prior prescriptions retain their historical attribution. Medication names documented by arrival are available at opening. A later ED medication reconciliation becomes available to the patient and physician when that chart record is released. The same rules apply across consultation conditions. [MIMIC-IV-ED medication reconciliation](https://mimic.mit.edu/docs/iv/modules/ed/medrecon.html) · [Recall implementation](../src/twinhospital/linked/patient_medications.py) |
| Later clinical evidence | All conditions use the same release times. The physician reviews home medication reconciliation as it is charted and investigation findings as they are reported. A result in a comments field retains its value, source column, and posting time. The prescription uses eligible records posted before ED departure. Historical encounters must have ended before arrival. Prior outpatient measurements retain their dates. [ED case preparation](../src/twinhospital/handoff/ed_workup.py) |
| Outcome reference | Link medication records and the discharge narrative for the first-ranked ED diagnosis. The evaluator extracts the exact recorded medication names attributed to the principal condition from the separate reference file. Each distinct spelling contributes once per encounter. |

The aligned cohort contains 100 encounters and 169 patient–reference-name pairs. Every historical name in all 100 encounters is available in the shared v3 directory. Each simulation has one prescribing decision using the available ED evidence. [Single-prescription case preparation](preparation/freeze_single_prescription.py)

The longitudinal archive is retrospective. The MAS opens the case-specific runtime view for the selected visit. The historical-reference report compares the issued medication names with the documented principal-condition regimen. [Medication scoring](../src/twinhospital/handoff/medication_name_results.py)

### Prepare the local study package

Obtain MIMIC-IV, MIMIC-IV-ED and MIMIC-IV-Note through PhysioNet. Keep the native records, extracted cases and evaluator references in the credentialed environment. The repository provides software and an independently fictional example. A shared prepared cohort requires an authorized PhysioNet distribution under the applicable agreement. [MIMIC-IV-Note 2.2](https://physionet.org/content/mimic-iv-note/2.2/) · [PhysioNet data-access policy](https://physionet.org/about/faqs/#download-and-reuse)

Build the time-linked cohort with [source preparation](preparation/freeze_ed_protocol.py) and apply [single-prescription preparation](preparation/freeze_single_prescription.py). The source input to these programs is a locally indexed native archive with linked stay IDs. The reviewed cohort selection and patient-level linkage remain subject to the source access requirements. Use the resulting manifest and the corresponding reference for the experiment.

For source-aligned ED replay, enable `--align-source-notes` during single-prescription preparation. Review the selected patient history and admission findings against the indexed MIMIC note before running. Dated records follow the source table order within the appropriate review phase. Undated admission findings follow their document order after the timed records and before prescribing. In `emergency-v3` under `--prescribing-diagnosis assigned`, the physician receives the first ED diagnosis as the prescribing target. The physician reads the findings as ordinary chart content. Original treatment and disposition remain on the evaluation side. Generate the clinician review materials from the same local cohort.

| Path within the local package | Contents |
| --- | --- |
| `patients/<case_id>/就诊索引.html` | Opening summary and longitudinal encounter index with links to the original table rows. |
| `patients/<case_id>/原表记录.json` · `FHIR资源.json` | Native patient data and the mapped FHIR collection. |
| `patients/<case_id>/开诊摘要.json` | The opening complaint and triage observations, the physician's runtime IPS-based summary, and dated historical evidence. |
| `manifest.json` · `cases/<case_id>.json` | Selected cases and their time-restricted MAS inputs. |
| `formulary_directory.json` · `catalog.json` · `products.sql` | Shared literal names, native product IDs and private OpenHIS fixture. Fully specified presentations retain their original fields. Additional names come from eligible MIMIC-FHIR medication terms and product-coded MIMIC eMAR detail rows. |
| `history.private.sqlite` | Frozen cohort preparation input. The packer checks its identity. No role input includes retrieved histories of other patients. |
| `reference.private.json` | Evaluator-only primary-condition ingredients, continuation/addition status, medication evidence, the first-ranked ED diagnosis (`ed_primary_icd`), ED disposition and visit linkage. |

Use the aligned directory as the input to `uv run twinhospital-inputs pack`. The bundle records the case files and the shared formulary by checksum. The evaluator reference stays outside the bundle; `uv run twinhospital-run --config RUN report --reference` reads it after the run. [Freeze the cases](../docs/simulator.md#run-an-experiment)

Build the private catalogue from the full source release before evaluating cohort coverage. The builder reads the published medication and formulary code systems, the prescriptions table and the product-coded `product_description` and `product_description_other` fields in eMAR detail. Numeric placeholders, explicitly investigational terms and other non-drug entries are filtered. A name without a recorded orderable presentation is issued by literal name, with a technical billing unit and no inferred clinical strength, route or dose.

```sh
uv run python -m twinhospital.handoff.mimic_formulary --guide "$MIMIC_IG" \
  --prescriptions "$MIMIC_HOSP/prescriptions.csv.gz" --emar-detail "$MIMIC_HOSP/emar_detail.csv.gz" --output "$NEW_CATALOGUE"
uv run python data/preparation/bind_medication_directory.py \
  --source "$EXISTING_COHORT" --catalogue "$NEW_CATALOGUE" --output "$NEW_COHORT"
```

The private v3 cohort has 11,945 distinct selectable names and 18,779 product rows. The human directory and the agent index are checked against the same product-to-name mapping. The bilingual quick list provides a subset for navigation. A case membership or reference prescription is never an input to catalogue construction.

```sh
uv run python -m twinhospital.handoff.physician_sheet \
  --directory "$NEW_COHORT/formulary_directory.json" --workbook "$CLINICIAN_CATALOGUE"
```

## Evaluation references for `emergency-v3`

`emergency-v3` adds two evaluator-only inputs. Neither enters the input bundle or a role or tool input. Keep both in the credentialed environment. `uv run twinhospital-run --config RUN report` reads the clinician medication form via `--medication-reference` alongside `--reference` (`reference.private.json`). [Key-fact drafting](preparation/draft_key_facts.py) aligns the trimmed Note-Extract rows against `emergency-v3`'s released sources to build the clinician review sheet, which the offline note verifier (`src/twinhospital/linked/note_verifier.py`) reads after review. [Evaluation](../study/SOAP_WORKFLOW.md#references) · [Note verifier](../study/NOTE_VERIFIER.md#gold-key-facts)

| Input | Contents | Use |
| --- | --- | --- |
| Clinician medication form | A workbook with sheet `最终用药` and columns `序号`, `病例编号`, `疾病分组`, `最终用药（填写）` and `最终用药（中文对照）`. Each answer gives the drugs a clinician would give for the named principal disease at the prescribing time, as a list or an `and`/`or` expression of catalogue names. | Medication reference. `physician_sheet.read_answers` reads it. The report refuses a name outside the frozen catalogue. |
| MIMIC-IV-Ext MIMIC-Note-Extract 1.0 | A language model's structuring of each MIMIC-IV discharge summary into tables keyed by admission, under the PhysioNet credentialed health data license. [Dataset](https://physionet.org/content/mimic-iv-ext-note-extract/1.0/) | Draft key facts for the note verifier, after trimming. |

- **Form corrections.** Keep the received workbook unchanged. Correct a working copy, and record each change with the checksums of both files.
- **Archive check.** Verify the Note-Extract archive against its `SHA256SUMS.txt` before use.

[Note-Extract trimming](preparation/trim_note_extract.py) keeps the fields that describe each cohort patient on arrival. It matches a case on `source_hadm_id` and `source_note_id` from `reference.private.json`.

| | Tables and rows |
| --- | --- |
| Kept | Chief complaint; past medical and family history; allergies; medications on admission; vital signs and examination with timepoint `ADMISSION`; procedures from earlier admissions; the types of pertinent results. |
| Dropped | The discharge tables; the verbatim sections, which include the hospital course; vital signs and examination at other timepoints; this admission's procedures; the result passages, which have no time. |

The output is one evaluator-only JSON file. It records the archive and reference checksums and the kept and dropped tables, and lists the cases the extract does not cover. The script refuses a table that lacks a kept column and prints counts only. In the ED-100 cohort the extract covers 95 of the 100 index admissions. None of the 95 lists a procedure from an earlier admission, so the procedures table stays empty for this cohort.

```sh
uv run python data/preparation/trim_note_extract.py --archive "$NOTE_EXTRACT_ZIP" \
  --cohort "$ED_COHORT" --output "$PRIVATE/note_extract.private.json"
```

### Clinician review packets

To collect further medication judgments inside the authorized environment, run `uv run python -m twinhospital.handoff.clinician_review` from the repository root. Give it `--cohort`, a fresh `--output` directory and a private `--sheet-inputs` path. [Review packets](../src/twinhospital/handoff/clinician_review.py)

- The source-blinded pages show the principal-condition stratum, the clinical evidence before prescribing, the medication history and the fixed allergy record. The tabular inputs list the same orderable products as the simulator.
- The opening medication section lists documented entries. An undocumented opening list is labeled `No medication record`. Medication records released later become queryable at their recorded availability time.
- Reviewers independently enter whether medication is indicated, the indicated formulary names, complete reasonable alternatives, and the clinical basis or missing information. Preserve independent judgments for adjudication.
- Case packets and reviewer annotations stay in the credentialed environment with the cohort.

## Runtime case JSON

Source-extracted ED cases use a structured version 1 chart and `encounter_setting: emergency`. Imports from the published MIMIC FHIR collections use version 2. [Published clinical formats and import](MIMIC_FHIR.md)

| Top-level field | Contents |
| --- | --- |
| `schema_version` | `twinhospital.linked.case/2` for MIMIC FHIR or `twinhospital.linked.case/1` for an existing chart |
| `case_id`, `patient_key` | Stable, opaque identifiers. Use the same patient key for the same source patient across manifests. A bundle has distinct cases and source patients. |
| `group`, `split`, `data_kind` | One of the five group IDs below, a declared split such as `engineering` or `test`, and explicit origin (`mimic_derived`, `hospital_derived`, or `synthetic_independent`). |
| `patient_initial` | Demographics as perceived by the patient, communication profile, and facts from the patient view. Each fact has a unique `fact_id` and status `reported`, `denied`, or `unknown`. Include a complaint only if the source records one. |
| `his_initial` | Authorized demographics, historical encounters and orders, optional administration, lab, microbiology and outpatient history, current observations, current medication-use and allergy records, and timing basis. |
| `formulary` | Inline products for synthetic cases. Indexed MIMIC ED cases use an empty array and the shared directory. |
| `formulary_directory` | Indexed ED cases carry the version and SHA-256 of the shared directory. During prescribing the actor searches this directory by name, formulation or code. |
| `evaluation`, `provenance` | Evaluator-only reference fields and annotations identifying which facts come from source records and which were constructed. |

Use `type2_diabetes`, `heart_failure`, `copd`, `pneumonia`, or `uti` as the group ID. The group identifies a sampling stratum. The clinician agent chooses a diagnosis from the evidence visible during the visit.

Separate current patient-reported facts, historical chart entries, and current simulated observations. Record a historical prescription in `his_initial.historical_orders` and current use in `his_initial.current_use_record`. Set the allergy status to `unknown` when the source is silent. Record no known medication allergies only when a source explicitly states this, with its date and provenance. Apply newly documented findings at their availability time. The patient agent receives `patient_initial`; other roles query the permitted chart and encounter records. The `evaluation` object is reserved for scoring and is excluded from the runtime case view. [HL7 IPS allergy status](https://www.hl7.org/fhir/uv/ips/STU1.1/CodeSystem-absent-unknown-uv-ips.html)

## Dataset manifest

The manifest is a JSON object with a top-level `cases` array. Each entry includes `path`, `case_id`, `patient_key`, `group`, `split`, and `data_kind`. Resolve `path` relative to the manifest's directory and copy the five metadata fields from the case JSON. Each case and source patient appears once.

The packer computes `file_sha256`, `case_hash`, and `runtime_input_hash` when it freezes the input. For one case, pass the case JSON directly with `--case`. [Pack the cases](../docs/simulator.md#run-an-experiment)

For an approved hospital dataset use `hospital_derived`, set `provenance.uses_patient_records` to `true`, and name the source in `provenance.source_dataset`. Supply the endpoint's processing record when configuring the run.

### Fixed allergy history

[Allergy preparation](preparation/prepare_fixed_allergies.py) reads the credentialed Note extracts and locally indexed chart records. Explicit allergens are retained and aliases are merged when the formulary supports the same active ingredient. Source times and text are retained in the private preparation audit. A documented positive history takes precedence over a generic negative entry. The study supplies the longitudinal record at opening, including entries documented after the index visit. The two cases with no usable statement receive the declared simulation default. The same fixed facts are recorded in the patient view and physician chart for every condition. Runtime acceptance uses delivery and reading receipts.
