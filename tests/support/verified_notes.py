"""Fictional verified notes for the test suite."""

from copy import deepcopy

from tests.support.encounters import SoapActors, SoapRole, soap_case, soap_runner
from tests.support.prescribing import MODELS, catalogue
from twinhospital.linked.formulary_search import FormularyDirectory
from twinhospital.linked.linked_acceptance import linked_profiles


def _rich_fictional_case(directory):
    case = soap_case(directory)
    case["patient_initial"]["patient_facts"] = [
        {
            "fact_id": "dyspnea",
            "topic": "reported_symptom",
            "status": "reported",
            "value": "Shortness of breath for three days",
            "source_refs": ["src_aaaaaaaaaaaaaaaaaaaaaaaa"],
        },
        {"fact_id": "no_cp", "topic": "reported_symptom", "status": "denied", "value": "Denies chest pain"},
        {
            "fact_id": "allergy",
            "topic": "allergy_history",
            "status": "reported",
            "value": "Allergic to Penicillin (rash)",
            "allergens": [{"name": "Penicillin", "reaction": "rash"}],
        },
        {
            "fact_id": "home_med",
            "topic": "home_medication",
            "status": "reported",
            "value": "Takes Tiotropium 18 mcg daily at home",
        },
    ]
    case["his_initial"]["allergy_record"] = {
        "status": "allergy_reported",
        "items": [{"name": "Penicillin", "reaction": "rash"}],
    }
    case["his_initial"]["current_observations"] = [
        {
            "record_id": "obs_" + "1" * 24,
            "name": "Heart rate",
            "value_raw": "104",
            "unit_raw": "beats/min",
            "status": "final",
            "available_at": "physician_consultation",
            "source_kind": "Fixture triage",
            "time": {"recorded_offset_hours": 0.1},
        },
        {
            "record_id": "obs_" + "2" * 24,
            "name": "Temperature",
            "value_raw": "99.0",
            "unit_raw": "F",
            "status": "final",
            "available_at": "physician_consultation",
            "source_kind": "Fixture triage",
            "time": {"recorded_offset_hours": 0.1},
        },
        {
            "record_id": "obs_" + "3" * 24,
            "name": "Blood pressure",
            "value_raw": "148/86",
            "unit_raw": "mmHg",
            "status": "final",
            "available_at": "physician_consultation",
            "source_kind": "Fixture triage",
            "time": {"recorded_offset_hours": 0.1},
        },
    ]
    case["his_initial"]["ed_diagnostic_reports"] = [
        {
            "record_id": "obs_" + "4" * 24,
            "name": "Lactate",
            "value_raw": "1.0",
            "unit_raw": "mmol/L",
            "status": "final",
            "available_at": "presentation",
            "source_kind": "Fixture laboratory",
            "time": {"recorded_offset_hours": 0.1},
        },
    ]
    case["his_initial"]["ed_workup"] = [
        {
            "kind": "ed_diagnostic_finding",
            "display": "Diffuse expiratory wheezes bilaterally",
            "status": "documented",
            "source_kind": "Fixture exam",
            "source_ref": "src_" + "f" * 24,
        },
        {
            "kind": "ed_diagnostic_finding",
            "display": "No murmur",
            "status": "documented",
            "source_kind": "Fixture examination",
            "source_ref": "src_" + "d" * 24,
        },
        {
            "kind": "ed_collateral_history",
            "display": "Prior history: COPD and hypertension",
            "status": "documented",
            "source_kind": "Fixture hx",
            "source_ref": "src_" + "e" * 24,
        },
    ]
    return case


def clean_note_sections():
    return {
        "Subjective": {
            "Chief Complaint": ["Shortness of breath"],
            "History of Present Illness": ["Shortness of breath for three days", "Denies chest pain"],
            "Past Medical History": ["COPD", "Hypertension"],
            "Medications": ["Tiotropium 18 mcg daily"],
            "Allergies": ["Penicillin (rash)"],
            "Family and Social History": ["none recorded"],
        },
        "Objective": {
            "Vital Signs": ["Heart rate 104 bpm", "Temperature 37.2 C", "Blood pressure 148/86 mmHg"],
            "Physical Examination": ["Diffuse expiratory wheezes bilaterally"],
            "Results": ["Lactate 1.0 mmol/L", "ECG: fixture rhythm"],
        },
        "Assessment": "Acute exacerbation of COPD based on dyspnea and wheezing.",
    }


class RichNoteRole(SoapRole):
    def __init__(self, role, family, *, sections=None, revise_to=None):
        super().__init__(role, family)
        self.custom_sections = sections
        self.revise_to = revise_to

    def respond(self, observation):
        action = observation["action"]
        if action == "answer":
            ids = [f["fact_id"] for f in observation["patient_memory"]["patient_facts"]]
            return {"action": "answer", "expressed_fact_ids": ids, "unanswered": False}
        if action == "document":
            return {
                "action": "draft",
                "content": {
                    "sections": deepcopy(self.custom_sections or clean_note_sections()),
                    "source_sequences": [],
                },
            }
        if action == "finalize_note" and self.revise_to is not None:
            return {
                "decision": "revise",
                "reason": "Fixed omission at review",
                "finalized": True,
                "content": {"sections": deepcopy(self.revise_to), "source_sequences": []},
            }
        return super().respond(observation)


class RichActors(SoapActors):
    def __init__(self, sections=None, revise_to=None):
        super().__init__()
        self.sections = sections
        self.revise_to = revise_to

    def session(self, scope, role, family):
        return RichNoteRole(role, family, sections=self.sections, revise_to=self.revise_to)


def run_signed_encounter(tmp_path, *, sections=None, revise_to=None, workflow_index=0):
    directory = FormularyDirectory(catalogue())
    case = _rich_fictional_case(directory)
    profiles, _ = linked_profiles(MODELS["tool_models"], factorial=True, scenario_design="emergency-v3")
    label, conditions = list(profiles.items())[workflow_index]
    runner = soap_runner(
        tmp_path / label, directory=directory, actors=RichActors(sections=sections, revise_to=revise_to)
    )
    run = runner.run_case(case, run_id=f"v3:{label}", **conditions)
    assert run["status"] == "completed", run.get("failure_reason")
    return run, case
