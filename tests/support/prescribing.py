"""Fictional prescribing for the test suite."""

import json
from copy import deepcopy

from twinhospital.linked.chart import HistoryChart

DIAGNOSIS = {"code": "R69", "system": "http://hl7.org/fhir/sid/icd-10-cm", "display": "Fixture condition"}


MODELS = {"role_model": "fixture-role", "tool_models": {"tool_a": "fixture-tool"}}


def catalogue():
    return {
        "version": "fixture",
        "native_mapping_sha256": "fixture",
        "official_names": ["ExampleMed", "EXAMPLEMED"],
        "official_formulary_codes": ["fixture"],
        "products": [
            {"drug_code": f"MIM-{i}", "name": name, "source_formulary_code": "fixture"}
            for i, name in enumerate(["ExampleMed", "ExampleMed", "EXAMPLEMED", "EXAMPLEMED"])
        ],
    }


class RecordedRole:
    def __init__(self, role, family):
        self.model_name = MODELS["tool_models"][family] if family else MODELS["role_model"]
        self.role = role

    def respond(self, observation):
        action = observation["action"]
        if action == "prepare_consultation":
            return (
                {"action": "report_read", "evidence_quote": "Fixture complaint"}
                if observation.get("source_quote_required")
                else {"action": "report_read"}
            )
        if action == "collect":
            if observation["elicited_facts"]:
                return {"action": "summary", "fact_ids": ["symptom"], "risk_fact_ids": []}
            return {"action": "ask", "question": "What brought you in?"}
        if action == "answer":
            return {"action": "answer", "expressed_fact_ids": ["symptom"], "unanswered": False}
        if action == "first_intake_followup":
            return {"action": "ask", "question": "Could you describe the symptom?"}
        if action == "request_ed_source_inventory":
            return {"action": "request_available_sources"}
        if action == "assess":
            return {
                "action": "assessment_complete",
                "assessment": "Fixture assessment",
                "plan": "Fixture plan",
                "diagnoses": [{**DIAGNOSIS, "primary": True, "certainty": "working"}],
                "medication_reconciliation": {"status": "partial", "basis": "Fixture chart", "unresolved": []},
                "allergy_assessment": {"status": "none_known", "basis": "Fixture chart"},
            }
        if action in {"propose_medication_names", "sign_medication_names"}:
            name = "EXAMPLEMED" if observation.get("pharmacist_return") else "ExampleMed"
            if name not in observation["available_medication_names"]:
                return {"action": "search_formulary", "queries": [name], "offset": 0}
            if action == "sign_medication_names":
                return {
                    "action": action,
                    "reason": "Fixture decision",
                    "medications": [
                        {
                            "name": name,
                            "reason": "Treat the documented fixture symptom",
                            "evidence_id": next(iter(observation["medication_rationale_sources"])),
                        }
                    ],
                }
            return {"action": action, "medication_names": [name], "reason": "Fixture decision"}
        if action == "review_medication_names":
            decision = "return" if observation["signed_medication_names"] == ["ExampleMed"] else "approve"
            return {"action": action, "decision": decision, "reason": "Fixture review"}
        if action == "decide_ed_disposition":
            return {"action": "ed_disposition", "code": "admit", "reason": "Fixture disposition"}
        if action in {"write_brief", "dictate_addendum", "document"}:
            return {
                "action": {
                    "write_brief": "clinical_brief",
                    "dictate_addendum": "clinical_addendum",
                    "document": "draft",
                }[action],
                "content": {
                    "text": "Subjective\nFixture complaint\nObjective\nFixture findings\n"
                    "Assessment\nFixture assessment\nPlan\n"
                    "Final ED orders: EXAMPLEMED\nED disposition: admit",
                    "source_sequences": [],
                },
            }
        if action == "finalize_note":
            return {"decision": "accept", "reason": "Fixture signed"}
        raise AssertionError(action)


class RecordedHIS:
    """A deterministic readback fixture for the entire ED workflow."""

    def __init__(self):
        self.order = None

    def execute(self, operation, payload, context):
        readback = {}
        if operation == "registration.create":
            data = {"patient_id": "fixture-patient", "encounter_id": "fixture-encounter"}
        elif operation in {"queue.enter", "encounter.begin_consultation"}:
            data = {"encounter_id": context["encounter_id"]}
        elif operation == "history.import":
            self.chart = HistoryChart(payload["history"])
            data = {}
        elif operation == "history.index":
            data = {"history": self.chart.initial_view()}
        elif operation == "history.query":
            data = {"page": self.chart.query(**payload)}
        elif operation == "diagnosis.catalogue":
            data = {"items": [DIAGNOSIS]}
        elif operation == "handoff.save":
            self.report = payload["content"]
            data = {}
        elif operation == "handoff.read":
            data = {"content": self.report}
        elif operation == "consultation.save":
            data = {}
        elif operation == "order.save":
            assert self.order is None and payload["items"] == [{"name": "EXAMPLEMED", "drug_code": "MIM-2"}]
            self.order = payload["order_id"]
            data = {
                "order_id": self.order,
                "status": "draft",
                "native_ids": ["request-1"],
                "named_items": deepcopy(payload["items"]),
                "billing_quantity": {"value": 1, "unit": "catalogue_unit", "source": "system_default"},
            }
            self.order_row = {
                "requestId": "request-1",
                "patientId": context["patient_id"],
                "encounterId": context["encounter_id"],
                "productDefinitionId": "product-2",
                "adviceDisplayName": "EXAMPLEMED",
                "quantity": 1,
                "unitCode": "tablet",
            }
            readback = [self.order_row]
        elif operation == "personnel.registry":
            data = {"signatory_id": "fixture-doctor"}
        elif operation == "order.attest":
            assert payload == {"order_id": self.order, "signatory_id": "fixture-doctor"}
            data = {"order_id": self.order, "status": "signed", "native_ids": ["request-1"]}
            readback = [
                {
                    **self.order_row,
                    "statusEnum": "ACTIVE",
                    "reqAuthoredTime": "2026-01-01T00:00:00",
                    "prescriptionNo": "rx-1",
                    "authoredById": "fixture-doctor",
                }
            ]
        elif operation == "encounter.record_disposition":
            assert context["role"] == "doctor" and payload["order_id"] == self.order
            data = {"code": payload["code"], "document_id": "destination-1"}
            body = {**payload, "physician_id": "fixture-doctor"}
            readback = {
                "id": "destination-1",
                "documentTypeCode": "TH_ED_DISPOSITION",
                "status": "LOCKED",
                "patientId": context["patient_id"],
                "encounterId": context["encounter_id"],
                "content": {"content": [{"content": [{"text": json.dumps(body)}]}]},
            }
        elif operation in {"note.save", "note.revise"}:
            self.note = deepcopy(payload["content"])
            data = {"version": payload["expected_version"] + 1}
        elif operation == "note.attest":
            data = {"status": "locked", "version": payload["version"], "document_id": "fixture-note"}
            readback = {
                "status": "LOCKED",
                "id": "fixture-note",
                "patientId": context["patient_id"],
                "encounterId": context["encounter_id"],
                "content": {"content": [{"content": [{"text": json.dumps(self.note)}]}]},
            }
        else:
            raise AssertionError(operation)
        return {
            "status": "executed",
            "data": data,
            "readback": readback,
            "readback_verified": True,
            "native_effect": True,
        }


def name_case(directory):
    return {
        "case_id": "example",
        "patient_key": "example",
        "data_kind": "mimic_derived",
        "group": "copd",
        "split": "test",
        "encounter_setting": "emergency",
        "ed_prescribing_target": DIAGNOSIS,
        "formulary": [],
        "formulary_directory": directory.descriptor,
        "patient_initial": {
            "patient_facts": [
                {"fact_id": "symptom", "topic": "reported_symptom", "value": "Fixture complaint", "status": "reported"}
            ]
        },
        "his_initial": {
            "time_basis": {
                "ed_prescribing_schedule": "single_prescription_v1",
                "ed_order_checkpoints": [{"decision_seconds": 1, "release_before_seconds": 1}],
            }
        },
    }
