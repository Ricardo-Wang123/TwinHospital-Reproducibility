"""Arrival-only trimming of MIMIC-Note-Extract, on a fictional archive."""

import csv
import gzip
import importlib.util
import io
import json
import zipfile
from importlib.abc import Loader
from importlib.machinery import ModuleSpec
from typing import cast

import pytest

from twinhospital.paths import REPOSITORY_ROOT


def preparation_script(name):
    path = REPOSITORY_ROOT / "data" / "preparation" / f"{name}.py"
    spec = cast(ModuleSpec, importlib.util.spec_from_file_location(name, path))
    module = importlib.util.module_from_spec(spec)
    cast(Loader, spec.loader).exec_module(module)
    return module


def gz_csv(rows):
    text = io.StringIO()
    writer = csv.DictWriter(text, fieldnames=list(rows[0]))
    writer.writeheader()
    writer.writerows(rows)
    return gzip.compress(text.getvalue().encode())


def fictional_archive(path, module, drop=None):
    tables = {
        "admissions.csv.gz": [
            {"subject_id": "1", "hadm_id": "101", "note_id": "N-101"},
            {"subject_id": "2", "hadm_id": "202", "note_id": "N-other"},
        ],
        "chief_complaint.csv.gz": [
            {"subject_id": "1", "hadm_id": "101", "seq_num": "1", "category": "FINDING", "text": "example cough"}
        ],
        "past_medical_history.csv.gz": [
            {
                "subject_id": "1",
                "hadm_id": "101",
                "seq_num": "1",
                "subject": "PATIENT",
                "family_relation": "",
                "concept_name": "example condition",
                "category": "CONDITION",
                "temporal_status": "CURRENT",
            },
            {
                "subject_id": "1",
                "hadm_id": "101",
                "seq_num": "2",
                "subject": "FAMILY",
                "family_relation": "mother",
                "concept_name": "example family condition",
                "category": "CONDITION",
                "temporal_status": "PAST",
            },
        ],
        "allergies.csv.gz": [
            {"subject_id": "1", "hadm_id": "101", "seq_num": "1", "title": "examplemed", "title_std": "examplemed"}
        ],
        "medications_on_admission.csv.gz": [
            {
                "subject_id": "1",
                "hadm_id": "101",
                "seq_num": "1",
                "name": "Examplemed",
                "presentation_form": "",
                "strength": "1 mg",
                "dose_value": "1",
                "dose_unit": "TAB",
                "dose_redacted": "false",
                "route": "ORAL",
                "frequency": "daily",
                "prn": "false",
                "prn_condition": "",
                "hold": "false",
                "hold_condition": "",
            }
        ],
        "physical_exam_vitals.csv.gz": [
            {
                "subject_id": "1",
                "hadm_id": "101",
                "timepoint": timepoint,
                **dict.fromkeys(module.VITALS, ""),
                "temperature_f": temperature,
                "heart_rate": "90",
                "o2_saturation": "93",
                "warnings": "[]",
            }
            for timepoint, temperature in (("ADMISSION", "101.2"), ("DISCHARGE", "98.6"), ("INTERIM", "99.0"))
        ],
        "physical_exam_systems.csv.gz": [
            {
                "subject_id": "1",
                "hadm_id": "101",
                "timepoint": timepoint,
                "system": "RESP",
                "status": status,
                "abnormal_findings": findings,
            }
            for timepoint, status, findings in (
                ("ADMISSION", "ABNORMAL", "example crackles"),
                ("DISCHARGE", "NORMAL", ""),
            )
        ],
        "major_procedures.csv.gz": [
            {
                "subject_id": "1",
                "hadm_id": "101",
                "seq_num": "1",
                "title": "earlier example procedure",
                "is_previous": "true",
            },
            {
                "subject_id": "1",
                "hadm_id": "101",
                "seq_num": "2",
                "title": "this admission procedure",
                "is_previous": "false",
            },
        ],
        "pertinent_results.csv.gz": [
            {
                "subject_id": "1",
                "hadm_id": "101",
                "seq_num": "1",
                "content_type": "IMAGING_STUDY",
                "start_line": "1",
                "end_line": "2",
                "text_passage": "example passage",
                "summary_topic": "",
                "lab_sample_types": "",
                "microbiology_types": "",
                "imaging_modalities": "XRAY",
                "body_parts": "CHEST",
                "electrophysiology_types": "",
                "pathology_types": "",
            }
        ],
    }
    if drop:
        table, column = drop
        for row in tables[table]:
            del row[column]
    with zipfile.ZipFile(path, "w") as archive:
        for name, rows in tables.items():
            archive.writestr(module.PREFIX + name, gz_csv(rows))


def fictional_cohort(tmp_path):
    cohort = tmp_path / "cohort"
    cohort.mkdir()
    (cohort / "reference.private.json").write_text(
        json.dumps(
            {
                "case-a": {"source_hadm_id": "101", "source_note_id": "N-101"},
                "case-b": {"source_hadm_id": "202", "source_note_id": "N-202"},
            }
        )
    )
    return cohort


def test_trim_keeps_arrival_fields_of_linked_cases(tmp_path):
    module = preparation_script("trim_note_extract")
    archive = tmp_path / "extract.zip"
    fictional_archive(archive, module)
    output = tmp_path / "out" / "note_extract.private.json"
    counts = module.trim(archive, fictional_cohort(tmp_path), output)
    payload = json.loads(output.read_text())
    assert counts == {"cases": 2, "linked": 1, "missing": 1, "rows": counts["rows"]}
    assert payload["missing_cases"] == ["case-b"] and list(payload["cases"]) == ["case-a"]
    case = payload["cases"]["case-a"]
    assert case["admission_vitals"] == [{"temperature_f": "101.2", "heart_rate": "90", "o2_saturation": "93"}]
    assert case["admission_exam"] == [{"system": "RESP", "status": "ABNORMAL", "abnormal_findings": "example crackles"}]
    assert [row["title"] for row in case["prior_procedures"]] == ["earlier example procedure"]
    assert {row["subject"] for row in case["past_medical_history"]} == {"PATIENT", "FAMILY"}
    assert case["pertinent_result_types"] == [
        {"seq_num": "1", "content_type": "IMAGING_STUDY", "imaging_modalities": "XRAY", "body_parts": "CHEST"}
    ]
    assert "text_passage" not in json.dumps(payload)
    assert payload["scope"] == "evaluator_only" and payload["source"]["arrival_timepoints"] == ["ADMISSION"]


def test_trim_refuses_a_table_without_a_kept_column(tmp_path):
    module = preparation_script("trim_note_extract")
    archive = tmp_path / "extract.zip"
    fictional_archive(archive, module, drop=("allergies.csv.gz", "title_std"))
    output = tmp_path / "out" / "note_extract.private.json"
    with pytest.raises(ValueError, match=r"allergies\.csv\.gz lacks the columns \['title_std'\]"):
        module.trim(archive, fictional_cohort(tmp_path), output)
    assert not output.exists()
