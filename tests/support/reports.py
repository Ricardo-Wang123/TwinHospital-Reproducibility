"""Fictional reports for the test suite."""

from pathlib import Path
from typing import cast

from twinhospital.linked.scenario_design import EMERGENCY_V3


def run_two_drug_batch(tmp_path, base_catalogue, *, verify=False):
    """Run three diagonal emergency-v3 workflows of one fictional case on this catalogue and freeze them as a batch.

    Returns the batch folder, the case rows for the report and the directory.
    """
    import json
    from copy import deepcopy

    from tests.support.encounters import SoapActors, SoapHIS, SoapRole, soap_case
    from tests.support.prescribing import MODELS
    from twinhospital.linked.contracts import digest, runtime_case
    from twinhospital.linked.document_fact_verification import POLICY as DOCUMENT_POLICY
    from twinhospital.linked.formulary_search import FormularyDirectory
    from twinhospital.linked.linked_acceptance import linked_profiles

    directory = FormularyDirectory(base_catalogue)

    class TwoDrugHIS(SoapHIS):
        def execute(self, operation, payload, context):
            if operation == "diagnosis.catalogue":
                return {
                    "status": "executed",
                    "data": {
                        "items": [
                            {
                                "code": "J44.1",
                                "system": "http://hl7.org/fhir/sid/icd-10-cm",
                                "display": "COPD exacerbation",
                            },
                            {"code": "I10", "system": "http://hl7.org/fhir/sid/icd-10-cm", "display": "Hypertension"},
                            {"code": "J18.9", "system": "http://hl7.org/fhir/sid/icd-10-cm", "display": "Pneumonia"},
                        ]
                    },
                    "readback": {},
                    "readback_verified": True,
                    "native_effect": True,
                }
            if operation == "order.save":
                self.order = payload["order_id"]
                self.order_rows = [
                    {
                        "requestId": f"req-{idx}",
                        "patientId": context["patient_id"],
                        "encounterId": context["encounter_id"],
                        "productDefinitionId": f"prod-{idx}",
                        "adviceDisplayName": item["name"],
                        "quantity": 1,
                        "unitCode": "tablet",
                    }
                    for idx, item in enumerate(payload["items"], 1)
                ]
                return {
                    "status": "executed",
                    "data": {
                        "order_id": self.order,
                        "status": "draft",
                        "native_ids": [r["requestId"] for r in self.order_rows],
                        "named_items": deepcopy(payload["items"]),
                        "billing_quantity": {"value": 1, "unit": "catalogue_unit", "source": "system_default"},
                    },
                    "readback": deepcopy(self.order_rows),
                    "readback_verified": True,
                    "native_effect": True,
                }
            if operation == "order.attest":
                signed_rows = [
                    {
                        **row,
                        "statusEnum": "ACTIVE",
                        "reqAuthoredTime": "2026-01-01T00:00:00",
                        "prescriptionNo": f"rx-{idx}",
                        "authoredById": "fixture-doctor",
                    }
                    for idx, row in enumerate(self.order_rows, 1)
                ]
                return {
                    "status": "executed",
                    "data": {
                        "order_id": self.order,
                        "status": "signed",
                        "native_ids": [r["requestId"] for r in self.order_rows],
                    },
                    "readback": signed_rows,
                    "readback_verified": True,
                    "native_effect": True,
                }
            return super().execute(operation, payload, context)

    class TwoDrugRole(SoapRole):
        def __init__(self, role, family, *, wrong_dx=False, discharge=False, revise_note=False, primary_drug=True):
            super().__init__(role, family, revise_note=revise_note)
            self.wrong_dx = wrong_dx
            self.discharge = discharge
            self.primary_drug = primary_drug

        def respond(self, observation):
            action = observation["action"]
            if action == "record_diagnosis" and self.diagnosis_turns >= 1:
                primary_dx = (
                    {"code": "J18.9", "system": "http://hl7.org/fhir/sid/icd-10-cm", "display": "Pneumonia"}
                    if self.wrong_dx
                    else {
                        "code": "J44.1",
                        "system": "http://hl7.org/fhir/sid/icd-10-cm",
                        "display": "COPD exacerbation",
                    }
                )
                return {
                    "action": "assessment_complete",
                    "assessment": "Fixture assessment",
                    "plan": "Fixture goals",
                    "diagnoses": [
                        {**primary_dx, "primary": True, "certainty": "working"},
                        {
                            "code": "I10",
                            "system": "http://hl7.org/fhir/sid/icd-10-cm",
                            "display": "Hypertension",
                            "primary": False,
                            "certainty": "working",
                        },
                    ],
                    "medication_reconciliation": {"status": "partial", "basis": "Fixture chart", "unresolved": []},
                    "allergy_assessment": {"status": "none_known", "basis": "Fixture chart"},
                }
            if action in {"propose_medication_names", "sign_medication_names"}:
                wanted = ["DrugPrimary", "DrugSecondary"] if self.primary_drug else ["DrugSecondary"]
                missing = [name for name in wanted if name not in observation["available_medication_names"]]
                if missing:
                    return {"action": "search_formulary", "queries": missing, "offset": 0}
                if action == "propose_medication_names":
                    meds = (
                        [{"name": "DrugPrimary", "problem_id": "p1"}, {"name": "DrugSecondary", "problem_id": "p2"}]
                        if self.primary_drug
                        else [{"name": "DrugSecondary", "problem_id": "p2"}]
                    )
                    return {"action": action, "reason": "Fixture proposal", "medications": meds}
                ev = next(iter(observation["medication_rationale_sources"]))
                meds = (
                    [
                        {"name": "DrugPrimary", "problem_id": "p1", "reason": "Primary", "evidence_id": ev},
                        {"name": "DrugSecondary", "problem_id": "p2", "reason": "Secondary", "evidence_id": ev},
                    ]
                    if self.primary_drug
                    else [{"name": "DrugSecondary", "problem_id": "p2", "reason": "Secondary only", "evidence_id": ev}]
                )
                return {
                    "action": action,
                    "reason": "Fixture plan",
                    "medications": meds,
                    "disposition": {
                        "code": "discharge" if self.discharge else "admit",
                        "reason": "Fixture disposition",
                    },
                }
            if action == "review_medication_names":
                return {"action": action, "decision": "approve", "reason": "Approved"}
            return super().respond(observation)

    class TwoDrugActors(SoapActors):
        def __init__(self, **opts):
            super().__init__(revise_note=opts.get("revise_note", False))
            self.opts = opts

        def session(self, scope, role, family):
            return TwoDrugRole(role, family, **self.opts)

    case = soap_case(directory)
    bundle = tmp_path / "inputs"
    (bundle / "cases").mkdir(parents=True)
    (bundle / "formulary_directory.json").write_text(json.dumps(base_catalogue), encoding="utf-8")
    case_path = bundle / "cases" / "example.json"
    case_path.write_text(json.dumps(case), encoding="utf-8")

    profiles, _ = linked_profiles(MODELS["tool_models"], factorial=True, scenario_design=EMERGENCY_V3)
    diagonal = [
        item
        for item in profiles.items()
        if len({c.workflow for c in item[1].values()}) == 3
        and item[0]
        in (
            next(
                k
                for k, v in profiles.items()
                if v["preconsult"].workflow == "direct_consultation"
                and v["prescription"].workflow == "physician_prescribing"
                and v["documentation"].workflow == "manual_documentation"
            ),
            next(
                k
                for k, v in profiles.items()
                if v["preconsult"].workflow == "report_before_consultation"
                and v["prescription"].workflow == "ai_first_prescribing"
                and v["documentation"].workflow == "brief_to_note"
            ),
            next(
                k
                for k, v in profiles.items()
                if v["preconsult"].workflow == "report_during_consultation"
                and v["prescription"].workflow == "physician_first_prescribing"
                and v["documentation"].workflow == "postvisit"
            ),
        )
    ]
    assert len(diagonal) == 3

    # Run 0: right dx, DrugPrimary (p1) + DrugSecondary (p2), admit, unchanged draft.
    # Run 1: right dx, DrugSecondary (p2) ONLY (primary problem uncovered!), discharge (not admitted!), revised draft.
    # Run 2: wrong dx (pneumonia vs COPD), DrugPrimary (p1) + DrugSecondary (p2), admit, unchanged draft.
    options = [
        dict(wrong_dx=False, discharge=False, revise_note=False, primary_drug=True),
        dict(wrong_dx=False, discharge=True, revise_note=True, primary_drug=False),
        dict(wrong_dx=True, discharge=False, revise_note=False, primary_drug=True),
    ]
    batch = tmp_path / "v3_batch"
    batch.mkdir()
    attempts, profile_rows = {}, []
    for (label, conditions), opts in zip(diagonal, options, strict=True):
        from twinhospital.linked.clinical import LinkedEncounterRunner

        runner = LinkedEncounterRunner(
            TwoDrugActors(**opts),
            TwoDrugHIS(),
            medication_directory=directory,
            close_prescription_loop=True,
            verify_document_facts=verify,
            medication_names_only=True,
            scenario_design=EMERGENCY_V3,
            shared_intake_directory=tmp_path / "intake",
            output_dir=batch / "example" / label / "runs",
            limits={"max_note_revisions": 2},
        )
        run = runner.run_case(case, run_id=f"v3_batch:example:{label}", **conditions)
        assert run["status"] == "completed", (label, run.get("failure_reason"))
        details = {task: condition.to_dict() for task, condition in conditions.items()}
        profile_rows.append({"label": label, "conditions": details, "config_id": run["config_id"]})
        attempts[label] = {
            "status": run["status"],
            "config_id": run["config_id"],
            "result_path": str(next(cast(Path, runner.output_dir).glob("*/run.json"))),
        }

    (batch / "batch_summary.json").write_text(
        json.dumps({"session_started_at": "fixture", "cases": [{"case_id": "example", "attempts": attempts}]}),
        encoding="utf-8",
    )
    (batch / "specification.json").write_text(
        json.dumps(
            {
                "scenario_design": EMERGENCY_V3,
                "prescribing_diagnosis": "own_assessment",
                "medication_names_only": True,
                "models": MODELS,
                **({"document_fact_verification_policy": DOCUMENT_POLICY} if verify else {}),
                "cases": [{"case_id": "example", "group": "copd", "runtime_input_hash": digest(runtime_case(case))}],
                "linked_acceptance": {"profiles": profile_rows, "planned_unique_encounters": 3},
            }
        ),
        encoding="utf-8",
    )
    return batch, [{**case, "path": str(case_path)}], directory
