"""Role-separated cases. Independent fixtures never read MIMIC source records.

These cases test engineering and workflow behavior. Programmatic checks cover
declared fields, source links and business states; unrestricted clinical
appropriateness is not assessed.
"""

from __future__ import annotations

import json
from collections.abc import Iterable, Mapping
from copy import deepcopy
from pathlib import Path
from typing import Any

from twinhospital.linked.mimic_fhir import CASE_VERSION as FHIR_CASE_VERSION
from twinhospital.linked.mimic_fhir import indexed
from twinhospital.linked.records import RuntimeCase

GROUPS = ("type2_diabetes", "heart_failure", "copd", "pneumonia", "uti")
VERSION = "twinhospital.linked.case/1"
READABLE_CASE_VERSIONS = {VERSION, FHIR_CASE_VERSION}
RUNTIME_KEYS = (
    "schema_version",
    "case_id",
    "patient_key",
    "group",
    "data_kind",
    "split",
    "patient_initial",
    "his_initial",
    "formulary",
    "encounter_setting",
    "formulary_directory",
)


def runtime_visible_case(case: Mapping[str, Any]) -> dict[str, Any]:
    """Separate actor inputs from assessment/source provenance at the boundary."""
    validate_case(case)
    return {key: deepcopy(case[key]) for key in RUNTIME_KEYS if key in case}


def validate_case(case: Any) -> bool:
    if not isinstance(case, dict) or not case.get("case_id") or not case.get("patient_key"):
        raise ValueError("case identity is required")
    if case.get("group") not in GROUPS:
        raise ValueError("undeclared disease group")
    if case.get("data_kind") not in {"synthetic_independent", "mimic_derived", "hospital_derived"}:
        raise ValueError("data origin must be explicit")
    for field in ("patient_initial", "his_initial"):
        if not isinstance(case.get(field), dict):
            raise ValueError(f"{field} must be an object")
    if case.get("encounter_setting", "outpatient") not in {"emergency", "outpatient"}:
        raise ValueError("Unknown encounter setting")
    history = case["his_initial"]
    if case.get("schema_version") == FHIR_CASE_VERSION or "fhir_history" in history:
        if case.get("schema_version") != FHIR_CASE_VERSION or "fhir_history" not in history:
            raise ValueError("The FHIR history contract requires a version 2 case and a history Bundle")
        resources = indexed(history["fhir_history"])
        anchor = resources.get(history.get("fhir_anchor"), {})
        if (
            anchor.get("resourceType") != "Encounter"
            or anchor.get("status") != "finished"
            or not anchor.get("period", {}).get("end")
        ):
            raise ValueError("The initial history requires a completed anchor encounter")
    facts = case["patient_initial"].get("patient_facts", [])
    if not isinstance(facts, list) or len({x.get("fact_id") for x in facts}) != len(facts):
        raise ValueError("patient facts must have unique IDs")
    for fact in facts:
        if fact.get("status") not in {"reported", "unknown", "denied"}:
            raise ValueError("unknown/denied/reported patient facts must remain distinct")
    if case["data_kind"] == "synthetic_independent":
        prov = case.get("provenance", {})
        if prov.get("uses_patient_records") is not False or prov.get("source_dataset") is not None:
            raise ValueError("independent synthetic provenance is required; renamed patient data is not independent")
    if case["data_kind"] == "hospital_derived":
        prov = case.get("provenance", {})
        if prov.get("uses_patient_records") is not True or not prov.get("source_dataset"):
            raise ValueError("hospital-derived cases require a declared source dataset")
    return True


def validate_patient_splits(cases: Iterable[Mapping[str, Any]]) -> bool:
    owners = {}
    seen = set()
    for case in cases:
        validate_case(case)
        if case["case_id"] in seen:
            raise ValueError("duplicate case")
        seen.add(case["case_id"])
        patient = case["patient_key"]
        split = case.get("split")
        if patient in owners:
            raise ValueError("source patient repeated across cases or splits")
        owners[patient] = split
    return True


def write_case(path: Path | str, case: Mapping[str, Any]) -> None:
    validate_case(case)
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    path.write_text(json.dumps(case, ensure_ascii=False, indent=2) + "\n")
    path.chmod(0o600)


def load_case(path: Path | str) -> RuntimeCase:
    case = json.loads(Path(path).read_text())
    validate_case(case)
    return case
