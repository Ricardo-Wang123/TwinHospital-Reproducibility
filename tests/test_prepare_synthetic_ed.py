"""The fictional ED case runs through emergency-v3 and its catalogues agree with each other."""

import json
from copy import deepcopy
from typing import cast

from tests.support.encounters import (
    SoapActors,
    SoapHIS,
    SoapRole,
    diagonal,
    profile_for,
    soap_runner,
    visit_order_holds,
)
from tests.support.prescribing import MODELS
from twinhospital.handoff import prepare_synthetic_ed as fictional
from twinhospital.handoff.prescription_reference import PrescriptionReference, catalogue_keys
from twinhospital.linked import soap_visit
from twinhospital.linked.chart import HistoryChart
from twinhospital.linked.contracts import digest
from twinhospital.linked.formulary_search import FormularyDirectory, directory_for_case
from twinhospital.linked.linked_acceptance import linked_profiles
from twinhospital.linked.run_batch import validate_diagnosis_mapping
from twinhospital.linked.scenario_design import EMERGENCY_V3, execution_checks


def read(path):
    return json.loads(path.read_text(encoding="utf-8"))


def test_the_written_files_agree(tmp_path):
    case = fictional.write(tmp_path)
    path = tmp_path / "cases" / f"{fictional.CASE_ID}.json"
    directory = cast(FormularyDirectory, directory_for_case(read(path), path))
    catalog = read(tmp_path / "catalog.json")
    assert digest(catalog) == directory.mapping_hash and set(catalog) == set(directory.products)
    assert read(tmp_path / "manifest.json")["cases"][0]["case_hash"] == digest(case)
    mapping = validate_diagnosis_mapping(read(tmp_path / "diagnosis_mapping.json"))
    assert case["ed_prescribing_target"]["code"] in mapping
    reference = read(tmp_path / "reference.fictional.json")[fictional.CASE_ID]
    assert reference["ed_primary_icd"]["code"] in mapping
    names = catalogue_keys(directory.orderable_names)
    assert PrescriptionReference.from_expression(reference["medication_expression"], names).names <= names
    sql = (tmp_path / "products.sql").read_text(encoding="utf-8")
    assert all(f"'{p['drug_code']}','{p['name']}'" in sql for p in directory.products.values())
    assert "MIMIC" not in sql and "MIMIC" not in (tmp_path / "conditions.sql").read_text(encoding="utf-8")
    second = tmp_path / "again"
    second.mkdir()
    fictional.write(second)
    for name in ("products.sql", "conditions.sql", "catalog.json", "formulary_directory.json"):
        assert (second / name).read_bytes() == (tmp_path / name).read_bytes()


def test_physician_chart_withholds_story_and_closing_report(tmp_path):
    case = fictional.write(tmp_path)
    chart, record = soap_visit.physician_chart(case, case["his_initial"])
    charted = sum(1 for fact in case["patient_initial"]["patient_facts"] if fact.get("source_refs"))
    assert len(record["withheld_patient_story"]) == charted == 4
    assert len(record["withheld_record_refs"]["closing"]) == 1
    assert "Prior history" in json.dumps(chart["ed_workup"])
    view = HistoryChart(chart).initial_view()
    assert view["allergy_record"]["status"] == "allergy_reported"


class FictionalRole(SoapRole):
    """The scripted v2 role, answering from the fictional patient's facts and formulary."""

    def respond(self, observation):
        action = observation["action"]
        if action == "collect" and observation["elicited_facts"]:
            return {"action": "summary", "fact_ids": ["dyspnea"], "risk_fact_ids": []}
        if action == "answer":
            return {"action": "answer", "expressed_fact_ids": ["dyspnea"], "unanswered": False}
        if action == "prepare_consultation" and observation.get("source_quote_required"):
            return {"action": "report_read", "evidence_quote": "short of breath"}
        if observation["action"] in {"propose_medication_names", "sign_medication_names"}:
            if "Prednisone tablet" not in observation["available_medication_names"]:
                return {"action": "search_formulary", "queries": ["prednisone"], "offset": 0}
            observation = deepcopy(observation)
            observation["available_medication_names"] = ["ExampleMed", "EXAMPLEMED"]
            response = super().respond(observation)
            for item in response.get("medications", []):
                item["name"] = "Prednisone tablet"
            return response
        return super().respond(observation)


class FictionalHIS(SoapHIS):
    """Accepts the fictional product in place of the fixture product that the shared fake expects."""

    def execute(self, operation, payload, context):
        if operation != "order.save":
            return super().execute(operation, payload, context)
        items = payload["items"]
        assert [item["name"] for item in items] == ["Prednisone tablet"] and items[0]["drug_code"].startswith("FICT-")
        result = super().execute(
            operation, {**payload, "items": [{"name": "EXAMPLEMED", "drug_code": "MIM-2"}]}, context
        )
        result["data"]["named_items"] = deepcopy(items)
        self.order_row["adviceDisplayName"] = "Prednisone tablet"
        result["readback"] = [self.order_row]
        return result


class FictionalActors(SoapActors):
    def session(self, scope, role, family):
        return FictionalRole(role, family, self.revise_note)


def test_the_case_completes_the_three_diagonal_workflows(tmp_path):
    case = fictional.write(tmp_path / "case")
    path = tmp_path / "case" / "cases" / f"{fictional.CASE_ID}.json"
    directory = cast(FormularyDirectory, directory_for_case(read(path), path))
    profiles, _ = linked_profiles(MODELS["tool_models"], factorial=True, scenario_design=EMERGENCY_V3)
    for label, conditions in (diagonal(profiles, level) for level in range(3)):
        runner = soap_runner(tmp_path / label, directory=directory)
        runner.factory = FictionalActors()
        runner.backend = FictionalHIS()
        run = runner.run_case(case, run_id=f"fictional:{label}", **conditions)
        assert run["status"] == "completed", (label, run.get("failure_reason"))
        checks = execution_checks(run, profile_for(label, conditions, run), MODELS)
        assert all(checks.values()), (label, checks)
        assert visit_order_holds(run), label
