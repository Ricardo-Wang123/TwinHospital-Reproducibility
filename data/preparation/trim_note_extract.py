"""Keep the MIMIC-Note-Extract fields that describe each cohort patient on arrival.

MIMIC-Note-Extract structures every MIMIC-IV discharge summary into tables keyed by admission. A
discharge summary is written at discharge, so only the parts that describe the patient on arrival are
kept: chief complaint, past medical and family history, allergies, medications on admission, the
admission examination, procedures from earlier admissions, and the types of pertinent results. The
discharge tables, the verbatim sections (which include the hospital course), this admission's
procedures and the result passages are dropped. The output is evaluator-only.
"""

import argparse
import csv
import gzip
import hashlib
import json
import os
import zipfile
from collections import Counter
from pathlib import Path
from typing import cast

VERSION = "note_extract_arrival_v1"
PREFIX = "mimic-iv-ext-note-extract-1.0/"
ARRIVAL_TIMEPOINTS = frozenset({"ADMISSION"})
VITALS = (
    "temperature_f",
    "temperature_c",
    "temperature_redacted",
    "heart_rate",
    "heart_rate_redacted",
    "bp_systolic",
    "bp_systolic_redacted",
    "bp_diastolic",
    "bp_diastolic_redacted",
    "respiratory_rate",
    "o2_saturation",
    "o2_support_method",
    "o2_support_lpm",
    "weight_value",
    "weight_unit",
)
# Source table: (output section, (filter column, kept values) or None, kept columns)
KEPT = {
    "chief_complaint.csv.gz": ("chief_complaint", None, ("seq_num", "category", "text")),
    "past_medical_history.csv.gz": (
        "past_medical_history",
        None,
        ("seq_num", "subject", "family_relation", "concept_name", "category", "temporal_status"),
    ),
    "allergies.csv.gz": ("allergies", None, ("seq_num", "title", "title_std")),
    "medications_on_admission.csv.gz": (
        "medications_on_admission",
        None,
        (
            "seq_num",
            "name",
            "presentation_form",
            "strength",
            "dose_value",
            "dose_unit",
            "dose_redacted",
            "route",
            "frequency",
            "prn",
            "prn_condition",
            "hold",
            "hold_condition",
        ),
    ),
    "physical_exam_vitals.csv.gz": ("admission_vitals", ("timepoint", ARRIVAL_TIMEPOINTS), VITALS),
    "physical_exam_systems.csv.gz": (
        "admission_exam",
        ("timepoint", ARRIVAL_TIMEPOINTS),
        ("system", "status", "abnormal_findings"),
    ),
    "major_procedures.csv.gz": ("prior_procedures", ("is_previous", frozenset({"true"})), ("seq_num", "title")),
    "pertinent_results.csv.gz": (
        "pertinent_result_types",
        None,
        (
            "seq_num",
            "content_type",
            "lab_sample_types",
            "microbiology_types",
            "imaging_modalities",
            "body_parts",
            "electrophysiology_types",
            "pathology_types",
        ),
    ),
}
DROPPED = {
    "discharge_sections.csv.gz": "verbatim sections, including the hospital course",
    "discharge_diagnosis.csv.gz": "diagnoses at discharge",
    "discharge_medications.csv.gz": "medications at discharge",
    "discharge_condition.csv.gz": "condition at discharge",
    "discharge_disposition.csv.gz": "disposition at discharge",
    "services.csv.gz": "services over the whole stay",
    "gender.csv.gz": "the case already holds demographics",
}
EXCLUDED_ROWS = {
    "physical_exam_vitals.csv.gz": "discharge, interim and unknown timepoints",
    "physical_exam_systems.csv.gz": "discharge, interim and unknown timepoints",
    "major_procedures.csv.gz": "procedures of this admission",
    "pertinent_results.csv.gz": "result text, which has no time and mixes admission and discharge findings",
}


def file_sha256(path):
    digest = hashlib.sha256()
    with open(path, "rb") as stream:
        for block in iter(lambda: stream.read(1 << 22), b""):
            digest.update(block)
    return digest.hexdigest()


def table_rows(archive, name, required=()):
    """Yield one table's rows after checking that its header has every column the trim reads."""
    with archive.open(PREFIX + name) as raw, gzip.open(raw, "rt", newline="") as stream:
        reader = csv.DictReader(stream)
        missing = sorted({"hadm_id", *required} - set(reader.fieldnames or ()))
        if missing:
            raise ValueError(f"{name} lacks the columns {missing}")
        yield from reader


def trim(archive_path, cohort, output):
    """Write the arrival fields for each cohort case whose admission and discharge note match the extract."""
    references = json.loads((cohort / "reference.private.json").read_bytes())
    wanted = {
        str(reference["source_hadm_id"]): (case_id, str(reference["source_note_id"]))
        for case_id, reference in references.items()
    }
    if len(wanted) != len(references):
        raise ValueError("Two cases share one hospital admission")
    csv.field_size_limit(1 << 30)
    with zipfile.ZipFile(archive_path) as archive:
        linked = {
            row["hadm_id"]: wanted[row["hadm_id"]][0]
            for row in table_rows(archive, "admissions.csv.gz", ("note_id",))
            if row["hadm_id"] in wanted and row["note_id"] == wanted[row["hadm_id"]][1]
        }
        cases = {
            case_id: {"source_note_id": wanted[hadm][1], **{section: [] for section, _, _ in KEPT.values()}}
            for hadm, case_id in linked.items()
        }
        for name, (section, row_filter, columns) in KEPT.items():
            field, kept_values = row_filter or (None, None)
            for row in table_rows(archive, name, columns + ((field,) if field else ())):
                case_id = linked.get(row["hadm_id"])
                if case_id and (field is None or row[field] in cast(set[str], kept_values)):
                    cases[case_id][section].append(
                        {column: row[column] for column in columns if row[column] not in ("", None)}
                    )
    payload = {
        "version": VERSION,
        "scope": "evaluator_only",
        "source": {
            "dataset": "MIMIC-IV-Ext MIMIC-Note-Extract 1.0",
            "archive_sha256": file_sha256(archive_path),
            "kept_tables": {name: section for name, (section, _, _) in KEPT.items()},
            "excluded_rows": EXCLUDED_ROWS,
            "dropped_tables": DROPPED,
            "arrival_timepoints": sorted(ARRIVAL_TIMEPOINTS),
        },
        "cohort": {"reference_sha256": file_sha256(cohort / "reference.private.json"), "cases": len(references)},
        "missing_cases": sorted(case_id for hadm, (case_id, _) in wanted.items() if hadm not in linked),
        "cases": dict(sorted(cases.items())),
    }
    output.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    temporary = output.with_name(output.name + ".tmp")
    descriptor = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(descriptor, "w", encoding="utf-8") as stream:
        json.dump(payload, stream, ensure_ascii=False, indent=1)
        stream.write("\n")
    os.replace(temporary, output)
    return {
        "cases": len(references),
        "linked": len(cases),
        "missing": len(payload["missing_cases"]),
        "rows": dict(
            Counter({section: sum(len(case[section]) for case in cases.values()) for section, _, _ in KEPT.values()})
        ),
    }


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=cast(str, __doc__).splitlines()[0])
    parser.add_argument("--archive", type=Path, required=True, help="mimic-iv-ext-note-extract-1.0.zip")
    parser.add_argument("--cohort", type=Path, required=True, help="Cohort folder with reference.private.json")
    parser.add_argument("--output", type=Path, required=True, help="Evaluator-only JSON to write")
    args = parser.parse_args()
    os.umask(0o077)
    # Counts only: the output holds credentialed note content and stays in the authorized environment.
    print(json.dumps(trim(args.archive.resolve(), args.cohort.resolve(), args.output.resolve())))
