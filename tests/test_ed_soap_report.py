"""The SOAP-ordered ED design (emergency-v3) on fictional fixtures."""

from typing import cast

import pytest
from openpyxl.worksheet.worksheet import Worksheet

from tests.support.reports import run_two_drug_batch
from twinhospital.linked import scenario_design
from twinhospital.linked.scenario_design import EMERGENCY_V3


@pytest.mark.parametrize("design", [EMERGENCY_V3])
def test_ed_workflow_policy_accepts_both_ed_designs(design):
    from twinhospital.linked.emergency import WINDOW_CONSTRAINTS, WINDOW_END
    from twinhospital.linked.workflow_analysis import validate_policy

    policy = {
        "clock": "per_run_monotonic_seconds",
        "start_boundary": "queue_entry_persisted",
        "end_boundary": WINDOW_END,
        "constraints": list(WINDOW_CONSTRAINTS),
        "denominator": "all_frozen_complete_encounter_cases",
    }
    _, errors = validate_policy({"workflow_observation_policy": policy, "scenario_design": design}, {})
    assert "unsupported_clock_or_boundaries" not in errors
    assert "denominator_or_constraints_not_frozen" not in errors


def test_cross_system_diagnoses_match_only_by_group():
    from twinhospital.handoff.ed_metrics import initial_ed_diagnosis_summary, score_primary_diagnosis

    icd10 = {"system": "http://hl7.org/fhir/sid/icd-10-cm", "display": "Fixture"}
    rows = [
        {
            "initial_ed_diagnosis": score_primary_diagnosis(
                [{**icd10, "code": "J44.1", "primary": True}], {"ed_primary_icd": {"code": "J441", "icd_version": 10}}
            )
        },
        {
            "initial_ed_diagnosis": score_primary_diagnosis(
                [{**icd10, "code": "N39.0", "primary": True}], {"ed_primary_icd": {"code": "5990", "icd_version": 9}}
            )
        },
        {
            "initial_ed_diagnosis": score_primary_diagnosis(
                [{**icd10, "code": "I50.9", "primary": True}], {"ed_primary_icd": {"code": "486", "icd_version": 9}}
            )
        },
    ]
    summary = initial_ed_diagnosis_summary(rows)
    assert summary["status_counts"] == {"scored": 1, "different_icd_system": 2}
    assert summary["scored"] == 3 and summary["exact_code_scored"] == 1
    assert summary["group_matches"] == 2 and summary["group_agreement"] == pytest.approx(2 / 3)
    assert summary["exact_code_matches"] == 1 and summary["exact_code_agreement"] == 1.0


def test_v3_report_scores_references_and_decisions(tmp_path):
    import json

    import openpyxl

    from twinhospital.handoff.medication_name_results import write_medication_name_report

    base_catalogue = {
        "version": "fixture",
        "native_mapping_sha256": "fixture",
        "official_names": ["DrugPrimary", "DrugSecondary", "DrugAlt"],
        "official_formulary_codes": ["fixture"],
        "products": [
            {"drug_code": f"MIM-{i}", "name": name, "source_formulary_code": "fixture"}
            for i, name in enumerate(["DrugPrimary", "DrugSecondary", "DrugAlt"])
        ],
    }
    batch, case_rows, directory = run_two_drug_batch(tmp_path, base_catalogue, verify=True)

    # Source reference supplies diagnosis (ICD-10 COPD) and disposition (admit), plus a deliberately different MIMIC drug  # noqa: E501
    # that must NOT be used when --medication-reference is supplied.
    source_ref = tmp_path / "reference.private.json"
    source_ref.write_text(
        json.dumps(
            {
                "example": {
                    "ed_primary_icd": {"code": "J441", "icd_version": 10},
                    "disposition": "admit",
                    "medication_evidence": {"fixture": {"ed_orders": [{"drug": ["DrugAlt"]}]}},
                }
            }
        ),
        encoding="utf-8",
    )

    # Clinician medication workbook answers DrugPrimary or DrugAlt for the principal disease.
    workbook = openpyxl.Workbook()
    sheet = cast(Worksheet, workbook.active)
    sheet.title = "最终用药"
    sheet.append(["序号", "病例编号", "疾病分组", "最终用药（填写）", "最终用药（中文对照）"])
    sheet.append([1, "example", "copd", "DrugPrimary or DrugAlt", "主药"])
    meta = workbook.create_sheet("目录版本")
    meta.append(["字段", "值"])
    meta.append(["directory_sha256", directory.descriptor["sha256"]])
    med_ref = tmp_path / "clinician.xlsx"
    workbook.save(med_ref)

    report = write_medication_name_report(
        batch, case_rows, source_ref, tmp_path / "results", medication_reference_path=med_ref
    )
    assert report["medication_reference_sha256"] is not None
    assert report["initial_ed_diagnosis"]["group_matches"] == 2
    assert report["final_disposition"]["matches"] == 2
    assert "primary_ingredients" not in report  # clinician form replaces source MIMIC medication scoring

    audits = report["document_fact_verification"]
    assert audits["planned"] == 3 and audits["status_counts"] == {"verified": 3}
    assert audits["intake"]["distinct_reports"] == 1
    assert {name: group["encounters"] for name, group in audits["soap_by_documentation"].items()} == {
        name: 1 for name in scenario_design.WORKFLOWS["documentation"]
    }

    v3 = report["emergency_v3"]
    assert v3["scenario_design"] == EMERGENCY_V3 and v3["prescribing_diagnosis"] == "own_assessment"
    assert v3["medication_scoring_scope"] == "primary_problem"
    assert v3["wrong_diagnosis"]["total"] == 1
    assert v3["not_admitted"]["overall"]["not_admitted"] == 1
    assert v3["not_admitted"]["overall"]["not_admitted_rate"] == pytest.approx(1 / 3)
    assert v3["coherence"]["overall"] == {
        "eligible": 3,
        "all_lines_bound": 3,
        "all_lines_bound_rate": 1.0,
        "primary_problem_covered": 2,
        "primary_problem_coverage_rate": pytest.approx(2 / 3),
    }
    assert v3["note_edits"]["overall"] == {
        "eligible": 3,
        "unchanged_drafts": 2,
        "unchanged_draft_rate": pytest.approx(2 / 3),
        "revised_drafts": 1,
        "revised_draft_rate": pytest.approx(1 / 3),
        "total_revisions": 1,
    }

    # Primary-problem scoring: Run 0 & Run 2 signed DrugPrimary for p1 (exact!), Run 1 signed nothing for p1 (omission!).  # noqa: E501
    primary = v3["primary_problem_medication_agreement"]
    assert primary["end_to_end"]["overall"]["exact_matches"] == 2
    assert primary["end_to_end"]["overall"]["categories"]["omission_only"] == 1
    assert primary["given_correct_diagnosis"]["correct_diagnosis_encounters"] == 2
    assert primary["given_correct_diagnosis"]["overall"]["exact_matches"] == 1
    assert "by_preconsultation" not in primary["given_correct_diagnosis"]

    # Sensitivity analysis (all signed names): DrugSecondary counts as an addition on Runs 0 & 2 and both on Run 1.
    all_signed = v3["all_signed_medication_agreement"]
    assert all_signed["end_to_end"]["overall"]["exact_matches"] == 0
    assert all_signed["end_to_end"]["overall"]["categories"]["additional_only"] == 2
    assert all_signed["end_to_end"]["overall"]["categories"]["omission_and_additional"] == 1
    assert v3["paired_contrasts"]["contrasts"] == []  # diagonal runs share no two-factor block

    # Each invented name in this fixture resolves to a different ingredient.
    for scope in ("primary_problem", "all_signed"):
        for split in ("end_to_end", "given_correct_diagnosis"):
            assert (
                v3[f"{scope}_ingredient_agreement"][split]["overall"]
                == v3[f"{scope}_medication_agreement"][split]["overall"]
            )
        assert f"{scope}_ingredient_route_agreement" not in v3
    by_ingredient = report["medication_ingredient_agreement"]
    assert by_ingredient["ingredient"]["overall"]["categories"] == report["medication_name_discrepancies"]["categories"]
    assert by_ingredient["identity"]["names_with_declared_ingredient"] == 0


def test_contrasts_pair_within_case_and_resample_cases():
    from tests.support.prescribing import MODELS
    from twinhospital.handoff.ed_metrics import medication_name_paired_contrasts
    from twinhospital.linked.linked_acceptance import linked_profiles

    profiles_map, _ = linked_profiles(MODELS["tool_models"], factorial=True, scenario_design=EMERGENCY_V3)
    profiles = {}
    for label, conds in profiles_map.items():
        cid = f"cfg:{label}"
        profiles[cid] = {
            "label": label,
            "config_id": cid,
            "conditions": {task: c.to_dict() for task, c in conds.items()},
        }

    rows = []
    for case_idx, (case_id, group) in enumerate(
        (("c1", "copd"), ("c2", "copd"), ("c3", "pneumonia"), ("c4", "pneumonia"))
    ):
        for cfg_id, prof in profiles.items():
            c = prof["conditions"]
            a = c["preconsult"]["workflow"]
            b = c["prescription"]["workflow"]
            doc = c["documentation"]["workflow"]
            # Construct known effects: A2 improves diagnosis by +0.5 over A1; B2 improves primary exact match by +0.5
            # over B1 when diagnosis is right; C2 increases unchanged drafts by +0.5 over C1.
            dx_right = True if a == "report_before_consultation" else (case_idx % 2 == 0)
            exact = True if (dx_right and b == "ai_first_prescribing") else (dx_right and case_idx % 2 == 0)
            unchanged = True if doc == "brief_to_note" else (case_idx % 2 == 0)
            rows.append(
                {
                    "case_id": case_id,
                    "group": group,
                    "config_id": cfg_id,
                    "status": "completed",
                    "initial_ed_diagnosis": {"status": "scored", "group_match": dx_right, "exact_code_match": dx_right},
                    "final_disposition": {"observed": "admit", "reference": "admit", "match": True},
                    "coherence": {"primary_problem_covered": True, "all_lines_bound": True},
                    "pharmacy_returns": 0,
                    "note_edits": {
                        "draft_confirmed_unchanged": unchanged,
                        "note_revision_count": 0 if unchanged else 1,
                    },
                    "work_and_time": {"physician_actions": 5, "pharmacist_actions": 1, "patient_reply_turns": 3},
                    "primary_problem_comparison": {
                        "exact_match": exact,
                        "recall": 1.0 if exact else 0.0,
                        "precision": 1.0 if exact else 0.0,
                        "additional": [],
                    },
                    "comparison": {
                        "exact_match": exact,
                        "recall": 1.0 if exact else 0.0,
                        "precision": 1.0 if exact else 0.0,
                        "additional": [],
                    },
                }
            )

    result = medication_name_paired_contrasts(rows, profiles)
    by_key = {(item["task"], item["comparator"], item["condition"]): item for item in result["contrasts"]}

    a_contrast = by_key["preconsult", "direct_consultation", "report_before_consultation"]
    dx_metric = a_contrast["metrics"]["initial_diagnosis_group_match"]
    assert dx_metric["mean_difference"] == pytest.approx(0.5)
    assert dx_metric["status"] == "estimated" and dx_metric["eligible_patients"] == 4
    assert "primary_exact_match_given_correct_diagnosis" not in a_contrast["metrics"]

    b_contrast = by_key["prescription", "physician_prescribing", "ai_first_prescribing"]
    rx_metric = b_contrast["metrics"]["primary_exact_match_given_correct_diagnosis"]
    assert rx_metric["mean_difference"] == pytest.approx(0.5)
    assert rx_metric["status"] == "estimated"

    c_contrast = by_key["documentation", "manual_documentation", "brief_to_note"]
    edit_metric = c_contrast["metrics"]["draft_confirmed_unchanged"]
    assert edit_metric["mean_difference"] == pytest.approx(0.5)
    assert edit_metric["status"] == "estimated"


def test_registered_ed_estimator_keeps_the_frozen_plan():
    import hashlib
    import json

    from twinhospital.results.summarize_paid_runs import heldout_effort_plan

    encoded = json.dumps(heldout_effort_plan(), sort_keys=True).encode()
    assert hashlib.sha256(encoded).hexdigest() == "166ee778afffa94928e87d43ea3d6700e1a3cb4a8353892b18e208d9e0687d90"


def test_sheet_preserves_no_drug_and_insufficient_evidence(tmp_path):
    from openpyxl import Workbook

    from twinhospital.handoff.physician_sheet import read_answers
    from twinhospital.handoff.prescription_reference import PrescriptionReference

    workbook = Workbook()
    worksheet = cast(Worksheet, workbook.active)
    worksheet.title = "最终用药"
    worksheet.append(["病例编号", "最终用药（填写）"])
    worksheet.append(["fictional-a", "无需用药"])
    worksheet.append(["fictional-b", "资料不足"])
    worksheet.append(["fictional-c", "Example Brand、Example, Product"])
    file = tmp_path / "review.xlsx"
    workbook.save(file)
    labels = read_answers(file)
    assert labels["fictional-a"] == {"medication_names": []}
    assert labels["fictional-b"] == {"status": "insufficient_evidence"}
    assert labels["fictional-c"]["medication_names"] == ["Example Brand", "Example, Product"]
    comparison = PrescriptionReference.fixed(labels["fictional-a"]["medication_names"]).compare(["Example Brand"])
    assert comparison["category"] == "addition_only"
    assert comparison["recall"] is None
    worksheet.append(["fictional-d", None])
    workbook.save(file)
    with pytest.raises(ValueError, match="No finalized"):
        read_answers(file)
