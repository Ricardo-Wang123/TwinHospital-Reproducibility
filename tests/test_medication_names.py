from copy import deepcopy
from itertools import product
import json

import pytest

from twinhospital.handoff.ed_metrics import compare_initial_ed_diagnosis
from twinhospital.handoff.mimic_formulary import VERSION, add_name_entries, fixture, products, recorded_labels
from twinhospital.handoff.medication_reference import PRIMARY_SCOPE, product_ingredients
from twinhospital.handoff.medication_name_results import (
    compare_names,
    compare_primary_ingredients,
    name_discrepancy_summary,
    write_medication_name_report,
)
from twinhospital.linked.chart import HistoryChart
from twinhospital.linked.clinical import LinkedEncounterRunner
from twinhospital.linked.contracts import WorkflowFailure, digest, runtime_case
from twinhospital.linked.emergency import note_order_disposition_check, stored_note_body, verified_closure
from twinhospital.linked.document_fact_verification import (
    POLICY as DOCUMENT_POLICY,
    dictated_facts,
    score_intake,
    score_soap,
    verified_audits,
)
from twinhospital.linked.intake import intake_summary
from twinhospital.linked.formulary_search import FormularyDirectory
from twinhospital.linked.linked_acceptance import linked_profiles
from twinhospital.linked.medication_names import response_errors
from twinhospital.linked.medication_rationale import PLAN_START, carry_into_note, note_rationales_match
from twinhospital.linked.native_his import ROLE_SETTINGS, NativeOpenHISPort
from twinhospital.linked.scenario_design import EMERGENCY_V3, execution_checks


DIAGNOSIS = {"code": "R69", "system": "http://hl7.org/fhir/sid/icd-10-cm", "display": "Fixture condition"}
MODELS = {"role_model": "fixture-role", "tool_models": {"tool_a": "fixture-tool"}}


@pytest.mark.parametrize(
    ("reference", "code", "status", "group_match", "exact"),
    [
        ({"code": "E1165", "icd_version": 10}, "E11.65", "scored", True, True),
        ({"code": "E1165", "icd_version": 10}, "E11.9", "scored", True, False),
        ({"code": "E1165", "icd_version": 10}, "I50.9", "scored", False, False),
        ({"code": "5990", "icd_version": 9}, "N39.0", "different_icd_system", True, None),
    ],
)
def test_initial_ed_diagnosis_keeps_group_and_exact_code_separate(reference, code, status, group_match, exact):
    run = {
        "calls": [
            {
                "sequence": 1,
                "status": "completed",
                "role": "doctor",
                "observation": {"action": "assess"},
                "response": {
                    "action": "assessment_complete",
                    "diagnoses": [
                        {**DIAGNOSIS, "code": code, "primary": True},
                        {**DIAGNOSIS, "code": "E11.65", "primary": False},
                    ],
                },
            }
        ]
    }
    comparison = compare_initial_ed_diagnosis(run, {"ed_primary_icd": reference})
    assert (comparison["status"], comparison["group_match"], comparison["exact_code_match"]) == (
        status,
        group_match,
        exact,
    )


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


def test_name_discrepancies_count_additions_per_prescription():
    directory = {"A", "B", "C", "D"}
    reference = {"medication_names": ["A", "B"]}
    comparisons = [
        compare_names(names, reference, directory) for names in (["A", "B"], ["A"], ["A", "B", "C", "D"], ["A", "C"])
    ]
    unavailable = {"medication_evidence": {"fixture": {"ed_orders": [{"drug": ["Z"]}]}}}
    comparisons.append(compare_names(["A"], unavailable, directory))
    assert name_discrepancy_summary(comparisons) == {
        "eligible_prescriptions": 4,
        "prescriptions_with_additional_names": 2,
        "additional_prescription_rate": 0.5,
        "categories": {"exact": 1, "omission_only": 1, "additional_only": 1, "omission_and_additional": 1},
        "rates": {"exact": 0.25, "omission_only": 0.25, "additional_only": 0.25, "omission_and_additional": 0.25},
    }
    assert name_discrepancy_summary(comparisons[-1:])["additional_prescription_rate"] is None


def test_exact_name_membership_and_reference_replacement():
    directory = FormularyDirectory(catalogue())
    assert directory.search_names("ExampleMed")["names"] == ["ExampleMed", "EXAMPLEMED"]
    assert directory.search_names("examplemed", 1)["total"] == 2
    request = {"action": "sign_medication_names", "available_medication_names": list(directory.orderable_names)}
    answer = {"action": request["action"], "reason": "Fixture decision"}
    assert response_errors(request, {**answer, "medication_names": ["examplemed"]})
    assert response_errors(request, {**answer, "medication_names": ["ExampleMed", "ExampleMed"]})
    assert not response_errors(request, {**answer, "medication_names": ["ExampleMed", "EXAMPLEMED"]})
    mimic = {"medication_evidence": {"fixture": {"ed_orders": [{"drug": ["examplemed"]}]}}}
    old = compare_names(["ExampleMed"], mimic, directory.orderable_names)
    assert old["unavailable_reference_names"] == [] and old["missing_selectable"] == []
    assert old["exact_match"] is True
    assert (
        compare_names(["ExampleMed"], {"medication_names": ["EXAMPLEMED"]}, directory.orderable_names)["exact_match"]
        is True
    )
    assert (
        compare_names(["ExampleMed"], {"medication_names": ["ExampleMed"]}, directory.orderable_names)["exact_match"]
        is True
    )


def test_signature_requires_a_visible_source_for_each_selected_name():
    obs = {
        "action": "sign_medication_names",
        "available_medication_names": ["ExampleMed", "OtherMed"],
        "medication_rationale_sources": {"E1": {"excerpt": "Fixture finding"}},
    }
    response = {
        "action": obs["action"],
        "reason": "Fixture decision",
        "medications": [
            {"name": "ExampleMed", "reason": "Indicated by the fixture finding", "evidence_id": "E1"},
            {"name": "OtherMed", "reason": "Another documented indication", "evidence_id": "E1"},
        ],
    }
    assert not response_errors(obs, response)
    invalid = deepcopy(response)
    invalid["medications"][1]["evidence_id"] = "E99"
    assert "OtherMed" in response_errors(obs, invalid)[0]
    invalid["medications"][1]["name"] = "ExampleMed"
    assert response_errors(obs, invalid)
    correction = {**obs, "schema_correction": {"preserve_medication_names": ["ExampleMed", "OtherMed"]}}
    assert response_errors(correction, {**response, "medications": response["medications"][:1]})


def test_copying_only_the_rationale_heading_does_not_invalidate_the_locked_plan():
    rationales = [
        {
            "name": "ExampleMed",
            "reason": "Treat the documented symptom",
            "evidence_id": "E1",
            "evidence": {"source": "Patient report", "source_locator": "2", "excerpt": "Fixture complaint"},
        }
    ]
    content = {"text": "Plan: Documented plan\n" + PLAN_START + "\nRetain the physician addition."}
    signed = carry_into_note(content, rationales)
    assert signed["text"].count(PLAN_START) == 1
    assert "Retain the physician addition." in signed["text"]
    assert carry_into_note(signed, rationales) == signed
    legacy = {**signed, "text": signed["text"].replace("Plan: Documented plan", "Plan: Documented plan\n" + PLAN_START)}
    assert note_rationales_match(legacy, rationales)
    altered = {**legacy, "text": legacy["text"].replace("Fixture complaint", "A different finding")}
    assert not note_rationales_match(altered, rationales)


@pytest.mark.parametrize(
    "authored",
    [
        "Final ED orders: none | none\nED disposition: admit",
        "**Final ED orders:** WrongMed | ED disposition: admit",
        "Signed medication orders:\nEXAMPLEMED\nED disposition: admit",
        "- 最终ED指令：WrongMed\nED disposition: admit",
    ],
)
def test_saved_final_order_field_is_generated_from_openhis(authored):
    original = {"text": "Plan: Preserve the documented home medication history.\n" + authored}
    order = {"order_id": "approved-order", "medication_names": ["EXAMPLEMED"], "native_request_ids": ["request-1"]}
    rationales = [
        {
            "name": "EXAMPLEMED",
            "reason": "Documented reason",
            "evidence_id": "E1",
            "evidence": {"source": "Patient report", "source_locator": "2", "excerpt": "Fixture complaint"},
        }
    ]
    output = carry_into_note(original, rationales, order=order)
    assert "Preserve the documented home medication history." in output["text"]
    assert "ED disposition: admit" in output["text"]
    assert output["text"].count("Final ED orders: EXAMPLEMED") == 1
    assert "WrongMed" not in output["text"] and "none | none" not in output["text"]
    assert output["approved_medication_order_id"] == order["order_id"]
    assert carry_into_note(output, rationales, order=order) == output
    assert note_rationales_match(output, rationales, order=order)
    assert not note_rationales_match(output, rationales, order={**order, "order_id": "another-order"})


@pytest.mark.parametrize(
    ("plan", "expected"),
    [
        ("**Final ED orders:** EXAMPLEMED | **OtherMed**", "match"),
        ("Final ED orders:**OtherMed** | EXAMPLEMED", "match"),
        ("Final ED orders: ExampleMed | **OtherMed**", "conflict"),
        ("Final ED orders: EXAMPLEMED", "conflict"),
        ("Final ED orders: EXAMPLEMED | **OtherMed** | AnExtraMed", "conflict"),
        ("Final ED orders:", "unrecorded"),
        ("Consider EXAMPLEMED if needed.", "unrecorded"),
        ("No ED medications were ordered.", "conflict"),
    ],
)
def test_name_note_checks_explicit_plan_against_exact_names(plan, expected):
    text = (
        "Subjective: Fixture complaint\nObjective: Fixture findings\n"
        f"Assessment: Fixture assessment\nPlan:\n{plan}\nED disposition: admit"
    )
    assert note_order_disposition_check(text, ["**OtherMed**", "EXAMPLEMED"], "admit", exact_medication_names=True) == {
        "medication": expected,
        "disposition": "match",
    }


def test_source_preparation_labels_do_not_prevent_ingredient_comparison():
    products = [{"name": name} for name in ("Ipratropium", "Insulin Human Regular", "Insulin")]
    by_name = {p["name"]: product_ingredients(p) for p in products}
    available = set().union(*by_name.values())
    for name, order_label, ingredient in (
        ("Ipratropium", "Ipratropium Bromide Neb", "ipratropium"),
        (
            "Insulin Human Regular",
            "Insulin Human Regular 100 Units / 100 mL 0.9% Sodium Chloride",
            "insulin human regular",
        ),
    ):
        reference = {
            "scope": PRIMARY_SCOPE,
            "continued": [],
            "added": [ingredient],
            "medication_evidence": {ingredient: {"ed_orders": [{"drug": [order_label]}]}},
        }
        assert compare_names([name], reference, by_name.keys())["exact_match"] is None
        assert compare_primary_ingredients([name], reference, by_name, available)["exact_match"] is True
        assert compare_primary_ingredients(["Insulin"], reference, by_name, available)["exact_match"] is False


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


class RecordedActors:
    def session(self, scope, role, family):
        return RecordedRole(role, family)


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


def test_intake_scoring_flags_changed_and_omitted_facts():
    observation = {
        "elicited_facts": [
            {"fact_id": "duration", "topic": "duration", "status": "reported", "value": "two days"},
            {"fact_id": "negated", "topic": "fever", "status": "reported", "value": "denies fever"},
        ],
        "unanswered_questions": [],
    }
    report = deepcopy(intake_summary(observation, {"fact_ids": ["duration"]})["content"])
    report["facts"][0]["value"] = "two weeks"
    report["text"] = "Patient reports two weeks."
    report["facts"].append({"fact_id": "new", "topic": "pain", "status": "reported", "value": "chest pain"})
    score = score_intake(observation, report)
    assert score["contradictory"] == score["unsupported"] == 1
    assert score["fact_accuracy"] == score["fact_coverage"] == 0
    assert score["missing_fact_ids"] == ["duration", "negated"]
    assert score["rendered_text_matches"] is False


def test_soap_scoring_distinguishes_citation_mismatch_and_unsupported():
    facts = [{"id": "O-0123456789ab", "section": "Objective", "text": "Glucose: 110 mg/dL"}]
    note = {
        "text": (
            "Subjective: Clinical narrative.\nObjective:\nO-0123456789ab | Glucose: 101 mg/dL\n"
            "O-0123456789ac | Temperature 37 C\nAssessment: Working assessment.\n"
            "Plan: Observe.\nFinal ED orders: ExampleMed\nED disposition: admit"
        )
    }
    score = score_soap(note, facts, version=1, medication_ids=["ExampleMed"], disposition="admit")
    assert score["sections"]["Objective"]["citation_mismatches"] == 1
    assert score["sections"]["Objective"]["unsupported"] == 1
    assert score["sections"]["Subjective"]["unscored_lines"] == 1
    assert score["fact_accuracy"] == score["fact_coverage"] == 0
    assert score["plan"] == {"medication": "match", "disposition": "match"}


def test_citation_without_space_before_pipe_is_scored():
    facts = [{"id": "O-0123456789ab", "section": "Objective", "text": "Glucose: 110 mg/dL"}]
    note = {
        "text": "Subjective: Recorded.\nObjective:\nO-0123456789ab| Glucose: 110 mg/dL\n"
        "Assessment: Reviewed.\nPlan: Observe."
    }
    score = score_soap(note, facts, version=1, medication_ids=[], disposition=None)
    assert score["sections"]["Objective"]["unscored_lines"] == 0
    assert score["supported"] == 1


def test_locked_note_readback_must_hold_one_text_node():
    body = json.dumps({"text": "Subjective: Recorded."})
    one = {"content": json.dumps({"content": [{"content": [{"text": body}]}]})}
    assert stored_note_body(one) == {"text": "Subjective: Recorded."}
    two = {"content": {"content": [{"content": [{"text": body}, {"text": body}]}]}}
    with pytest.raises(WorkflowFailure, match="unexpected stored document structure"):
        stored_note_body(two)


def test_objective_fact_cited_with_and_without_time_counts_once():
    reading = "Glucose: 110 mg/dL"
    fact = {"id": "O-0123456789ab", "section": "Objective", "text": reading + " (recorded 2.3 h from episode start)"}
    lines = "\n".join(
        [f"{fact['id']} | {reading}", f"{fact['id']} | {fact['text']}", "O-0123456789ac | Temperature 37 C"]
    )
    note = {"text": f"Subjective: Recorded.\nObjective:\n{lines}\nAssessment: Reviewed.\nPlan: Observe."}
    section = score_soap(note, [fact], version=1, medication_ids=[], disposition=None)["sections"]["Objective"]
    assert (section["supported"], section["tested"], section["repeated_lines"]) == (1, 2, 1)
    assert section["fact_accuracy"] == 0.5


def test_diagnostic_value_can_be_dictated_without_its_timestamp():
    reading = "Glucose: 110 mg/dL"
    fact = {"id": "O-0123456789ab", "section": "Objective", "text": reading + " (recorded 2.3 h from episode start)"}
    line = f"{fact['id']} | {reading}"
    forwarded = dictated_facts({"clinical_addendum": {"text": line}}, [fact])
    assert forwarded == [{**fact, "text": reading, "source": "clinical_addendum"}]
    wrong_time = line + " (recorded 3.2 h from episode start)"
    assert dictated_facts({"clinical_addendum": {"text": wrong_time}}, [fact]) == []
    note_text = "Subjective: Recorded.\nObjective:\n{}\nAssessment: Reviewed.\nPlan: Observe."
    for claim, expected in ((line, 1), (wrong_time, 0), (line.replace("110", "111"), 0)):
        score = score_soap({"text": note_text.format(claim)}, [fact], version=1, medication_ids=[], disposition=None)
        assert score["supported"] == expected


def test_returned_chart_page_and_unanswered_question_do_not_repeat():
    chart = {"action": "read_history", "section": "historical_orders", "term": "Example", "offset": 0, "limit": 5}
    ask = {"action": "ask", "question": "Any other detail?"}
    observation = {"action": "sign_medication_names", "answered_requests": [chart, ask]}
    assert response_errors(observation, {**chart, "term": " example "})
    assert response_errors(observation, {**ask, "question": "any other detail"})
    assert not response_errors(observation, {**chart, "offset": 5})
    assert not response_errors(observation, {**ask, "question": "When did it start?"})


def test_patient_rephrasing_without_new_facts_ends_intake_inquiry(tmp_path):
    from test_soap_visit import SoapHIS, SoapRole, soap_case

    class RephrasingRole(SoapRole):
        question_number = 0

        def respond(self, observation):
            if observation["action"] == "interview":
                self.question_number += 1
                assert self.question_number <= 5
                return {
                    "action": "ask",
                    "question_purpose": "diagnostic",
                    "question": f"Please describe the same concern, question {self.question_number}.",
                    **({"recipient": "patient"} if observation.get("question_recipients") else {}),
                }
            return super().respond(observation)

    class Roles:
        def session(self, scope, role, family):
            return RephrasingRole(role, family)

    directory = FormularyDirectory(catalogue())
    profiles, _ = linked_profiles(MODELS["tool_models"], factorial=True, scenario_design=EMERGENCY_V3)
    runner = LinkedEncounterRunner(
        Roles(),
        SoapHIS(),
        medication_directory=directory,
        close_prescription_loop=True,
        medication_names_only=True,
        output_dir=tmp_path,
    )
    run = runner.run_case(soap_case(directory), run_id="nonprogressing-intake", **next(iter(profiles.values())))
    assert run["status"] == "completed", run.get("failure_reason")
    assert sum(e["event"] == "consultation_inquiry_no_progress" for e in run["events"]) == 1
    assert verified_closure(run)["medication_names"] == ["EXAMPLEMED"]


@pytest.mark.parametrize("coding_mode", ["mapped", "suggestion", "new_lookup"])
def test_native_coding_preserves_physician_findings_and_order(tmp_path, coding_mode):
    from twinhospital.linked.diagnosis_codes import display_candidates

    primary = {**DIAGNOSIS, "primary": True, "certainty": "working"}
    secondary = {
        **DIAGNOSIS,
        "code": "X00.17",
        "display": "Unmapped fixture finding",
        "primary": False,
        "certainty": "working",
    }
    options = [{**DIAGNOSIS, "code": "R68.1"}, {**DIAGNOSIS, "code": "R68.2"}]
    assert display_candidates(DIAGNOSIS, [*reversed(options), {**DIAGNOSIS, "system": "other"}]) == options

    from test_soap_visit import SoapHIS, SoapRole, soap_case

    class Role(SoapRole):
        def respond(self, observation):
            if observation["action"] == "resolve_diagnosis_coding":
                if coding_mode == "new_lookup" and not observation["coding_options"]:
                    return {"action": "lookup_diagnosis_code", **options[1]}
                expected_options = options if coding_mode == "suggestion" else [options[1]]
                assert coding_mode != "mapped" and observation["coding_options"] == expected_options
                return {
                    "action": "coded_diagnoses",
                    "coding_option": len(expected_options) - 1,
                    "reason": "Selected the matching code",
                }
            answer = super().respond(observation)
            if observation["action"] == "record_diagnosis" and answer["action"] == "assessment_complete":
                answer["diagnoses"] = [
                    deepcopy(secondary),
                    {**primary, "code": "R00.99"} if coding_mode != "mapped" else deepcopy(primary),
                ]
            return answer

    class Roles:
        def session(self, scope, role, family):
            return Role(role, family)

    class HIS(SoapHIS):
        def execute(self, operation, payload, context):
            result = super().execute(operation, payload, context)
            if operation == "diagnosis.catalogue" and payload.get("codes"):
                codes = {row["code"]: row for row in payload["codes"]}
                if coding_mode == "suggestion" and "R00.99" in codes:
                    result["data"]["coding_candidates"] = [{"requested": codes["R00.99"], "matches": options}]
                if coding_mode == "new_lookup" and options[1]["code"] in codes:
                    result["data"]["items"] = [options[1]]
            if operation == "consultation.save":
                self.consult = deepcopy(payload["content"])
            return result

    directory = FormularyDirectory(catalogue())
    profiles, _ = linked_profiles(MODELS["tool_models"], factorial=True, scenario_design=EMERGENCY_V3)
    port = HIS()
    runner = LinkedEncounterRunner(
        Roles(),
        port,
        medication_directory=directory,
        close_prescription_loop=True,
        medication_names_only=True,
        output_dir=tmp_path,
    )
    run = runner.run_case(soap_case(directory), run_id="coding-example", **next(iter(profiles.values())))
    assert run["status"] == "completed", run.get("failure_reason")
    expected = {**primary, **options[1]} if coding_mode != "mapped" else primary
    assert run["artifacts"]["consultation"]["diagnoses"] == [secondary, expected]
    assert port.consult["diagnoses"] == [expected]
    assert port.consult["uncoded_secondary_diagnoses"] == [secondary]
    assert verified_closure(run)["medication_names"] == ["EXAMPLEMED"]


def test_handoff_receipt_requires_an_actual_delivered_fact():
    from twinhospital.linked.emergency import normalize_intake_receipt, review_quote_source

    obs = {
        "action": "prepare_consultation",
        "handoff": {"text": "", "facts": [{"fact_id": "detail", "value": "这是原文里的检查结果"}]},
    }

    def source(**values):
        reply = normalize_intake_receipt({"action": "report_read", **values}, obs)
        return review_quote_source(reply.get("evidence_quote"), obs, [])

    assert source(evidence_fact_id="detail") == 0
    assert source(evidence_fact_id="absent") is None
    assert source(evidence_fact_id="detail", evidence_quote="A translation") is None
    assert source(evidence_quote="A translation") is None


def test_handoff_receipt_accepts_a_verbatim_excerpt_of_the_selected_fact():
    from twinhospital.linked.emergency import normalize_intake_receipt, review_quote_source

    fever = "Temperature 38.5 C for 3 days"
    obs = {
        "action": "prepare_consultation",
        "handoff": {
            "text": "",
            "facts": [
                {"fact_id": "fever", "value": fever},
                {"fact_id": "cough", "value": "Productive cough"},
                {"fact_id": "detail", "value": "这是原文里的检查结果"},
            ],
        },
    }

    def receipt(quote, fact="fever"):
        reply = normalize_intake_receipt(
            {"action": "report_read", "evidence_fact_id": fact, "evidence_quote": quote}, obs
        )
        return reply["evidence_quote"]

    for quote in (fever, "38.5 C", "for 3 days", "  temperature   38.5 c "):
        assert receipt(quote) == fever
    assert receipt("检查结果", "detail") == "这是原文里的检查结果"
    assert review_quote_source(receipt("38.5 C"), obs, []) == 0
    # A quote from another fact, a cut through a word or a number, or no value at all is not an excerpt.
    for quote in ("Productive cough", "mperature", "8.5", "fever", ".", "", None):
        assert receipt(quote) == ""


def test_native_order_issues_names_without_serializing_dosage(tmp_path):
    chart_pair = {"patientId": "patient", "encounterId": "encounter"}
    rows = []

    class DoctorClient:
        def post(self, path, payload):
            if path.endswith("/saveDoctorStationAdviceDraftBatch"):
                assert [line["medicationPayload"] for line in payload["lines"]] == [
                    {
                        "medicationDefinitionId": "200",
                        "quantity": 1,
                        "unitCode": "tablet",
                        "contractId": "contract",
                        "methodCode": "",
                        "rateCode": "",
                        "remark": "TwinHospital synthetic experiment fixture",
                    }
                ]
                rows.append(
                    {
                        **chart_pair,
                        "productDefinitionId": "200",
                        "requestId": "10",
                        "statusEnum": "DRAFT",
                        "quantity": 1,
                        "unitCode": "tablet",
                        "dose": None,
                        "adviceDisplayName": "EXAMPLEMED",
                    }
                )
                return {"newMedicationRequestIds": ["10"]}
            if path.endswith("/signDoctorStationAdviceBatch"):
                assert payload["signTargets"] == [{"requestId": "10", "productTableName": "med_medication_definition"}]
                rows[0].update(
                    statusEnum="ACTIVE",
                    reqAuthoredTime="2026-01-01T00:00:00",
                    prescriptionNo="rx-1",
                    authoredById=ROLE_SETTINGS["doctor"][2],
                )
                return {}
            assert path.endswith("/listDoctorStationAdvice")
            return {"content": deepcopy(rows)}

    port = NativeOpenHISPort(
        tmp_path,
        clients={"doctor": DoctorClient()},
        diagnosis_mapping={},
        catalog_mapping={"MIM-2": {"medicationDefinitionId": "200", "quantity_unit_code": "tablet"}},
    )
    context = {
        "run_id": "fixture",
        "case_id": "case",
        "role": "doctor",
        "patient_id": "patient",
        "encounter_id": "encounter",
    }
    port.state["bindings"]["fixture:case"] = {
        "patient_id": "patient",
        "encounter_id": "encounter",
        "contract_id": "contract",
        "orders": {},
    }
    order = {"order_id": "order-1", "items": [{"name": "EXAMPLEMED", "drug_code": "MIM-2"}]}
    saved = port.execute("order.save", order, context)["data"]
    assert saved["named_items"] == order["items"]
    assert saved["billing_quantity"] == {"value": 1, "unit": "catalogue_unit", "source": "system_default"}
    assert port.execute("order.attest", {"order_id": "order-1"}, context)["readback"][0]["statusEnum"] == "ACTIVE"


def test_and_requires_each_group_and_or_accepts_one_drug():
    from twinhospital.handoff.prescription_reference import PrescriptionReference

    catalogue = {"alpha", "beta", "gamma", "delta", "long and compound (sr)"}
    for expression in (
        "alpha and beta or gamma",
        "ALPHA、(BETA or GAMMA)",
        "beta OR gamma AND alpha",
        "alpha\nbeta or gamma",
    ):
        rule = PrescriptionReference.from_expression(expression, catalogue)
        assert rule.compare(["Alpha", "Beta"])["category"] == "exact"
        assert rule.compare(["gamma", "ALPHA"])["category"] == "exact"
        assert rule.compare(["alpha"])["recall"] == 0.5
        assert rule.compare(["beta"])["missing"] == ["alpha"]
        assert rule.compare(["beta", "delta"])["category"] == "omission_and_addition"
        both = rule.compare(["alpha", "beta", "gamma"])
        assert both["category"] == "addition_only" and both["precision"] == pytest.approx(2 / 3)
        assert compare_names(["alpha", "gamma"], {"medication_expression": expression}, catalogue)["exact_match"]
    compound = PrescriptionReference.from_expression("long and compound (SR) and beta or gamma or delta", catalogue)
    assert compound.compare(["LONG AND COMPOUND (SR)", "delta"])["category"] == "exact"
    fixed = PrescriptionReference.fixed(["Alpha", "ALPHA"])
    assert fixed.compare(["alpha", "ALPHA"])["precision"] == 1
    for text in ("alpha or outside", "alpha and", "or alpha", "alpha and (beta or gamma"):
        with pytest.raises(ValueError):
            PrescriptionReference.from_expression(text, catalogue)


def test_coded_source_name_is_discoverable_and_has_no_fabricated_presentation(tmp_path):
    import csv

    source = tmp_path / "detail.csv"
    with source.open("w", newline="") as stream:
        w = csv.writer(stream)
        w.writerow(["product_code", "product_description", "product_description_other"])
        w.writerow(["fictional-code", "ExampleProduct", "Example Brand"])
        w.writerow(["", "uncoded free text", ""])
    names, codes = {"ExampleProduct", "EXAMPLEPRODUCT"}, {"fictional-code"}
    clinical, native = products([], names, codes)
    recorded = recorded_labels(source)
    add_name_entries(clinical, native, names, recorded)
    shared = FormularyDirectory(
        {
            "version": VERSION,
            "official_names": sorted(names),
            "official_formulary_codes": sorted(codes),
            "recorded_name_sources": recorded,
            "native_mapping_sha256": digest(native),
            "products": clinical,
        }
    )
    shared.require_mimic_products()
    assert shared.orderable_names == names | {"Example Brand"}
    assert all(shared.search_names(n)["names"][0] == n for n in shared.orderable_names)
    assert all("strength" not in p and "route" not in p for p in clinical)
    assert "Example Brand" in fixture(clinical, native)
    assert shared.search("Example")["orderable_total"] == 0


def test_mimic_catalogue_build_and_search_exclude_local_products():
    names, codes = ["Fixture tablet"], ["SOURCE1"]
    entries, mapping = products(
        [
            (names[0], codes[0], "5 mg tablet", "PO", "TAB", "mg"),
            ("Local product", "LOCAL1", "10 mg tablet", "PO", "TAB", "mg"),
        ],
        names,
        codes,
    )
    (source,) = entries
    data = {
        "version": VERSION,
        "official_names": names,
        "official_formulary_codes": codes,
        "products": entries,
        "native_mapping_sha256": digest(mapping),
    }
    directory = FormularyDirectory(data)
    directory.require_mimic_products()
    assert set(mapping) == {source["drug_code"]}
    assert directory.search("Fixture tablet")["products"] == [source]
    assert directory.search("Local product")["products"] == []
    mixed = FormularyDirectory(
        {
            **data,
            "products": [
                source,
                {"name": "Local product", "drug_code": "SIM-LOCAL", "strength": "5 mg tablet", "route": "PO"},
            ],
        }
    )
    with pytest.raises(ValueError, match="source medication directory"):
        mixed.require_mimic_products()
