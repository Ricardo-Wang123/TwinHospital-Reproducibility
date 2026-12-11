"""Post-hoc timeline reconstruction. Fictional fixtures only."""

import json
from typing import Any, cast

import pytest

from test_medication_names import MODELS, catalogue
from test_soap_visit import soap_case, soap_runner
from twinhospital.handoff import timeline
from twinhospital.linked.formulary_search import FormularyDirectory
from twinhospital.linked.linked_acceptance import linked_profiles
from twinhospital.linked.scenario_design import EMERGENCY_V3
from twinhospital.paths import CONFIG_DIR

PARAMETERS = timeline.load_parameters(CONFIG_DIR / "timing_parameters.json")
P = timeline.central(PARAMETERS)


def call(sequence, role, action, observation=None, response=None, status="completed", phase="consultation"):
    return {
        "sequence": sequence,
        "role": role,
        "phase": phase,
        "status": status,
        "observation": {"action": action, **(observation or {})},
        "response": response,
    }


def utterance(sequence, role, text, phase="consultation"):
    return {"sequence": sequence, "speaker_role": role, "text": text, "phase": phase}


def run(
    calls,
    transcript=(),
    activities=(),
    workflow=("direct_consultation", "physician_prescribing", "manual_documentation"),
    case_id="c",
    group="copd",
):
    return {
        "run_id": f"{case_id}:{'-'.join(workflow)}",
        "case_id": case_id,
        "group": group,
        "status": "completed",
        "scenario_design": EMERGENCY_V3,
        "prescribing_diagnosis": "own_assessment",
        "calls": list(calls),
        "activities": list(activities),
        "artifacts": {"transcript": list(transcript)},
        "conditions": {task: {"workflow": level} for task, level in zip(timeline.WORKFLOWS, workflow)},  # noqa: B905
    }


def doctor_quantities(load):
    return [a["quantities"] for a in load["actions"] if a["kind"] == "human" and a["role"] == "doctor"]


def test_identifiers_and_addresses_are_not_words():
    assert timeline.count_words("S-4f9e34afda6b | Fixture complaint, see http://hl7.org/x 1.0 mmol/L") == 5


def test_note_sections_are_content_and_unknown_prose_is_reported():
    unknown = set()
    units = list(
        timeline.text_units(
            {
                "sections": {"Chief Complaint": "Fixture complaint", "Vital Signs": "none recorded"},
                "record_ref": "chart_0123456789abcdef",
                "reading_guide": "Use the summary first.",
                "mystery": "An unexpected sentence here",
            },
            unknown,
        )
    )
    assert "Fixture complaint none recorded" in units
    assert "An unexpected sentence here" in units
    assert not [u for u in units if "summary first" in u or "chart_" in u]
    assert unknown == {"mystery"}


def test_emergency_v2_flags_and_indexes_are_not_read_and_triage_complaints_are_chart_content():
    observation = {
        "allergy_dialogue": "fixed_history",
        "diagnosis_coding_scope": "Code only what the chart supports today.",
        "fixed_allergy_history": True,
        "source_quote_required": True,
        "stage_of_visit": "prior",
        "source_inventory": [{"source_kind": "lab", "label": "Fixture chemistry panel", "entry_count": 3}],
        "triage_record": {
            "recorded_reasons": ["Fixture shortness of breath"],
            "source": "ED triage",
            "attribution": "Attribute this complaint to the triage record only.",
        },
    }
    load = timeline.workload(run([call(1, "doctor", "interview", observation, {"action": "end_interview"})]))
    assert load["unclassified"] == {"keys": [], "fields": []}
    [quantities] = doctor_quantities(load)
    assert quantities["reading_chart"] == timeline.count_words("Fixture shortness of breath") == 4


def test_an_emergency_v2_note_is_written_once_by_its_sections_not_again_as_its_rendered_text():
    sections = {
        "Subjective": ["Fixture cough for two days"],
        "Objective": ["Fixture temperature 38.1 C"],
        "Assessment": "Fixture pneumonia likely",
    }
    rendered = (
        "Subjective:\n- Fixture cough for two days\nObjective:\n- Fixture temperature 38.1 C\n"
        "Assessment:\nFixture pneumonia likely\nPlan:\nPending"
    )
    draft = {"action": "draft", "content": {"sections": sections, "text": rendered, "source_sequences": [1]}}
    [quantities] = doctor_quantities(timeline.workload(run([call(1, "doctor", "document", {}, draft)])))
    assert quantities["writing"] == 5 + 4 + 3
    confirmed = {"clinical_context": {"confirmed_note": {"version": 1, "text": rendered}}}
    later = run(
        [
            call(1, "doctor", "document", {}, draft),
            call(2, "doctor", "sign_medication_names", confirmed, {"action": "search_formulary", "queries": ["x"]}),
        ]
    )
    assert "reading_chart" not in doctor_quantities(timeline.workload(later))[1]


def test_reading_counts_new_content_once_and_never_the_dialogue_the_reader_took_part_in():
    row = {"records": [{"display": "Fixture lactate", "value_raw": "1.0", "unit_raw": "mmol/L"}]}
    transcript = [
        utterance(1, "doctor", "Any pain today?"),
        utterance(2, "patient", "Fixture complaint."),
        utterance(3, "preconsult_ai", "What brought you in?", "preconsult_collection"),
        utterance(4, "patient", "It started yesterday.", "preconsult_collection"),
    ]
    load = timeline.workload(
        run(
            [
                call(
                    1,
                    "doctor",
                    "interview",
                    {
                        "hospital_history": row,
                        "conversation": transcript,
                        "required_response": {"format": "a long instruction text"},
                    },
                    {"action": "read_history", "section": "x"},
                ),
                call(
                    2,
                    "doctor",
                    "interview",
                    {"hospital_history": row, "handoff": {"text": "Patient report:\nFixture"}},
                    {"action": "end_interview", "reason": "Enough."},
                ),
            ],
            transcript,
        )
    )
    first, second = doctor_quantities(load)
    # The chart row once; the intake turns the physician did not hear are read as prose.
    assert first == {"reading_chart": 4, "reading_prose": 4 + 3, "decision": 1, "lookup": 1}
    assert second == {"reading_prose": 3, "decision": 1}


def test_result_tables_are_read_row_by_row_without_their_time_qualifiers():
    block = {
        "presentation": {
            "stage": "presentation",
            "time_basis": "ED results released to the team at this point; cite a record_ref.",
            "tables": [
                {
                    "section": "ed_diagnostic_reports",
                    "common": {
                        "source_kind": "Fixture laboratory",
                        "status": "final",
                        "unit_raw": "mmol/L",
                        "time.basis": "History predating arrival; exact time is not recorded.",
                    },
                    "columns": ["name", "value_raw", "record_ref", "time.recorded_offset_hours"],
                    "rows": [
                        ["Fixture lactate", "1.0", "chart_0123456789abcdef_0", 0.1],
                        ["Fixture sodium", "139", "chart_fedcba9876543210_0", 0.2],
                    ],
                }
            ],
        }
    }
    triage = {
        "records": [
            {
                "record_ref": "chart_00112233445566778899_0",
                "record": {
                    "name": "Fixture heart rate",
                    "value_raw": "104",
                    "unit_raw": "beats/min",
                    "flag_raw": "abnormal",
                    "time": {"basis": "Fixture triage time", "recorded_offset_hours": 0.1},
                },
            }
        ],
        "time_basis": {"meaning": "Use each record's explicit relative time."},
        "total_count": 1,
    }
    index = {
        "initial_view": {
            "sections": {"historical_encounters": {"total_count": 3, "query_section": "historical_encounters"}}
        }
    }
    load = timeline.workload(
        run(
            [
                call(
                    1,
                    "doctor",
                    "interview",
                    {"ed_results": block, "current_encounter_measurements": triage, "hospital_history": index},
                    {"action": "end_interview", "reason": "Enough."},
                )
            ]
        )
    )
    # Two result rows and the six-word triage row, which is no table; no time basis, counts or codes.
    assert doctor_quantities(load) == [{"reading_rows": 2, "reading_chart": 6, "decision": 1}]
    assert load["unclassified"] == {"keys": [], "fields": []}


def _results(*rows, section="ed_diagnostic_reports"):
    columns = ["name", "value_raw", "unit_raw"][: len(rows[0])]
    return {
        "ed_results": {
            "presentation": {
                "stage": "presentation",
                "tables": [
                    {
                        "section": section,
                        "common": {"status": "final"},
                        "columns": columns,
                        "rows": [list(r) for r in rows],
                    }
                ],
            }
        }
    }


def test_table_rows_count_once_each_and_a_longer_row_is_read_word_by_word():
    finding = "ECG: fixture sinus tachycardia at one hundred and four per minute without acute changes"
    chart = _results(["Fixture troponin pending"], [finding], section="ed_reassessment_workup")
    end = {"action": "end_interview", "reason": "Enough."}
    load = timeline.workload(
        run([call(1, "doctor", "interview", chart, end), call(2, "doctor", "interview", chart, end)])
    )
    first, again = doctor_quantities(load)
    # A three-word result row at a glance; the 14-word finding word by word; nothing again.
    assert first == {"reading_rows": 1, "reading_chart": 14, "decision": 1}
    assert again == {"decision": 1}


def test_own_text_restated_in_the_note_is_a_copy_not_typing():
    assessment = "Fixture pneumonia with low oxygen saturation"
    recorded = {
        "action": "assessment_complete",
        "assessment": assessment,
        "plan": "Admit for antibiotics",
        "diagnoses": [{"code": "R69", "display": "Fixture condition", "primary": True}],
    }
    note = {"sections": {"Assessment": assessment + "\nResponding to nebulized treatment"}}
    load = timeline.workload(
        run(
            [
                call(1, "doctor", "record_diagnosis", {}, recorded),
                call(2, "doctor", "document", {}, {"action": "draft", "content": note}),
            ]
        )
    )
    diagnosis, document = doctor_quantities(load)
    assert diagnosis == {"decision": 1, "entry": 1, "writing": 6 + 3}
    # The restated assessment is one pull; only the new line is typed.
    assert document == {"decision": 1, "writing": 4, "pull": 1}


def test_a_seen_chart_row_restated_in_the_objective_is_a_template_pull_but_typed_in_the_subjective():
    item = "Fixture lactate 4.1 mmol/L"
    note = {
        "sections": {
            "Subjective": {"History of Present Illness": [item]},
            "Objective": {"Results": [item]},
            "Assessment": "Sepsis is likely",
        }
    }
    load = timeline.workload(
        run(
            [
                call(
                    1,
                    "doctor",
                    "document",
                    _results(["Fixture lactate", "4.1", "mmol/L"]),
                    {"action": "draft", "content": note},
                )
            ]
        )
    )
    # The row is read at a glance and pulled into the Objective; the Subjective and Assessment are typed.
    assert doctor_quantities(load) == [{"reading_rows": 1, "decision": 1, "writing": 4 + 3, "pull": 1}]


def test_a_template_pulls_a_result_in_clinical_order_whatever_the_order_of_the_table_columns():
    table = {
        "section": "ed_diagnostic_reports",
        "common": {"status": "final", "unit_raw": "mmol/L"},
        "columns": ["flag_raw", "name", "value_raw"],
        "rows": [["abnormal", "Lactate", "2.1"]],
    }
    chart = {"ed_results": {"presentation": {"stage": "presentation", "tables": [table]}}}
    assert list(timeline.text_units(chart, set())) == ["mmol/L abnormal Lactate 2.1"]
    assert list(timeline.clinical_rows(chart)) == ["Lactate 2.1 mmol/L abnormal"]
    note = {"sections": {"Objective": {"Results": ["Lactate 2.1 mmol/L"]}}}
    load = timeline.workload(run([call(1, "doctor", "document", chart, {"action": "draft", "content": note})]))
    # Against the table's order alone, two of the three words would be typed.
    assert doctor_quantities(load) == [{"reading_rows": 1, "decision": 1, "pull": 1}]
    ranged = {
        "common": {"unit_raw": "mmol/L"},
        "rows": [["Lactate", "0.5", "2.0", "2.1"]],
        "columns": ["name", "reference_range_raw.ref_range_lower", "reference_range_raw.ref_range_upper", "value_raw"],
    }
    assert list(timeline.clinical_rows(ranged)) == ["Lactate 2.1 mmol/L 0.5-2.0"]
    # A record without a value keeps its order in the table.
    assert list(timeline.clinical_rows({"common": {}, "columns": ["display"], "rows": [["Fixture exam"]]})) == []


def test_reading_a_note_draft_is_documentation_and_reading_the_intake_report_is_record_review():
    sections = {
        "Subjective": {"History of Present Illness": ["Fixture cough for two days"]},
        "Assessment": "Fixture pneumonia likely",
    }
    draft = {
        "sections": sections,
        "source_sequences": [1],
        "text": "Subjective:\n- Fixture cough for two days\nAssessment:\nFixture pneumonia likely\nPlan:\nPending",
    }
    review = {"content": draft, "handoff": {"text": "Fixture intake report of six words"}}
    accept = {"decision": "accept", "reason": "Fine."}
    load = timeline.workload(
        run(
            [call(1, "scribe", "document"), call(2, "doctor", "finalize_note", review, accept)],
            workflow=("report_before_consultation", "physician_prescribing", "brief_to_note"),
        )
    )
    assert doctor_quantities(load) == [{"reading_draft": 5 + 3, "reading_prose": 6, "decision": 1}]
    audit = timeline.price(load, P)["audit_log_proxy_seconds"]
    assert audit["documentation"] == pytest.approx(8 * 60 / P["prose_reading_words_per_minute"])
    assert audit["record_review"] == pytest.approx(6 * 60 / P["prose_reading_words_per_minute"])


def test_a_rewrite_after_a_rejection_reads_the_returned_draft_and_copies_from_it():
    draft = {"sections": {"Assessment": "Fixture pneumonia likely\nFixture sepsis excluded"}}
    rewrite = {"sections": {"Assessment": "Fixture pneumonia likely\nFixture sepsis excluded today"}}
    load = timeline.workload(
        run(
            [
                call(1, "scribe", "document"),
                call(
                    2,
                    "doctor",
                    "document",
                    {"previous_draft": draft, "revision_request": {"decision": "reject"}},
                    {"action": "draft", "content": rewrite},
                ),
            ],
            workflow=("direct_consultation", "physician_prescribing", "postvisit"),
        )
    )
    # The draft is read as documentation. The kept line is free; the changed line copies three of its four words.
    assert doctor_quantities(load) == [{"reading_draft": 3 + 3, "decision": 1, "writing": 1, "pull": 1}]


def test_a_role_does_not_reread_its_own_words_and_failed_calls_are_dropped():
    draft = {"sections": {"Assessment": "Fixture reasoning about the problem."}}
    load = timeline.workload(
        run(
            [
                call(1, "doctor", "document", {}, {"action": "draft", "content": draft}),
                call(
                    2,
                    "doctor",
                    "finalize_note",
                    {"content": {"text": "Assessment:\nFixture reasoning about the problem."}},
                    {"decision": "accept", "reason": "Fine."},
                    status="invalid_schema",
                ),
                call(
                    3,
                    "doctor",
                    "finalize_note",
                    {"content": {"text": "Assessment:\nFixture reasoning about the problem."}},
                    {
                        "decision": "revise",
                        "content": {
                            "sections": {"Assessment": "Fixture reasoning about the problem.\nAdded a corrected line."}
                        },
                    },
                ),
            ]
        )
    )
    writing, review = doctor_quantities(load)
    assert writing == {"decision": 1, "writing": 5}
    assert review == {"reading_draft": 1, "decision": 1, "editing": 4}  # the heading is new; the body is not
    assert load["excluded_calls"] == {"invalid_schema": 1}


def test_ai_calls_cost_latency_and_the_physician_waits_only_for_prescribing_and_documentation_tools():
    load = timeline.workload(
        run(
            [
                call(1, "preconsult_ai", "collect"),
                call(2, "rx_ai", "propose_medication_names"),
                call(3, "scribe", "document"),
            ]
        )
    )
    priced = timeline.price(load, P)
    assert priced["physician_waiting_ai_seconds"] == pytest.approx(2 * P["ai_latency_seconds"])
    assert priced["elapsed_seconds"] == pytest.approx(3 * P["ai_latency_seconds"])
    assert priced["physician_active_seconds"] == 0


def test_dialogue_is_priced_by_words_and_turns_for_both_speakers():
    transcript = [
        utterance(1, "doctor", "one two three"),
        utterance(2, "patient", "four five"),
        utterance(3, "patient", "six"),
        utterance(4, "doctor", "seven"),
    ]
    load = timeline.workload(
        run([call(1, "patient", "answer", {"patient_memory": {"text": "x y"}}, {"text": "four five"})], transcript)
    )
    priced = timeline.price(load, P)
    expected = 7 * P["dialogue_seconds_per_word"] + 3 * P["dialogue_seconds_per_turn"]
    assert priced["physician_seconds_by_kind"]["dialogue"] == pytest.approx(expected)
    assert priced["patient_seconds"] == pytest.approx(expected)
    assert priced["physician_active_seconds"] == pytest.approx(expected)  # the patient reads nothing


def test_prescribing_charges_entries_and_the_disposition_reason_but_not_study_rationales():
    load = timeline.workload(
        run(
            [
                call(
                    1,
                    "doctor",
                    "sign_medication_names",
                    {},
                    {
                        "action": "sign_medication_names",
                        "reason": "An internal reason of several words",
                        "medications": [
                            {"name": "ExampleMed", "problem_id": "p1", "reason": "Treat it", "evidence_id": "E1"}
                        ],
                        "disposition": {"code": "admit", "reason": "Needs observation"},
                    },
                )
            ]
        )
    )
    assert doctor_quantities(load) == [{"decision": 1, "entry": 1, "writing": 2}]


def test_a_signature_whose_names_were_looked_up_counts_as_look_ups_not_entries():
    signed = {
        "action": "sign_medication_names",
        "medications": [{"name": "Alpha"}, {"name": "Beta"}],
        "disposition": {"code": "admit", "reason": "Needs observation"},
    }
    lookup = {"looked_up_names": ["Alpha", "Beta"], "instruction": "Choose from the returned entries."}
    load = timeline.workload(
        run(
            [
                call(1, "doctor", "sign_medication_names", {}, signed),
                call(2, "doctor", "sign_medication_names", {"catalogue_lookup": lookup}, signed),
                call(3, "doctor", "sign_medication_names", {"catalogue_lookup": lookup}, signed),
            ]
        )
    )
    attempt, signature, again = doctor_quantities(load)
    assert attempt == {"decision": 1, "lookup": 2}
    assert signature == {"decision": 1, "entry": 2, "writing": 2}  # one lookup converts one attempt
    assert again == {"decision": 1, "entry": 2, "pull": 1}  # the reason signed again is a copy, not typed


def _names(action, *names, reason="Needs observation"):
    response = {"action": action, "medications": [{"name": name} for name in names]}
    if action == "sign_medication_names":
        response["disposition"] = {"code": "admit", "reason": reason}
    return response


def _looked_up(*names):
    return {"catalogue_lookup": {"looked_up_names": list(names), "instruction": "Choose from the returned entries."}}


def test_two_lookups_in_one_decision_charge_each_name_once():
    phase = "prescribing_names_signature_0"
    sign = "sign_medication_names"
    load = timeline.workload(
        run(
            [
                call(1, "doctor", sign, {}, _names(sign, "Alpha"), phase=phase),
                call(2, "doctor", sign, _looked_up("Alpha"), _names(sign, "Alpha tablet", "Beta"), phase=phase),
                call(
                    3,
                    "doctor",
                    sign,
                    _looked_up("Alpha", "Beta"),
                    _names(sign, "Alpha tablet", "Beta tablet"),
                    phase=phase,
                ),
            ]
        )
    )
    first, second, signature = doctor_quantities(load)
    assert first == {"decision": 1, "lookup": 1}
    assert second == {"decision": 1, "lookup": 1}  # Beta alone: Alpha was charged at the first attempt
    assert signature == {"decision": 1, "entry": 2, "writing": 2}


def test_the_same_name_looked_up_in_two_decisions_is_charged_in_each():
    propose, sign = "propose_medication_names", "sign_medication_names"
    proposal, signing = "prescribing_names_physician_proposal", "prescribing_names_signature_0"
    load = timeline.workload(
        run(
            [
                call(1, "doctor", propose, {}, _names(propose, "Alpha"), phase=proposal),
                call(2, "doctor", propose, _looked_up("Alpha"), _names(propose, "Alpha tablet"), phase=proposal),
                call(3, "doctor", sign, {}, _names(sign, "Alpha"), phase=signing),
                call(4, "doctor", sign, _looked_up("Alpha"), _names(sign, "Alpha tablet"), phase=signing),
            ]
        )
    )
    attempt, proposed, again, signed = doctor_quantities(load)
    assert attempt == again == {"decision": 1, "lookup": 1}
    assert proposed == {"decision": 1, "entry": 1}
    assert signed == {"decision": 1, "entry": 1, "writing": 2}


def _case_runs(case_id, group, extra_words):
    """A baseline and a C3 run of one case; the C3 physician writes fewer words."""
    note = {"sections": {"Assessment": " ".join(["word"] * 40)}}
    brief = {"text": " ".join(["said"] * extra_words)}
    manual = run(
        [call(1, "doctor", "document", {}, {"action": "draft", "content": note})], case_id=case_id, group=group
    )
    postvisit = run(
        [call(1, "doctor", "dictate_addendum", {}, {"action": "clinical_addendum", "content": brief})],
        workflow=("direct_consultation", "physician_prescribing", "postvisit"),
        case_id=case_id,
        group=group,
    )
    return [timeline.workload(manual), timeline.workload(postvisit)]


def test_documentation_with_dictation_adds_dictation_beside_the_audit_log_category():
    manual, postvisit = _case_runs("c1", "copd", 30)
    written = 40 * 60 / P["writing_words_per_minute"]
    dictated = 30 * 60 / P["monologue_words_per_minute"]
    priced = timeline.price(postvisit, P)
    assert priced["audit_log_proxy_seconds"]["documentation"] == 0
    assert priced["documentation_with_dictation_seconds"] == pytest.approx(dictated)
    summaries = [timeline.summarize(load, PARAMETERS) for load in (manual, postvisit)]
    assert summaries[0]["documentation_with_dictation_seconds"] == pytest.approx(written)
    baseline = cast(dict[str, Any], timeline.baseline_calibration(summaries))
    assert baseline["runs"] == 1 and baseline["documentation_with_dictation_median_minutes"] == pytest.approx(
        baseline["reconstructed_median_minutes"]["documentation"]
    )
    (note,) = timeline.contrasts([manual, postvisit], PARAMETERS, draws=20, seed=1)["contrasts"]
    measures = note["documentation_measures"]
    # From C1 to C3 the audit-log category loses the typed note; the whole effort also gains the dictation.
    assert measures["documentation"]["reconstructed_seconds"] == pytest.approx(-written, abs=0.01)
    assert measures["documentation_with_dictation"]["reconstructed_seconds"] == pytest.approx(
        dictated - written, abs=0.01
    )
    low, high = measures["documentation_with_dictation"]["interval_95"]
    assert low <= high


def test_contrasts_resample_cases_only_within_groups_that_hold_two_cases():
    two_per_group = [
        load for i, group in enumerate(["copd", "copd", "uti", "uti"]) for load in _case_runs(f"c{i}", group, 5 + i)
    ]
    (note,) = timeline.contrasts(two_per_group, PARAMETERS, draws=40, seed=1)["contrasts"]
    assert note["cases"] == 4 and note["uncertainty"] == "parameters_and_cases_within_groups"
    assert note["reconstructed_seconds"] < 0 and note["share_of_draws_with_same_sign"] == 1.0
    one_in_a_group = two_per_group + _case_runs("c9", "pneumonia", 5)
    (note,) = timeline.contrasts(one_in_a_group, PARAMETERS, draws=40, seed=1)["contrasts"]
    assert note["cases"] == 5 and note["uncertainty"] == "parameters_only"


def test_every_parameter_lies_in_its_range_and_names_a_source():
    for name, spec in PARAMETERS["parameters"].items():
        assert spec["low"] <= spec["value"] <= spec["high"], name
        assert spec["status"] in {"measured", "literature", "calibration_pending", "assumed"} and spec["source"]


def _baseline_run(
    case_id, rows, words, entries, workflow=("direct_consultation", "physician_prescribing", "manual_documentation")
):
    """A run in which the physician reads result rows, records diagnoses and types a note of new words."""
    chart = _results(*[[f"Fixture analyte {i}", str(i)] for i in range(rows)])
    recorded = {
        "action": "assessment_complete",
        "diagnoses": [{"display": f"Fixture condition {i}"} for i in range(entries)],
    }
    note = {"sections": {"Assessment": " ".join(f"w{i}" for i in range(words))}}
    return run(
        [
            call(1, "doctor", "interview", chart, {"action": "end_interview"}),
            call(2, "doctor", "record_diagnosis", {}, recorded),
            call(3, "doctor", "document", {}, {"action": "draft", "content": note}),
        ],
        workflow=workflow,
        case_id=case_id,
    )


def test_calibrate_meets_the_target_medians_on_the_baseline_and_flags_clipping(tmp_path):
    loads = [
        timeline.workload(r)
        for r in (
            _baseline_run("c1", 10, 100, 1),
            _baseline_run("c2", 20, 200, 2),
            _baseline_run("c3", 30, 300, 3),
            _baseline_run("c4", 900, 9000, 90, workflow=("direct_consultation", "physician_prescribing", "postvisit")),
        )
    ]
    targets = {"documentation": 2.0, "record_review": 0.1, "order_entry": 0.5}
    fit = cast(dict[str, Any], timeline.calibrate(loads, PARAMETERS, targets))
    assert fit["runs"] == 3 and fit["median_minutes"] == pytest.approx(targets, abs=1e-4)
    # 200 words in 2 min; 20 rows in 6 s; 2 entries in 30 s.
    values = {name: item["value"] for name, item in fit["fitted"].items()}
    assert values == pytest.approx(
        {
            "writing_words_per_minute": 100,
            "result_row_seconds": 0.3,
            "chart_reading_words_per_minute": P["chart_reading_words_per_minute"] * 0.5 / 0.3,
            "entry_seconds": 15,
        },
        rel=1e-4,
    )
    assert not any(item["clipped"] for item in fit["fitted"].values())
    fitted = tmp_path / "fitted.json"
    fitted.write_text(json.dumps(timeline.fitted_parameters(PARAMETERS, fit)), encoding="utf-8")
    assert timeline.central(timeline.load_parameters(fitted))["entry_seconds"] == pytest.approx(15)

    clipped = cast(dict[str, Any], timeline.calibrate(loads, PARAMETERS, {**targets, "documentation": 100.0}))
    writing = clipped["fitted"]["writing_words_per_minute"]
    assert writing == {
        "value": PARAMETERS["parameters"]["writing_words_per_minute"]["low"],
        "clipped": True,
        "category": "documentation",
    }
    assert clipped["median_minutes"]["documentation"] < 100 and not clipped["fitted"]["entry_seconds"]["clipped"]
    assert timeline.calibrate(loads[3:], PARAMETERS) is None


def test_the_command_writes_a_fitted_parameter_file(tmp_path):
    for case_id, rows, words, entries in (("c1", 10, 100, 1), ("c2", 20, 200, 2)):
        folder = tmp_path / "runs" / case_id
        folder.mkdir(parents=True)
        (folder / "run.json").write_text(json.dumps(_baseline_run(case_id, rows, words, entries)), encoding="utf-8")
    fitted = tmp_path / "fitted.json"
    timeline.main([str(tmp_path / "runs"), "--calibrate", str(fitted)])
    data = timeline.load_parameters(fitted)
    assert data["calibration"]["runs"] == 2 and data["calibration"]["reconstruction"] == timeline.VERSION
    assert {name for name, spec in data["parameters"].items() if spec["status"] == "calibrated"} == {
        "writing_words_per_minute",
        "chart_reading_words_per_minute",
        "result_row_seconds",
        "entry_seconds",
    }
    with pytest.raises(SystemExit):
        timeline.main([str(tmp_path / "runs")])  # neither --output nor --calibrate


@pytest.fixture(scope="module")
def fixture_runs(tmp_path_factory):
    """Five emergency-v3 workflows of the fictional case: the baseline and one step away on each factor."""
    wanted = {
        ("direct_consultation", "physician_prescribing", "manual_documentation"),
        ("direct_consultation", "physician_prescribing", "postvisit"),
        ("direct_consultation", "ai_first_prescribing", "manual_documentation"),
        ("direct_consultation", "physician_first_prescribing", "manual_documentation"),
        ("report_before_consultation", "physician_prescribing", "manual_documentation"),
    }
    directory = FormularyDirectory(catalogue())
    case = soap_case(directory)
    profiles, _ = linked_profiles(MODELS["tool_models"], factorial=True, scenario_design=EMERGENCY_V3)
    runs = {}
    for label, conditions in profiles.items():
        workflow = tuple(conditions[task].workflow for task in timeline.WORKFLOWS)
        if workflow in wanted:
            root = tmp_path_factory.mktemp("timeline")
            runs[workflow] = soap_runner(root, directory=directory).run_case(case, run_id=f"t:{label}", **conditions)
    assert set(runs) == wanted
    return runs


def test_fixture_runs_have_no_unclassified_inputs_and_match_the_constants_they_replace(fixture_runs):
    for workflow, recorded in fixture_runs.items():
        load = timeline.workload(json.loads(json.dumps(recorded)))
        assert load["unclassified"] == {"keys": [], "fields": []}, workflow
        assert load["default_timing"]["doctor"] == sum(
            a["active_seconds"] for a in recorded["activities"] if a["role"] == "doctor"
        )
        summary = timeline.summarize(load, PARAMETERS)
        assert summary["timing_source"] == timeline.TIMING_SOURCE
        assert summary["timeline"][-1]["end"] == pytest.approx(summary["elapsed_seconds"], abs=0.01)


def test_documentation_conditions_shift_writing_to_dictation_and_reading_the_draft(fixture_runs):
    manual = timeline.quantities(
        timeline.workload(fixture_runs[("direct_consultation", "physician_prescribing", "manual_documentation")])
    )
    postvisit = timeline.quantities(
        timeline.workload(fixture_runs[("direct_consultation", "physician_prescribing", "postvisit")])
    )
    assert manual["writing"] > postvisit["writing"] and manual["dictation"] == 0 < postvisit["dictation"]
    assert postvisit["reading_draft"] > manual["reading_draft"]


def test_contrasts_compare_one_factor_within_the_case_and_are_reproducible(fixture_runs):
    loads = [timeline.workload(r) for r in fixture_runs.values()]
    first = timeline.contrasts(loads, PARAMETERS, draws=50, seed=3)
    assert first == timeline.contrasts(loads, PARAMETERS, draws=50, seed=3)
    found = {(c["factor"], c["from"], c["to"]): c for c in first["contrasts"]}
    assert set(found) == {
        ("preconsult", "direct_consultation", "report_before_consultation"),
        ("prescription", "physician_prescribing", "ai_first_prescribing"),
        ("prescription", "physician_prescribing", "physician_first_prescribing"),
        ("prescription", "ai_first_prescribing", "physician_first_prescribing"),
        ("documentation", "manual_documentation", "postvisit"),
    }
    note = found[("documentation", "manual_documentation", "postvisit")]
    assert note["pairs"] == 1 and note["uncertainty"] == "parameters_only"
    low, high = note["interval_95"]
    assert low <= high and 0 <= note["share_of_draws_with_same_sign"] <= 1
    assert isinstance(note["sign_agrees_with_default_timing"], bool)


def test_fit_and_report_together_matches_reloading_the_fitted_parameters(tmp_path):
    paths = []
    for n, workflow in enumerate(("manual_documentation", "postvisit")):
        value = _baseline_run("fixture", 20, 200, 2, ("direct_consultation", "physician_prescribing", workflow))
        path = tmp_path / f"fixture-{n}.run.json"
        path.write_text(json.dumps(value))
        paths.append(str(path))
    fitted, output = tmp_path / "fit.json", tmp_path / "report.json"
    both = timeline.main([*paths, "--calibrate", str(fitted), "--output", str(output), "--draws", "2"])
    explicit = timeline.main([*paths, "--parameters", str(fitted), "--output", str(output), "--draws", "2"])
    assert both["parameters"] == explicit["parameters"] == json.loads(fitted.read_bytes())
    assert both["runs"] == explicit["runs"] and both["contrasts"] == explicit["contrasts"]
    assert both["baseline_calibration"]["reconstructed_median_minutes"] == pytest.approx(
        both["calibration"]["median_minutes"], abs=0.0051
    )


def test_parameter_files_from_v11_keep_their_values_and_pick_up_the_two_new_costs(tmp_path):
    data = json.loads(json.dumps(PARAMETERS))
    data["parameters"]["writing_words_per_minute"]["value"] = 80
    for name in ("result_row_seconds", "template_pull_seconds"):
        del data["parameters"][name]
    old = tmp_path / "parameters.json"
    old.write_text(json.dumps(data))
    loaded = timeline.central(timeline.load_parameters(old))
    assert loaded == {**P, "writing_words_per_minute": 80}


def final_lineage(tmp_path):
    """A fictional first batch with a completed, a driver-error and a stopped assignment, and the recovery batch
    that reruns the stopped one."""
    from twinhospital.linked import batch_recovery

    def write(path, value):
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(value))

    cid = "fixture"
    first, last = tmp_path / "first", tmp_path / "last"
    levels = ("manual_documentation", "brief_to_note", "postvisit")
    profiles = []
    runs = {}
    for level in levels:
        value = _baseline_run(cid, 15, 45, 1, ("direct_consultation", "physician_prescribing", level))
        profiles.append({"config_id": level, "label": level, "conditions": value["conditions"]})
        runs[level] = {**value, "config_id": level, "input_hash": "fictional"}
    spec = {
        "batch": first.name,
        "mode": "linked-acceptance",
        "medication_names_only": True,
        "scenario_design": EMERGENCY_V3,
        "prescribing_diagnosis": "own_assessment",
        "cases": [{"case_id": cid, "runtime_input_hash": "fictional", "group": "copd"}],
        "linked_acceptance": {"profiles": profiles, "planned_unique_encounters": len(profiles)},
    }
    write(first / "specification.json", spec)

    def trace(batch, level, number=1):
        label = level if number == 1 else f"{level}__retry_{number}"
        path = batch / cid / label / "runs" / "entry" / "run.json"
        write(path, {**runs[level], "run_id": f"{batch.name}:{cid}:{label}"})
        return {"status": "completed", "config_id": level, "result_path": str(path), "attempt_number": number}

    old, brief, post = levels
    records = {
        old: trace(first, old),
        brief: {"status": "driver_error", "config_id": brief},
        post: {"config_id": post, "status": "stopped_provider", "result_path": "unused-obsolete-file"},
    }
    write(first / "batch_summary.json", {"cases": [{"case_id": cid, "attempts": records}]})
    plan = batch_recovery.build_plan(first)
    write(
        last / "specification.json",
        {
            **spec,
            "batch": last.name,
            "linked_acceptance": {**spec["linked_acceptance"], "planned_unique_encounters": 1, "assignment_plan": plan},
        },
    )
    write(
        last / "batch_summary.json",
        {
            "cases": [
                {
                    "case_id": cid,
                    "attempts": {post: trace(last, post, 2)},
                    "prior_attempts": {post: [{"result_path": "unused-fresh-attempt"}]},
                }
            ]
        },
    )
    return first, last, cid, levels


def test_final_batches_reports_only_the_latest_trace_for_each_assignment(tmp_path):
    first, last, cid, (old, _, post) = final_lineage(tmp_path)
    with pytest.raises(ValueError, match="still has assignments to recover"):
        timeline.main([str(first), "--final-batches", "--output", str(tmp_path / "timeline.json")])
    args = ["--final-batches", "--draws", "0", "--output", str(tmp_path / "timeline.json")]
    result = timeline.main([str(last), *args])
    assert result["final_batch_coverage"] == {"final_assignments": 3, "with_trace": 2, "without_trace": 1}
    assert {s["run_id"] for s in result["runs"]} == {f"first:{cid}:{old}", f"last:{cid}:{post}__retry_2"}
    assert len(result["contrasts"]) == result["contrasts"][0]["pairs"] == 1
    with pytest.raises(ValueError, match="more than one supplied batch"):
        timeline.main([str(last), str(last), *args])


def test_contrast_pricing_uses_the_same_seconds_as_the_event_timeline(fixture_runs):
    loads = [timeline.workload(run) for run in fixture_runs.values()]
    report = timeline.contrasts(loads, PARAMETERS, draws=0)
    for contrast in report["contrasts"]:
        index = list(timeline.WORKFLOWS).index(contrast["factor"])
        other = {load["workflow"]: timeline.price(load, P) for load in loads}
        pairs = [
            (first, other[wf[:index] + (contrast["to"],) + wf[index + 1 :]])
            for wf, first in other.items()
            if wf[index] == contrast["from"] and wf[:index] + (contrast["to"],) + wf[index + 1 :] in other
        ]
        assert contrast["pairs"] == len(pairs) == 1
        a, b = pairs[0]
        assert contrast["reconstructed_seconds"] == pytest.approx(
            b["physician_active_seconds"] - a["physician_active_seconds"], abs=0.0051
        )
        measures = contrast["documentation_measures"]
        assert measures["documentation"]["reconstructed_seconds"] == pytest.approx(
            b["audit_log_proxy_seconds"]["documentation"] - a["audit_log_proxy_seconds"]["documentation"], abs=0.0051
        )
        assert measures["documentation_with_dictation"]["reconstructed_seconds"] == pytest.approx(
            b["documentation_with_dictation_seconds"] - a["documentation_with_dictation_seconds"], abs=0.0051
        )


def test_copying_one_draft_line_to_another_section_or_a_second_item_costs_a_pull():
    fixture_text = "Fixture symptoms improved"
    before = {"sections": {"Subjective": {"History": [fixture_text]}}}
    after = {"sections": {"Subjective": {"History": [fixture_text, fixture_text]}, "Assessment": fixture_text}}
    assert timeline.revision("editing", before, after, set(), set()) == {"editing": 0, "pull": 2}
