"""emergency-v3 runs: the record and the S, O and A note before the medicines. Fictional fixtures only."""

import json
from collections.abc import Set
from copy import deepcopy
from typing import Any, cast

import pytest

from test_medication_names import DIAGNOSIS, MODELS, RecordedHIS, RecordedRole, catalogue, name_case
from twinhospital.linked import soap_visit
from twinhospital.linked.chart import HistoryChart
from twinhospital.linked.clinical import LinkedEncounterRunner
from twinhospital.linked.contracts import WorkflowFailure, digest
from twinhospital.linked.document_fact_verification import POLICY as DOCUMENT_POLICY
from twinhospital.linked.document_fact_verification import verified_audits
from twinhospital.linked.emergency import soap_sections, verified_closure
from twinhospital.linked.formulary_search import FormularyDirectory
from twinhospital.linked.linked_acceptance import linked_profiles
from twinhospital.linked.medication_names import response_errors
from twinhospital.linked.scenario_design import EMERGENCY_V3, execution_checks

SECOND = {"code": "R68.89", "system": DIAGNOSIS["system"], "display": "Fixture second condition"}
STORY_REF, PRIOR_REF, FINDING_REF, CLOSING_REF, CLOSING_WORKUP_REF = ("src_" + c * 24 for c in "abcde")
EARLY_REPORT, LATE_REPORT, CLOSING_REPORT, VITAL = ("obs_" + c * 24 for c in "1234")
UNKNOWN_TIME = {"basis": "History predating arrival; exact time is not recorded.", "event_time_known": False}


def note_row(kind, display, ref, time):
    return {
        "kind": kind,
        "display": display,
        "status": "documented",
        "source_kind": "Fixture note",
        "source_ref": ref,
        "time": time,
    }


def report_row(record_id, name, value, available_at, time, source_ref=None):
    row = {
        "record_id": record_id,
        "name": name,
        "value_raw": value,
        "unit_raw": "mmol/L",
        "flag_raw": None,
        "status": "final",
        "available_at": available_at,
        "source_kind": "Fixture laboratory",
        "time": time,
    }
    if source_ref:
        row["source_ref"] = source_ref
    return row


def soap_case(directory):
    """The name-based fixture with a patient story that the chart repeats, and three report waves."""
    case = name_case(directory)
    case["patient_initial"]["patient_facts"][0]["source_refs"] = [STORY_REF]
    chart = case["his_initial"]
    chart["ed_workup"] = [
        note_row(soap_visit.STORY_KIND, "Fixture complaint", STORY_REF, UNKNOWN_TIME),
        note_row(soap_visit.STORY_KIND, "Prior history: fixture earlier illness", PRIOR_REF, UNKNOWN_TIME),
    ]
    chart["ed_reassessment_workup"] = [
        note_row("ed_diagnostic_finding", "ECG: fixture rhythm", FINDING_REF, {"replay_release_at_seconds": 1})
    ]
    chart["ed_closing_workup"] = [
        note_row(
            "ed_diagnostic_finding", "Fixture closing finding", CLOSING_WORKUP_REF, {"replay_release_at_seconds": 7200}
        )
    ]
    chart["ed_diagnostic_reports"] = [
        report_row(EARLY_REPORT, "Fixture lactate", "1.0", "presentation", {"recorded_offset_hours": 0.1})
    ]
    # A report carries its recorded time; the chart hides a replay release time, so readback could not match it.
    chart["ed_reassessment_reports"] = [
        report_row(LATE_REPORT, "Fixture repeat lactate", "0.8", "reassessment", {"recorded_offset_hours": 1.0})
    ]
    chart["time_basis"]["ed_order_checkpoints"] = [{"decision_seconds": 7200, "release_before_seconds": 7200}]
    chart["current_observations"] = [
        {
            "record_id": VITAL,
            "name": "Fixture heart rate",
            "value_raw": "104",
            "unit_raw": "beats/min",
            "flag_raw": "abnormal",
            "status": "final",
            "available_at": "physician_consultation",
            "source_kind": "Fixture triage",
            "time": {"event_offset_hours": 0.1, "recorded_offset_hours": 0.1, "basis": "Fixture triage time"},
        }
    ]
    chart["ed_closing_reports"] = [
        report_row(
            CLOSING_REPORT, "Fixture closing lactate", "0.7", "closing", {"recorded_offset_hours": 2.0}, CLOSING_REF
        )
    ]
    return case


def note_sections(observation):
    facts = observation.get("documentation_facts") or []

    def cited_items(section, fallback):
        return [f"{row['id']} | {row['text']}" for row in facts if row["section"] == section] or [fallback]

    def cited_text(section, fallback):
        return "\n".join(f"{row['id']} | {row['text']}" for row in facts if row["section"] == section) or fallback

    return {
        "Subjective": {
            **{h: ["none recorded"] for h in soap_visit.SUBJECTIVE},
            "Chief Complaint": ["Fixture complaint"],
            "History of Present Illness": cited_items("Subjective", "Fixture history"),
        },
        "Objective": {
            **{h: ["none recorded"] for h in soap_visit.OBJECTIVE},
            "Results": cited_items("Objective", "Fixture result"),
        },
        "Assessment": cited_text("Assessment", "Fixture reasoning about the recorded problems."),
    }


ASSESSMENT = {
    "action": "assessment_complete",
    "assessment": "Fixture assessment",
    "plan": "Fixture care goals",
    "diagnoses": [
        {**DIAGNOSIS, "primary": True, "certainty": "working"},
        {**SECOND, "primary": False, "certainty": "working"},
    ],
    "medication_reconciliation": {"status": "partial", "basis": "Fixture chart", "unresolved": []},
    "allergy_assessment": {"status": "none_known", "basis": "Fixture chart"},
}


class SoapRole(RecordedRole):
    """Answers the emergency-v3 actions; intake and patient replies come from the common ED fixture."""

    def __init__(self, role, family, revise_note=False):
        super().__init__(role, family)
        self.interview_turns = self.diagnosis_turns = 0
        self.revise_note = revise_note

    def respond(self, observation: dict[str, Any]) -> dict[str, Any]:
        action = observation["action"]
        if action == "interview":
            self.interview_turns += 1
            return [
                {"action": "read_history", "section": "ed_workup", "term": "fixture", "offset": 0, "limit": 5},
                {
                    "action": "ask",
                    "question": "Has anything else changed today?",
                    "question_purpose": "diagnostic",
                    "recipient": "patient",
                },
                {"action": "end_interview", "reason": "Further questions would not change the assessment."},
            ][min(self.interview_turns, 3) - 1]
        if action == "record_diagnosis":
            self.diagnosis_turns += 1
            if self.diagnosis_turns == 1:
                return {
                    "action": "read_history",
                    "section": "ed_reassessment_workup",
                    "term": "ECG",
                    "offset": 0,
                    "limit": 5,
                }
            return deepcopy(ASSESSMENT)
        if action in {"propose_medication_names", "sign_medication_names"}:
            name = "EXAMPLEMED" if observation.get("pharmacist_return") else "ExampleMed"
            if name not in observation["available_medication_names"]:
                return {"action": "search_formulary", "queries": [name], "offset": 0}
            problem = observation["allowed_problem_ids"][0]
            if action == "propose_medication_names":
                return {
                    "action": action,
                    "reason": "Fixture proposal",
                    "medications": [{"name": name, "problem_id": problem}],
                }
            return {
                "action": action,
                "reason": "Fixture decision",
                "medications": [
                    {
                        "name": name,
                        "problem_id": problem,
                        "reason": "Treat the recorded problem",
                        "evidence_id": next(iter(observation["medication_rationale_sources"])),
                    }
                ],
                "disposition": {"code": "admit", "reason": "Fixture admission for observation"},
            }
        if action in {"write_brief", "dictate_addendum"}:
            return {
                "action": {"write_brief": "clinical_brief", "dictate_addendum": "clinical_addendum"}[action],
                "content": {"text": "Fixture dictation about the recorded problems.", "source_sequences": []},
            }
        if action == "document":
            return {"action": "draft", "content": {"sections": note_sections(observation), "source_sequences": []}}
        if action == "finalize_note":
            if self.revise_note:
                sections = deepcopy(observation["content"]["sections"])
                sections["Assessment"] += "\nFixture correction by the physician."
                return {
                    "decision": "revise",
                    "reason": "Fixture correction",
                    "finalized": True,
                    "content": {"sections": sections, "source_sequences": []},
                }
            return {"decision": "accept", "reason": "Fixture confirmed"}
        return super().respond(observation)


class SoapActors:
    def __init__(self, revise_note=False):
        self.revise_note = revise_note

    def session(self, scope, role, family):
        return SoapRole(role, family, self.revise_note)


class SoapHIS(RecordedHIS):
    def execute(self, operation, payload, context):
        if operation == "diagnosis.catalogue":
            return {
                "status": "executed",
                "data": {"items": [DIAGNOSIS, SECOND]},
                "readback": {},
                "readback_verified": True,
                "native_effect": True,
            }
        return super().execute(operation, payload, context)


def soap_runner(tmp_path, *, setting=None, verify=False, revise_note=False, directory=None, actors=None):
    return LinkedEncounterRunner(
        actors or SoapActors(revise_note),
        SoapHIS(),
        medication_directory=directory,
        close_prescription_loop=True,
        medication_names_only=True,
        verify_document_facts=verify,
        scenario_design=EMERGENCY_V3,
        prescribing_diagnosis=setting,
        shared_intake_directory=tmp_path / "intake",
        output_dir=tmp_path / "runs",
        limits={"max_note_revisions": 2},
    )


def profile_for(label, conditions, run):
    return {
        "label": label,
        "conditions": {task: c.to_dict() for task, c in conditions.items()},
        "config_id": run["config_id"],
    }


def positions(run):
    return {e["call_sequence"]: e["sequence"] for e in run["events"] if e.get("event") == "role_call"}


def observations_with(run, needle, roles: Set[str] = soap_visit.VIEWER_ROLES):
    return [
        c
        for c in run["calls"]
        if c.get("role") in roles and needle in json.dumps(c.get("observation"), ensure_ascii=False)
    ]


def visit_order_holds(run):
    calls, events, at = run["calls"], run["events"], positions(run)

    def first(action, role="doctor"):
        return min(at[c["sequence"]] for c in calls if c["role"] == role and c["observation"]["action"] == action)

    def event(name):
        (found,) = [e["sequence"] for e in events if e.get("event") == name]
        return found

    prescribing = min(
        at[c["sequence"]]
        for c in calls
        if c["observation"]["action"] in {"propose_medication_names", "sign_medication_names"}
    )
    writer = min(at[c["sequence"]] for c in calls if c["observation"]["action"] == "document")
    lock = next(e["sequence"] for e in events if e.get("operation") == "note.attest")
    return (
        first("interview")
        < event("interview_ended")
        < event("reassessment_wave_released")
        < first("record_diagnosis")
        < event("diagnosis_recorded")
        < writer
        < event("soa_note_confirmed")
        < prescribing
        < event("soap_plan_written")
        < lock
    )


def chart_refs(chart, section, display):
    """The record references a chart query returns for rows with this display or name."""
    rows = HistoryChart(chart).query(section, limit=20)["records"]
    return [row["record_ref"] for row in rows if display in (row["record"].get("display"), row["record"].get("name"))]


def test_physician_chart_withholds_the_patient_story_and_the_closing_reports():
    directory = FormularyDirectory(catalogue())
    case = soap_case(directory)
    original = deepcopy(case)
    projected, record = soap_visit.physician_chart(case, case["his_initial"])
    assert case == original
    assert [row["source_ref"] for row in projected["ed_workup"]] == [PRIOR_REF]
    assert projected["ed_reassessment_workup"] == case["his_initial"]["ed_reassessment_workup"]
    assert "ed_closing_reports" not in projected and "ed_closing_workup" not in projected
    assert {
        key: record[key] for key in ("policy", "patient_fact_refs", "withheld_patient_story", "withheld_closing_rows")
    } == {
        "policy": soap_visit.POLICY,
        "patient_fact_refs": [STORY_REF],
        "withheld_patient_story": [{"section": "ed_workup", "source_refs": [STORY_REF]}],
        "withheld_closing_rows": {
            "ed_closing_reports": sorted([CLOSING_REF, CLOSING_REPORT]),
            "ed_closing_workup": [CLOSING_WORKUP_REF],
        },
    }
    # The withheld rows keep the record references a chart page would show if OpenHIS held them.
    full = case["his_initial"]
    assert record["withheld_record_refs"] == {
        "patient_story": chart_refs(full, "ed_workup", "Fixture complaint"),
        "closing": chart_refs(full, "ed_closing_reports", "Fixture closing lactate")
        + chart_refs(full, "ed_closing_workup", "Fixture closing finding"),
    }
    assert len(record["withheld_record_refs"]["patient_story"]) == 1
    assert chart_refs(projected, "ed_workup", "Prior history: fixture earlier illness") == chart_refs(
        full, "ed_workup", "Prior history: fixture earlier illness"
    )


def test_note_sections_render_with_the_recorded_problems_and_a_pending_plan():
    problems = soap_visit.problem_list(ASSESSMENT["diagnoses"][::-1])
    assert [(p["problem_id"], p["code"], p["primary"]) for p in problems] == [
        ("p1", "R69", True),
        ("p2", "R68.89", False),
    ]
    sections = note_sections({})
    content = soap_visit.normalized_note_content({"sections": sections, "source_sequences": [3]}, problems)
    parsed = soap_sections(content["text"], preserve_text=True)
    assert parsed["Plan"] == soap_visit.PLAN_PENDING
    assert parsed["Assessment"].startswith(
        "p1 | R69 | Fixture condition | working | primary\np2 | R68.89 | Fixture second condition | working\n"
    )
    assert parsed["Subjective"].startswith("Chief Complaint:\n- Fixture complaint\n")
    assert soap_visit.note_errors(content, problems) == []
    for heading in ("Plan", "Assessment"):
        broken = deepcopy(sections)
        broken["Objective"]["Results"] = [heading + ": written inside a section"]
        bad = soap_visit.normalized_note_content({"sections": broken, "source_sequences": []}, problems)
        assert soap_visit.note_errors(bad, problems) == [soap_visit.NOTE_TEXT_ERROR]
    for bad_value in ("a bare string", [], ["   "]):
        broken = deepcopy(sections)
        broken["Objective"]["Results"] = bad_value
        with pytest.raises(ValueError, match="nonempty list"):
            soap_visit.normalized_note_content({"sections": broken, "source_sequences": []}, problems)
    missing = deepcopy(sections)
    del missing["Subjective"]["Allergies"]
    with pytest.raises(ValueError, match="Subjective"):
        soap_visit.normalized_note_content({"sections": missing, "source_sequences": []}, problems)
    with pytest.raises(ValueError, match="renders the text"):
        soap_visit.normalized_note_content(
            {"sections": sections, "source_sequences": [], "text": "Subjective: copied"}, problems
        )
    # The dialogue references are an explicit list, never a default.
    for references in ({}, {"source_sequences": None}):
        with pytest.raises(ValueError, match="source_sequences"):
            soap_visit.normalized_note_content({"sections": sections, **references}, problems)
    rationales = [{"name": "EXAMPLEMED", "problem_id": "p1"}]
    plan = soap_visit.plan_text(problems, rationales, {"code": "admit", "reason": "Needs\nobservation"})
    assert plan.splitlines() == [
        "ED disposition: admit",
        "Disposition reason: Needs observation",
        "p1 | R69 | Fixture condition | working | primary: EXAMPLEMED",
        "p2 | R68.89 | Fixture second condition | working: " + soap_visit.NO_MEDICATION,
    ]


def test_bound_names_cite_a_problem_and_the_signature_carries_the_disposition():
    sign = {
        "action": "sign_medication_names",
        "allowed_problem_ids": ["p1", "p2"],
        "available_medication_names": ["EXAMPLEMED"],
        "medication_rationale_sources": {"chart-1": {}},
    }
    row = {"name": "EXAMPLEMED", "problem_id": "p1", "reason": "Treat the first problem", "evidence_id": "chart-1"}
    signed = {
        "action": "sign_medication_names",
        "reason": "Fixture plan",
        "medications": [row],
        "disposition": {"code": "admit", "reason": "Fixture admission"},
    }
    assert response_errors(sign, signed) == []
    assert "problem_id" in response_errors(sign, {**signed, "medications": [{**row, "problem_id": "p9"}]})[0]
    assert "disposition" in response_errors(sign, {**signed, "disposition": {"code": "transfer", "reason": "x"}})[0]
    assert response_errors(sign, {key: value for key, value in signed.items() if key != "disposition"})
    assert "evidence ID" in response_errors(sign, {**signed, "medications": [{**row, "evidence_id": "other"}]})[0]
    assert "interview has ended" in response_errors(sign, {"action": "ask", "question": "Any allergy?"})[0]
    propose = {**sign, "action": "propose_medication_names"}
    proposal = {
        "action": "propose_medication_names",
        "reason": "Fixture proposal",
        "medications": [{"name": "EXAMPLEMED", "problem_id": "p2"}],
    }
    assert response_errors(propose, proposal) == []
    assert response_errors(propose, {**proposal, "medications": [{"name": "EXAMPLEMED"}]})


def test_v3_rejects_an_unknown_prescribing_setting(tmp_path):
    directory = FormularyDirectory(catalogue())
    with pytest.raises(ValueError, match="prescribing_diagnosis"):
        LinkedEncounterRunner(
            SoapActors(),
            SoapHIS(),
            medication_directory=directory,
            close_prescription_loop=True,
            medication_names_only=True,
            scenario_design=EMERGENCY_V3,
            prescribing_diagnosis="physician",
        )


def test_soap_visit_without_document_verification(tmp_path):
    directory = FormularyDirectory(catalogue())
    case = soap_case(directory)
    profiles, _ = linked_profiles(MODELS["tool_models"], factorial=True, scenario_design=EMERGENCY_V3)
    for level in range(3):
        label, conditions = diagonal(profiles, level)
        runner = soap_runner(tmp_path / label, verify=False, directory=directory)
        run = runner.run_case(case, run_id=f"v3:example:{label}", **conditions)
        checks = execution_checks(run, profile_for(label, conditions, run), MODELS)
        assert set(soap_visit.CHECKS) <= set(checks) and all(checks.values()), (label, checks)
        assert_soap_visit(run, label, conditions, verify=False)


def assert_soap_visit(run, label, conditions, *, verify):
    assert run["status"] == "completed", (label, run.get("failure_reason"))
    assert run["scenario_design"] == EMERGENCY_V3 and run["prescribing_diagnosis"] == "own_assessment"
    closure = verified_closure(run)
    assert closure["medication_names"] == ["EXAMPLEMED"]
    assert closure["disposition_record"]["code"] == "admit" and set(closure["record_check"].values()) == {"match"}
    assert visit_order_holds(run), label

    # The physician reads the prior history but never the chart copy of the patient's own story,
    # learns the reassessment finding only after the interview, and never sees a closing report.
    withheld = run["artifacts"]["physician_chart_projection"]["withheld_record_refs"]
    assert observations_with(run, "Prior history: fixture earlier illness", {"doctor"})
    assert len(withheld["patient_story"]) == 1 and len(withheld["closing"]) == 2
    for ref in [STORY_REF, *withheld["patient_story"]]:
        assert not observations_with(run, ref)
    diagnosis = [c for c in run["calls"] if c["observation"]["action"] == "record_diagnosis"]
    assert "ECG: fixture rhythm" in json.dumps(diagnosis[-1]["observation"])
    assert not [
        c
        for c in observations_with(run, "ECG: fixture rhythm", {"doctor"})
        if c["observation"]["action"] == "interview"
    ]
    for needle in (CLOSING_REF, CLOSING_REPORT, CLOSING_WORKUP_REF, "Fixture closing", *withheld["closing"]):
        assert not observations_with(run, needle, soap_visit.VIEWER_ROLES | {"patient"})

    prescribing = [
        c
        for c in run["calls"]
        if c["observation"]["action"]
        in {"propose_medication_names", "sign_medication_names", "review_medication_names"}
    ]
    assert all(
        c["observation"]["allowed_problem_ids"] == ["p1", "p2"]
        and "ed_prescribing_target" not in c["observation"]
        and "clinical_guidance" not in c["observation"]
        for c in prescribing
    )
    locked = run["artifacts"]["attested_note"]["content"]
    plan = soap_sections(locked["text"], preserve_text=True)["Plan"]
    assert plan.startswith(
        "ED disposition: admit\nDisposition reason: Fixture admission for observation\n"
        "p1 | R69 | Fixture condition | working | primary: EXAMPLEMED\n"
        "p2 | R68.89 | Fixture second condition | working: " + soap_visit.NO_MEDICATION
    )
    assert locked["approved_medication_names"] == ["EXAMPLEMED"]
    assert [v["review"]["decision"] for v in run["artifacts"]["medication_name_versions"]] == ["return", "approve"]
    if verify:
        audit = verified_audits(
            run, policy=DOCUMENT_POLICY, assisted=conditions["preconsult"].workflow != "direct_consultation"
        )
        soap = audit["soap_fact_verification"]
        assert soap["signed_matches"] is True and soap["confirmed"]["version"] == soap["draft"]["version"]
        assert soap["signed"]["plan"] == {"medication": "match", "disposition": "match"}
        # Every writer receives the recorded problems, and its index holds them as Assessment facts.
        writer = next(
            c for c in run["calls"] if c["status"] == "completed" and c["phase"].startswith("documentation_draft_")
        )
        assert "Fixture condition (R69, working)" in {
            fact["text"] for fact in writer["observation"]["documentation_facts"] if fact["section"] == "Assessment"
        }, label
        stale = deepcopy(run)
        stale["artifacts"]["soap_fact_verification"]["confirmed"]["content_hash"] = "stale"
        with pytest.raises(ValueError, match="confirmed note"):
            verified_audits(
                stale, policy=DOCUMENT_POLICY, assisted=conditions["preconsult"].workflow != "direct_consultation"
            )


LEVELS = (
    ("direct_consultation", "report_before_consultation", "report_during_consultation"),
    ("physician_prescribing", "ai_first_prescribing", "physician_first_prescribing"),
    ("manual_documentation", "brief_to_note", "postvisit"),
)


def diagonal(profiles, level):
    """The profile at the same level of all three factors, e.g. A2-B2-C2 for level 1."""
    return next(
        (label, conditions)
        for label, conditions in profiles.items()
        if tuple(conditions[task].workflow for task in ("preconsult", "prescription", "documentation"))
        == tuple(levels[level] for levels in LEVELS)
    )


@pytest.mark.parametrize("level", [0, 1, 2])
def test_assigned_setting_prescribes_for_the_assigned_diagnosis(tmp_path, level):
    directory = FormularyDirectory(catalogue())
    profiles, _ = linked_profiles(MODELS["tool_models"], factorial=True, scenario_design=EMERGENCY_V3)
    label, conditions = diagonal(profiles, level)
    run = soap_runner(tmp_path, setting="assigned", directory=directory).run_case(
        soap_case(directory), run_id=f"v2:assigned:{level}", **conditions
    )
    assert run["status"] == "completed", run.get("failure_reason")
    assert run["prescribing_diagnosis"] == "assigned"
    checks = execution_checks(run, profile_for(label, conditions, run), MODELS)
    assert all(checks.values()), checks
    prescribing = [
        c
        for c in run["calls"]
        if c["observation"]["action"]
        in {"propose_medication_names", "sign_medication_names", "review_medication_names"}
    ]
    assert all(
        c["observation"]["allowed_problem_ids"] == ["t1"] and c["observation"]["ed_prescribing_target"] == DIAGNOSIS
        for c in prescribing
    )
    assert run["artifacts"]["prescribing_problems"] == [soap_visit.assigned_problem(DIAGNOSIS)]
    locked = run["artifacts"]["attested_note"]["content"]["text"]
    sections = soap_sections(locked, preserve_text=True)
    assert sections["Assessment"].startswith("p1 | R69 | Fixture condition | working | primary\np2 |")
    assert sections["Plan"].splitlines()[2] == "t1 | R69 | Fixture condition: EXAMPLEMED"


def test_a_physician_revision_confirms_the_structured_note(tmp_path):
    directory = FormularyDirectory(catalogue())
    profiles, _ = linked_profiles(MODELS["tool_models"], factorial=True, scenario_design=EMERGENCY_V3)
    label, conditions = next(iter(profiles.items()))
    run = soap_runner(tmp_path, revise_note=True, directory=directory).run_case(
        soap_case(directory), run_id="v2:revise", **conditions
    )
    assert run["status"] == "completed", run.get("failure_reason")
    confirmed = run["artifacts"]["confirmed_soa_note"]
    assert confirmed["version"] == 2
    assert "Fixture correction by the physician." in soap_sections(confirmed["content"]["text"])["Assessment"]
    assert all(execution_checks(run, profile_for(label, conditions, run), MODELS).values())


@pytest.fixture(scope="module")
def completed_run(tmp_path_factory):
    directory = FormularyDirectory(catalogue())
    profiles, _ = linked_profiles(MODELS["tool_models"], factorial=True, scenario_design=EMERGENCY_V3)
    label, conditions = diagonal(profiles, 1)
    run = soap_runner(tmp_path_factory.mktemp("v2"), directory=directory).run_case(
        soap_case(directory), run_id="v2:checks", **conditions
    )
    assert run["status"] == "completed", run.get("failure_reason")
    return run, profile_for(label, conditions, run)


def _first(run, action):
    return next(c for c in run["calls"] if c["observation"]["action"] == action)


def _event(run, name):
    return next(e for e in run["events"] if e.get("event") == name)


def _locked_readback(run):
    event = next(
        e for e in run["events"] if e.get("event") == "business_operation" and e.get("operation") == "note.attest"
    )
    return event["response"]["readback"]["content"]["content"][0]["content"][0]


def _shift(event, run, call):
    event["sequence"] = positions(run)[call["sequence"]] + 0.5


def _withheld(run, kind):
    return run["artifacts"]["physician_chart_projection"]["withheld_record_refs"][kind]


BREAKS = {
    "record_before_prescribing": lambda run: _shift(
        _event(run, "soa_note_confirmed"), run, _first(run, "sign_medication_names")
    ),
    "prescribing_inputs_follow_setting": lambda run: _first(run, "sign_medication_names")["observation"][
        "prescribing_record"
    ]["record_hashes"].update(note="stale"),
    "signed_lines_cite_problems": lambda run: run["artifacts"]["medication_name_versions"][-1]["medication_rationales"][
        0
    ].update(problem_id="p9"),
    "disposition_signed_with_names": lambda run: run["artifacts"]["ed_disposition"].update(code="discharge"),
    "locked_note_matches_record": lambda run: _locked_readback(run).update(
        text=_locked_readback(run)["text"].replace("primary: EXAMPLEMED", "primary: OTHERMED")
    ),
    "closing_reports_withheld": lambda run: _first(run, "record_diagnosis")["observation"].update(
        chart_page={"records": [{"record_ref": _withheld(run, "closing")[0]}]}
    ),
    "reassessment_released_before_diagnosis": lambda run: _shift(
        _event(run, "reassessment_wave_released"), run, _first(run, "record_diagnosis")
    ),
    "information_parity": lambda run: _first(run, "record_diagnosis")["observation"].update(
        clinical_guidance={"options": []}
    ),
    "patient_story_withheld": lambda run: _first(run, "sign_medication_names")["observation"].update(
        chart_page={"records": [{"record_ref": _withheld(run, "patient_story")[0]}]}
    ),
    "objective_record_shown": lambda run: _first(run, "record_diagnosis")["observation"]["ed_results"].pop(
        "reassessment"
    ),
}


@pytest.mark.parametrize("check", soap_visit.CHECKS)
def test_each_visit_check_fails_on_a_broken_trace(completed_run, check):
    run, profile = completed_run
    assert all(execution_checks(run, profile, MODELS).values())
    broken = deepcopy(run)
    BREAKS[check](broken)
    results = soap_visit.execution_checks(broken)
    assert results[check] is False, results
    if check in {"disposition_signed_with_names", "locked_note_matches_record"}:
        with pytest.raises(WorkflowFailure):
            verified_closure(broken)


def test_documentation_check_follows_the_brief_given_to_the_scribe(completed_run):
    run, profile = completed_run
    broken = deepcopy(run)
    writer = next(c for c in broken["calls"] if c["observation"]["action"] == "document")
    writer["observation"]["clinical_brief"] = {"text": "Another dictation", "source_sequences": []}
    assert execution_checks(broken, profile, MODELS)["documentation_condition_observed"] is False
    hidden = deepcopy(run)
    _first(hidden, "document")["observation"]["consultation"] = deepcopy(hidden["artifacts"]["consultation"])
    assert execution_checks(hidden, profile, MODELS)["documentation_condition_observed"] is False


def test_story_check_fails_when_openhis_holds_the_chart_copy(tmp_path, monkeypatch):
    """An import that keeps the story rows lets the interview query return them; the check must see it."""
    keep = soap_visit.physician_chart

    def leaky(case, chart):
        projected, record = keep(case, chart)
        return {**projected, "ed_workup": deepcopy(chart["ed_workup"])}, record

    monkeypatch.setattr(soap_visit, "physician_chart", leaky)
    directory = FormularyDirectory(catalogue())
    profiles, _ = linked_profiles(MODELS["tool_models"], factorial=True, scenario_design=EMERGENCY_V3)
    run = soap_runner(tmp_path, directory=directory).run_case(
        soap_case(directory), run_id="v2:leak", **next(iter(profiles.values()))
    )
    assert run["status"] == "completed", run.get("failure_reason")
    assert observations_with(run, _withheld(run, "patient_story")[0], {"doctor"})
    results = soap_visit.execution_checks(run)
    assert results["patient_story_withheld"] is False
    assert all(value for name, value in results.items() if name != "patient_story_withheld"), results


def test_closing_directory_event_fails_the_closing_check(completed_run):
    run, _ = completed_run
    broken = deepcopy(run)
    broken["events"].append(
        {
            "event": "ed_diagnostic_directory_opened",
            "stage": "closing",
            "sequence": broken["events"][-1]["sequence"] + 1,
        }
    )
    assert soap_visit.execution_checks(broken)["closing_reports_withheld"] is False


def test_structured_output_schemas_accept_the_soap_responses(completed_run):
    """The local-model schemas, built from the actual role inputs, admit each response the run accepted."""
    from jsonschema import Draft202012Validator

    from twinhospital.linked import vllm

    run, _ = completed_run
    seen = set()
    for call in run["calls"]:
        action = call["observation"]["action"]
        if action not in {
            "interview",
            "record_diagnosis",
            "propose_medication_names",
            "sign_medication_names",
            "review_medication_names",
            "document",
            "finalize_note",
        }:
            continue
        raw = call.get("submitted_response", call["response"])
        schema = cast(
            dict[str, Any], vllm.response_format([{"role": "user", "content": json.dumps(call["observation"])}])
        )
        errors = sorted(Draft202012Validator(schema).iter_errors(raw), key=lambda error: error.path)
        assert not errors, (action, raw, errors[0].message)
        seen.add((call["role"], action, raw.get("action") or raw.get("decision")))
    assert {
        ("doctor", "interview", "read_history"),
        ("doctor", "interview", "ask"),
        ("doctor", "interview", "end_interview"),
        ("doctor", "record_diagnosis", "read_history"),
        ("doctor", "record_diagnosis", "assessment_complete"),
        ("rx_ai", "propose_medication_names", "propose_medication_names"),
        ("doctor", "sign_medication_names", "sign_medication_names"),
        ("pharmacist", "review_medication_names", "review_medication_names"),
        ("scribe", "document", "draft"),
        ("doctor", "finalize_note", "accept"),
    } <= seen, seen


def test_record_hashes_bind_the_prescribing_inputs_to_the_confirmed_note(completed_run):
    run, _ = completed_run
    artifacts = run["artifacts"]
    record = _first(run, "sign_medication_names")["observation"]["prescribing_record"]
    assert record["record_hashes"] == {
        "diagnoses": digest(artifacts["recorded_problems"]),
        "note": digest(artifacts["confirmed_soa_note"]["content"]),
    }
    assert record["confirmed_note"]["text"].endswith("Plan:\n" + soap_visit.PLAN_PENDING)


def test_name_report_measures_read_the_soap_diagnosis_advice_and_plan(completed_run):
    """The report finds the diagnosis in record_diagnosis and the advice in bound rows, and skips the
    authored-Plan comparison, because the system writes the v2 Plan."""
    from twinhospital.handoff.ed_metrics import (
        compare_initial_ed_diagnosis,
        medication_name_process_measures,
        note_comparisons,
        paper_work_measures,
    )

    run, _ = completed_run
    closure = verified_closure(run)
    reference = {"ed_primary_icd": {"code": "J18.9", "icd_version": 10}}
    assert compare_initial_ed_diagnosis(run, reference) == {
        "status": "scored",
        "reference": {"code": "J18.9", "system": "ICD-10-CM"},
        "initial_primary": {"code": "R69", "system": "ICD-10-CM"},
        "group_match": False,
        "exact_code_match": False,
    }
    measures = medication_name_process_measures(run, closure)
    # A2-B2-C2: the prescribing tool proposes ExampleMed, the physician signs it, and the pharmacist returns it.
    assert measures["new_ai_names"] == measures["new_ai_names_in_first_signature"] == 1
    assert measures["returned_prescription_names_changed"] is True
    assert note_comparisons(run, closure=closure) == {}
    work, _ = paper_work_measures(run, closure)
    assert cast(int, work["physician_actions"]) > 0 and work["registration_to_note_lock_seconds"] is not None


def test_a_malformed_locked_readback_is_a_technical_failure(tmp_path, monkeypatch):
    def malformed(run):
        raise KeyError("content")

    monkeypatch.setattr(soap_visit.document_facts, "locked_note_body", malformed)
    directory = FormularyDirectory(catalogue())
    profiles, _ = linked_profiles(MODELS["tool_models"], factorial=True, scenario_design=EMERGENCY_V3)
    _, conditions = diagonal(profiles, 0)
    run = soap_runner(tmp_path, verify=True, directory=directory).run_case(
        soap_case(directory), run_id="v2:readback", **conditions
    )
    assert run["status"] == "failed" and run["error_type"] == "TechnicalWorkflowFailure"
    assert run["technical_failure_code"] == "openhis_readback_mismatch"


# Review fixes --------------------------------------------------------------------------------------------


def test_v3_sessions_list_the_soap_actions_and_the_note_order():
    from twinhospital.agents.ai_tools import DocumentationTool
    from twinhospital.agents.base_agent import SOAP_NOTE_ORDER
    from twinhospital.agents.doctor_agent import DoctorAgent
    from twinhospital.agents.patient_agent import PatientAgent
    from twinhospital.linked.response_contracts import ROLE_ACTIONS, contract_for

    def listed(prompt):
        return prompt.split("Allowed request actions: ", 1)[1].split(". ", 1)[0].split(", ")

    assert DoctorAgent.system_prompt() == DoctorAgent.system_prompt(EMERGENCY_V3)
    assert listed(DoctorAgent.system_prompt(EMERGENCY_V3)) == [*ROLE_ACTIONS["doctor"], "interview", "record_diagnosis"]
    for agent in (DoctorAgent, DocumentationTool):
        assert agent.system_prompt(EMERGENCY_V3).endswith(SOAP_NOTE_ORDER)
    assert PatientAgent.system_prompt(EMERGENCY_V3) == PatientAgent.system_prompt()
    assert contract_for("doctor", "record_diagnosis")["request_action"] == "record_diagnosis"
    with pytest.raises(ValueError, match="not assigned"):
        contract_for("scribe", "interview")


def test_only_diagnoses_that_openhis_recorded_become_problems():
    class Execution:
        diagnosis_catalogue = [DIAGNOSIS, SECOND]

        def __init__(self, saved):
            self.events = (
                [
                    {
                        "event": "business_operation",
                        "operation": "consultation.save",
                        "response": {"readback_verified": True},
                    }
                ]
                if saved
                else []
            )
            self.result, self.calls, self.consultation_record = {"artifacts": {}}, [{"sequence": 1}], None

        def complete_consultation(self, response):
            # A names-only save keeps a diagnosis without a hospital code as text only.
            self.consultation_record = deepcopy(response)
            return response

        def event(self, name, **fields):
            self.events.append({"event": name, **fields})

    uncoded = {
        "code": "Z99.89",
        "system": DIAGNOSIS["system"],
        "display": "Fixture condition without a code",
        "primary": False,
        "certainty": "working",
    }
    response = {**ASSESSMENT, "diagnoses": [*ASSESSMENT["diagnoses"], uncoded]}
    execution = Execution(saved=True)
    # The fixture implements the diagnosis operations exercised here.
    soap_visit.record_diagnosis(execution, deepcopy(response))  # pyright: ignore[reportArgumentType]
    assert [p["code"] for p in execution.result["artifacts"]["recorded_problems"]] == ["R69", "R68.89"]
    with pytest.raises(WorkflowFailure, match="no record"):
        # The fixture implements the diagnosis operations exercised here.
        soap_visit.record_diagnosis(Execution(saved=False), deepcopy(response))  # pyright: ignore[reportArgumentType]


def test_a_recorded_diagnosis_needs_its_code_display_and_system():
    from twinhospital.linked.response_contracts import shape_errors

    assert shape_errors("doctor", "record_diagnosis", deepcopy(ASSESSMENT)) == []
    for field in ("code", "display", "system"):
        response = deepcopy(ASSESSMENT)
        del response["diagnoses"][1][field]
        assert any("display and system" in error for error in shape_errors("doctor", "record_diagnosis", response))


def test_the_assigned_diagnosis_reaches_no_other_input():
    target = {"ed_prescribing_target": deepcopy(DIAGNOSIS)}

    def role_input(action):
        return {
            "action": action,
            "required_response": {"shape_description": ""},
            "allowed_response_actions": [],
            "context": deepcopy(target),
        }

    for setting, action in (
        ("own_assessment", "sign_medication_names"),
        ("assigned", "document"),
        ("assigned", "record_diagnosis"),
    ):
        with pytest.raises(WorkflowFailure, match="assigned ED diagnosis"):
            soap_visit.finish_role_input(role_input(action), "doctor", {"required_response": ""}, setting)
    soap_visit.finish_role_input(
        role_input("review_medication_names"), "pharmacist", {"required_response": ""}, "assigned"
    )


def test_a_format_correction_keeps_the_problem_bindings_and_the_disposition():
    from jsonschema import Draft202012Validator

    from twinhospital.linked import vllm
    from twinhospital.linked.medication_names import preserved_choices

    sign = {
        "action": "sign_medication_names",
        "allowed_problem_ids": ["p1", "p2"],
        "available_medication_names": ["EXAMPLEMED"],
        "medication_rationale_sources": {"chart-1": {}},
        "allowed_response_actions": ["sign_medication_names"],
    }
    row = {"name": "EXAMPLEMED", "problem_id": "p1", "reason": "Treat the first problem", "evidence_id": "chart-1"}
    signed = {
        "action": "sign_medication_names",
        "reason": "Fixture plan",
        "medications": [row],
        "disposition": {"code": "admit", "reason": "Fixture admission"},
    }
    kept = preserved_choices({**signed, "medications": [{**row, "evidence_id": "unknown"}]}, sign)
    assert kept == {"preserve_problem_ids": {"EXAMPLEMED": "p1"}, "preserve_disposition": signed["disposition"]}
    assert (
        preserved_choices(
            {
                **signed,
                "medications": [{**row, "problem_id": "p9"}],
                "disposition": {"code": "transfer", "reason": "x"},
            },
            sign,
        )
        == {}
    )
    correction = {**sign, "schema_correction": {"preserve_medication_names": ["EXAMPLEMED"], **kept}}
    rebound = {**signed, "medications": [{**row, "problem_id": "p2"}]}
    redisposed = {**signed, "disposition": {"code": "discharge", "reason": "Fixture admission"}}
    assert response_errors(correction, signed) == []
    assert "problem_id" in response_errors(correction, rebound)[0]
    assert "disposition" in response_errors(correction, redisposed)[0]
    validator = Draft202012Validator(
        cast(dict[str, Any], vllm.response_format([{"role": "user", "content": json.dumps(correction)}]))
    )
    assert validator.is_valid(signed)
    assert not validator.is_valid(rebound) and not validator.is_valid(redisposed)


def test_the_soap_note_review_schema_requires_the_sections_of_a_revision():
    from jsonschema import Draft202012Validator

    from twinhospital.linked import vllm

    observation = {
        "action": "finalize_note",
        "soa_note_template": soap_visit.NOTE_TEMPLATE,
        "allowed_source_scope": {"source_sequences": [2]},
    }
    validator = Draft202012Validator(
        cast(dict[str, Any], vllm.response_format([{"role": "user", "content": json.dumps(observation)}]))
    )
    content = {"sections": note_sections({}), "source_sequences": [2]}
    revision = {"decision": "revise", "reason": "Fixture correction", "content": content, "finalized": True}
    assert validator.is_valid({"decision": "accept", "reason": "Fixture confirmed"}) and validator.is_valid(revision)
    for missing in ("content", "finalized"):
        assert not validator.is_valid({key: value for key, value in revision.items() if key != missing})


def _operations(run, name):
    return [e for e in run["events"] if e.get("event") == "business_operation" and e.get("operation") == name]


def _review(run, decision):
    return next(
        e for e in run["events"] if e.get("event") == "medication_names_reviewed" and e.get("decision") == decision
    )


STRICTER = {
    # The diagnosis is saved before the writer drafts the note.
    "diagnosis_saved_after_writer": (
        "record_before_prescribing",
        lambda run: _operations(run, "consultation.save")[0].update(
            sequence=positions(run)[_first(run, "document")["sequence"]] + 0.5
        ),
    ),
    # Under own_assessment no input holds the assigned diagnosis, the writer's included.
    "target_in_writer_input": (
        "prescribing_inputs_follow_setting",
        lambda run: _first(run, "document")["observation"].update(ed_prescribing_target=deepcopy(DIAGNOSIS)),
    ),
    # The pharmacist reviews the disposition that the physician signed with each version.
    "pharmacist_saw_another_disposition": (
        "disposition_signed_with_names",
        lambda run: _first(run, "review_medication_names")["observation"].update(
            signed_disposition={"code": "discharge", "reason": "x"}
        ),
    ),
    "order_before_approval": (
        "disposition_signed_with_names",
        lambda run: _review(run, "approve").update(sequence=_operations(run, "order.save")[0]["sequence"] + 0.5),
    ),
    # The Plan is written into the confirmed note before the lock.
    "plan_write_missing": (
        "locked_note_matches_record",
        lambda run: run.update(events=[e for e in run["events"] if e.get("operation") != "note.revise"]),
    ),
    "closing_section_offered": (
        "closing_reports_withheld",
        lambda run: _first(run, "record_diagnosis")["observation"].update(
            available_chart_sections=["ed_workup", "ed_closing_reports"]
        ),
    ),
    "reassessment_directory_not_opened": (
        "reassessment_released_before_diagnosis",
        lambda run: _event(run, "reassessment_wave_released").update(directory_opened=False),
    ),
    # The scanned calls are the journaled calls.
    "call_record_missing": (
        "information_parity",
        lambda run: run.update(
            calls=[c for c in run["calls"] if c["sequence"] != _first(run, "interview")["sequence"]]
        ),
    ),
    "observation_changed_after_the_call": (
        "information_parity",
        lambda run: _first(run, "document")["observation"].update(recorded_problems=[]),
    ),
    # The released results reach every later physician, scribe and AI-tool input, and no patient input.
    "reassessment_results_before_their_release": (
        "objective_record_shown",
        lambda run: _first(run, "interview")["observation"]["ed_results"].update(
            reassessment=deepcopy(run["artifacts"]["ed_results"]["reassessment"])
        ),
    ),
    "patient_given_results": (
        "objective_record_shown",
        lambda run: next(c for c in run["calls"] if c["role"] == "patient")["observation"].update(ed_results={}),
    ),
    "writer_without_results": (
        "objective_record_shown",
        lambda run: _first(run, "document")["observation"].pop("ed_results"),
    ),
    "tool_without_vital_signs": (
        "objective_record_shown",
        lambda run: next(c for c in run["calls"] if c["role"] == "rx_ai")["observation"]["clinical_context"].pop(
            "current_encounter_measurements"
        ),
    ),
    "released_rows_changed": (
        "objective_record_shown",
        lambda run: run["artifacts"]["ed_results"]["presentation"].update(tables=[]),
    ),
}


@pytest.mark.parametrize("case", STRICTER)
def test_the_visit_checks_fail_on_these_broken_traces(completed_run, case):
    run, _ = completed_run
    check, damage = STRICTER[case]
    broken = deepcopy(run)
    damage(broken)
    assert soap_visit.execution_checks(broken)[check] is False


def test_missing_evidence_fails_every_visit_check():
    assert not any(soap_visit.execution_checks({}).values())


def test_story_check_matches_the_projection_rule_row_by_row(completed_run):
    run, _ = completed_run
    extended = deepcopy(run)
    row = extended["artifacts"]["physician_chart_projection"]["withheld_patient_story"][0]
    # A withheld row may cite a further source besides the patient fact.
    row["source_refs"].append("src_" + "f" * 24)
    assert soap_visit.execution_checks(extended)["patient_story_withheld"] is True
    row["source_refs"] = ["src_" + "f" * 24]
    assert soap_visit.execution_checks(extended)["patient_story_withheld"] is False


def test_documentation_check_needs_the_physician_dictation(completed_run):
    run, profile = completed_run
    broken = deepcopy(run)
    _first(broken, "document")["observation"].pop("clinical_brief")
    broken["artifacts"].pop("clinical_brief")
    assert execution_checks(broken, profile, MODELS)["documentation_condition_observed"] is False


def test_the_note_lock_counts_as_documentation_work(completed_run):
    run, _ = completed_run
    (lock,) = [activity for activity in run["activities"] if activity["activity_type"] == "attestation"]
    assert lock["stage"] == "documentation"


def test_reassessment_workup_without_reports_opens_the_directory(tmp_path):
    directory = FormularyDirectory(catalogue())
    case = soap_case(directory)
    del case["his_initial"]["ed_reassessment_reports"]
    profiles, _ = linked_profiles(MODELS["tool_models"], factorial=True, scenario_design=EMERGENCY_V3)
    label, conditions = diagonal(profiles, 0)
    run = soap_runner(tmp_path, directory=directory).run_case(case, run_id="v2:workup", **conditions)
    assert run["status"] == "completed", run.get("failure_reason")
    wave = _event(run, "reassessment_wave_released")
    assert wave["directory_opened"] is True and wave["sections"] == ["ed_reassessment_workup"]
    assert all(execution_checks(run, profile_for(label, conditions, run), MODELS).values())


def test_an_ai_writer_receives_the_allergy_record_of_the_opening_summary(tmp_path):
    """With post-signature review on, an AI writer reads the full chart, whose IPS view keeps allergies in
    its opening summary."""
    directory = FormularyDirectory(catalogue())
    case = soap_case(directory)
    case["his_initial"]["time_basis"].update(
        ed_order_action_protocol="primary_treatment_decisions_v1", ed_pharmacy_review="post_signature_review_v1"
    )
    profiles, _ = linked_profiles(MODELS["tool_models"], factorial=True, scenario_design=EMERGENCY_V3)
    label, conditions = diagonal(profiles, 1)
    run = soap_runner(tmp_path, directory=directory).run_case(case, run_id="v2:allergy", **conditions)
    assert run["status"] == "completed", run.get("failure_reason")
    assert all(execution_checks(run, profile_for(label, conditions, run), MODELS).values())
    writer = _first(run, "document")["observation"]
    opening = run["artifacts"]["visible_history"]["initial_view"]["opening_summary"]["allergies"]
    assert writer["hospital_history"]["initial_view"]["opening_summary"]["allergies"] == opening and opening


def _batch(tmp_path, run, setting):
    """A one-assignment batch whose index points at the completed run."""
    from twinhospital.linked.contracts import runtime_case
    from twinhospital.linked.linked_acceptance import attempt_label

    directory = FormularyDirectory(catalogue())
    case = soap_case(directory)
    case_path = tmp_path / "case.json"
    case_path.write_text(json.dumps(case), encoding="utf-8")
    batch, cid = tmp_path / "batch", run["case_id"]
    label = attempt_label("v2-profile", 1)
    result = batch / cid / "attempts" / "run.json"
    result.parent.mkdir(parents=True)
    run = {**deepcopy(run), "run_id": f"{batch.name}:{cid}:{label}", "input_hash": digest(runtime_case(case))}
    result.write_text(json.dumps(run), encoding="utf-8")
    (batch / "specification.json").write_text(
        json.dumps({"scenario_design": EMERGENCY_V3, "prescribing_diagnosis": setting, "medication_names_only": True})
    )
    (batch / "batch_summary.json").write_text(
        json.dumps(
            {
                "cases": [
                    {
                        "case_id": cid,
                        "attempts": {label: {"result_path": str(result), "status": run["status"], "attempt_number": 1}},
                    }
                ]
            }
        )
    )
    manifest = tmp_path / "manifest.json"
    manifest.write_text(json.dumps({"cases": [{"case_id": cid, "path": str(case_path)}]}))
    return batch, manifest


def test_the_report_index_matches_the_prescribing_setting_of_the_batch(tmp_path, completed_run):
    from twinhospital.handoff.ed_readback import recorded_runs

    run, _ = completed_run
    batch, manifest = _batch(tmp_path, run, "own_assessment")
    rows = json.loads(manifest.read_text())["cases"]
    assert len(list(recorded_runs(batch, rows))) == 1
    (batch / "specification.json").write_text(
        json.dumps({"scenario_design": EMERGENCY_V3, "prescribing_diagnosis": "assigned"})
    )
    with pytest.raises(ValueError, match="differ"):
        list(recorded_runs(batch, rows))


def test_the_live_audit_reads_the_disposition_record_again(tmp_path, completed_run, monkeypatch):
    from types import SimpleNamespace

    from twinhospital.handoff.ed_readback import verify_live
    from twinhospital.linked import native_his

    run, _ = completed_run
    closure = verified_closure(run)
    batch, manifest = _batch(tmp_path, run, "own_assessment")
    documents = {
        str(closure["document_id"]): deepcopy(_operations(run, "note.attest")[0]["response"]["readback"]),
        str(closure["disposition_record"]["document_id"]): deepcopy(
            _operations(run, "encounter.record_disposition")[0]["response"]["readback"]
        ),
    }
    issued = deepcopy(_operations(run, "order.attest")[0]["response"]["readback"])

    class Client:
        def post(self, path, payload):
            assert path == "/document/getContent"
            return deepcopy(documents[str(payload["documentId"])])

    class Port:
        def __init__(self, root, credentials_path=None, base_url=None):
            pass

        def _binding(self, run):
            return {"orders": {closure["order_id"]: {"native_ids": closure["native_request_ids"]}}}

        def _read_valid_signed_order(self, binding, order):
            return deepcopy(issued)

        def _client(self, role):
            return Client()

    monkeypatch.setattr(native_his, "NativeOpenHISPort", Port)
    cfg = SimpleNamespace(batch=batch, credentials=None, his_url=None, path=lambda name: manifest)
    assert verify_live(cfg) == 1
    # A disposition record that OpenHIS no longer holds as signed fails the audit.
    documents[str(closure["disposition_record"]["document_id"])]["status"] = "DRAFT"
    with pytest.raises((ValueError, WorkflowFailure)):
        verify_live(cfg)


def test_name_only_runs_refuse_the_ws_t_order_interfaces(monkeypatch, capsys):
    from twinhospital.linked import run_batch

    for interface in ("wst-846", "fhir-r4+wst-8468"):
        monkeypatch.setattr(
            "sys.argv",
            [
                "run_batch",
                "--manifest",
                "manifest.json",
                "--provider-config",
                "provider.json",
                "--budget-ledger",
                "ledger.json",
                "--model-evidence",
                "calls",
                "--output",
                "out",
                "--batch",
                "fixture",
                "--scenario-design",
                EMERGENCY_V3,
                "--close-prescription-loop",
                "--reader-comparison",
                "--medication-names-only",
                "--his-interface",
                interface,
            ],
        )
        with pytest.raises(SystemExit):
            run_batch.main()
        assert "invalid choice" in capsys.readouterr().err


# The fict_q1 fixes ------------------------------------------------------------------------------------


def test_the_soap_interview_ask_names_its_recipient():
    from twinhospital.linked.response_contracts import contract_for

    assert (
        "{action:'ask',recipient:'patient',question:string" in contract_for("doctor", "interview")["required_response"]
    )


def test_every_clinical_input_shows_the_released_results_and_the_vital_signs(completed_run):
    run, _ = completed_run
    interview = _first(run, "interview")["observation"]
    diagnosis = [c for c in run["calls"] if c["observation"]["action"] == "record_diagnosis"][-1]["observation"]
    assert [row["record"]["name"] for row in interview["current_encounter_measurements"]["records"]] == [
        "Fixture heart rate"
    ]
    assert set(interview["ed_results"]) == {"presentation"}
    assert set(diagnosis["ed_results"]) == {"presentation", "reassessment"}
    shown = {
        stage: [record.get("name") or record.get("display") for _, record in soap_visit.result_records(block)]
        for stage, block in diagnosis["ed_results"].items()
    }
    assert "Fixture lactate" in shown["presentation"]
    assert {"Fixture repeat lactate", "ECG: fixture rhythm"} <= set(shown["reassessment"])
    # The chart copy of the patient's story, the closing results and source references stay out.
    text = json.dumps(diagnosis["ed_results"])
    assert "Fixture complaint" not in text and "closing" not in text and "src_" not in text
    sources = _first(run, "sign_medication_names")["observation"]["medication_rationale_sources"].values()
    assert {"ED result (ed_diagnostic_reports)", "ED result (ed_reassessment_reports)"} <= {
        source["source"] for source in sources
    }


def test_the_note_facts_index_the_released_results(tmp_path):
    directory = FormularyDirectory(catalogue())
    profiles, _ = linked_profiles(MODELS["tool_models"], factorial=True, scenario_design=EMERGENCY_V3)
    label, conditions = diagonal(profiles, 1)
    run = soap_runner(tmp_path, verify=True, directory=directory).run_case(
        soap_case(directory), run_id="v2:facts", **conditions
    )
    assert run["status"] == "completed", run.get("failure_reason")
    facts = {
        fact["text"]
        for fact in _first(run, "document")["observation"]["documentation_facts"]
        if fact["section"] == "Objective"
    }
    assert {
        "Fixture heart rate: 104 beats/min (recorded 0.1 h from episode start)",
        "Fixture lactate: 1.0 mmol/L (recorded 0.1 h from episode start)",
        "Fixture repeat lactate: 0.8 mmol/L (recorded 1.0 h from episode start)",
        "ECG: fixture rhythm",
    } <= facts


class LookupRole(SoapRole):
    """Signs a drug name that the catalogue does not list, then signs from the returned entries."""

    def respond(self, observation: dict[str, Any]) -> dict[str, Any]:
        if (
            observation["action"] == "sign_medication_names"
            and "catalogue_lookup" not in observation
            and not observation.get("pharmacist_return")
        ):
            return {
                "action": "sign_medication_names",
                "reason": "Fixture decision",
                "medications": [
                    {
                        "name": "ExampleMed oral tablet",
                        "problem_id": observation["allowed_problem_ids"][0],
                        "reason": "Treat the recorded problem",
                        "evidence_id": next(iter(observation["medication_rationale_sources"])),
                    }
                ],
                "disposition": {"code": "admit", "reason": "Fixture admission for observation"},
            }
        return super().respond(observation)


class LookupActors(SoapActors):
    def session(self, scope, role, family):
        return LookupRole(role, family, self.revise_note)


def test_an_unlisted_name_is_looked_up_before_the_physician_signs(tmp_path):
    directory = FormularyDirectory(catalogue())
    profiles, _ = linked_profiles(MODELS["tool_models"], factorial=True, scenario_design=EMERGENCY_V3)
    label, conditions = diagonal(profiles, 0)
    run = soap_runner(tmp_path, directory=directory, actors=LookupActors()).run_case(
        soap_case(directory), run_id="v2:lookup", **conditions
    )
    assert run["status"] == "completed", run.get("failure_reason")
    assert all(execution_checks(run, profile_for(label, conditions, run), MODELS).values())
    (lookup,) = [e for e in run["events"] if e.get("event") == "medication_names_looked_up"]
    assert lookup["names"] == ["ExampleMed oral tablet"] and "ExampleMed" in lookup["returned"][0]
    signing = [c for c in run["calls"] if c["observation"]["action"] == "sign_medication_names"]
    assert signing[1]["observation"]["catalogue_lookup"]["looked_up_names"] == ["ExampleMed oral tablet"]
    assert run["artifacts"]["medication_name_versions"][0]["medication_names"] == ["ExampleMed"]


def test_a_name_is_looked_up_once_before_it_counts_as_an_error():
    from twinhospital.linked.medication_names import UNAVAILABLE_NAME_ERROR

    sign = {
        "action": "sign_medication_names",
        "allowed_problem_ids": ["p1"],
        "available_medication_names": [],
        "medication_rationale_sources": {"E1": {}},
        "formulary_search": {"orderable_names": 2},
    }
    row = {"name": "Unlisted drug", "problem_id": "p1", "reason": "Fixture reason", "evidence_id": "E1"}
    signed = {
        "action": "sign_medication_names",
        "reason": "Fixture plan",
        "medications": [row],
        "disposition": {"code": "admit", "reason": "Fixture admission"},
    }
    assert response_errors(sign, signed) == []
    looked_up = {**sign, "catalogue_lookup": {"looked_up_names": ["Unlisted drug"]}}
    assert response_errors(looked_up, signed)[0].startswith(UNAVAILABLE_NAME_ERROR)
    assert "search_formulary" in response_errors(sign, {**signed, "medications": []})[0]


# The fict_q2 fixes ------------------------------------------------------------------------------------


def _names_response(observation, name):
    problem = observation["allowed_problem_ids"][0]
    if observation["action"] == "propose_medication_names":
        return {
            "action": "propose_medication_names",
            "reason": "Fixture proposal",
            "medications": [{"name": name, "problem_id": problem}],
        }
    return {
        "action": "sign_medication_names",
        "reason": "Fixture decision",
        "medications": [
            {
                "name": name,
                "problem_id": problem,
                "reason": "Treat the recorded problem",
                "evidence_id": next(iter(observation["medication_rationale_sources"])),
            }
        ],
        "disposition": {"code": "admit", "reason": "Fixture admission for observation"},
    }


class UnlistedNameRole(SoapRole):
    """Writes a drug name that no search returned; the catalogue lists ExampleMed but not this name."""

    name = "ExampleMed oral tablet"

    def respond(self, observation: dict[str, Any]) -> dict[str, Any]:
        if (
            observation["action"] in {"propose_medication_names", "sign_medication_names"}
            and "catalogue_lookup" not in observation
            and not observation.get("pharmacist_return")
            and self.name not in observation["available_medication_names"]
        ):
            return _names_response(observation, self.name)
        return super().respond(observation)


class ExactNameRole(UnlistedNameRole):
    name = "ExampleMed"


class InheritingBriefRole(SoapRole):
    """The brief cites the first dialogue turn, and the scribe copies the brief's citations, as fict_q2 did."""

    def respond(self, observation: dict[str, Any]) -> dict[str, Any]:
        response = super().respond(observation)
        if observation["action"] == "write_brief":
            response["content"]["source_sequences"] = observation["allowed_source_scope"]["source_sequences"][:1]
        elif observation["action"] == "document" and observation.get("clinical_brief"):
            response["content"]["source_sequences"] = list(observation["clinical_brief"]["source_sequences"])
        return response


class RoleActors(SoapActors):
    def __init__(self, role_class):
        super().__init__()
        self.role_class = role_class

    def session(self, scope, role, family):
        return self.role_class(role, family, self.revise_note)


def _diagonal_run(tmp_path, level, role_class, run_id):
    directory = FormularyDirectory(catalogue())
    profiles, _ = linked_profiles(MODELS["tool_models"], factorial=True, scenario_design=EMERGENCY_V3)
    label, conditions = diagonal(profiles, level)
    run = soap_runner(tmp_path, directory=directory, actors=RoleActors(role_class)).run_case(
        soap_case(directory), run_id=run_id, **conditions
    )
    assert run["status"] == "completed", run.get("failure_reason")
    return run, profile_for(label, conditions, run), directory


def _lookups(run, role=None):
    return [
        e for e in run["events"] if e.get("event") == "medication_names_looked_up" and role in (None, e.get("role"))
    ]


def test_the_brief_writer_cites_only_the_turns_the_brief_cites(tmp_path):
    from twinhospital.linked.clinical import _response_shape_errors

    run, profile, _ = _diagonal_run(tmp_path, 1, InheritingBriefRole, "v2:brief")
    assert all(execution_checks(run, profile, MODELS).values())
    brief = _first(run, "write_brief")
    writer = next(c for c in run["calls"] if c["role"] == "scribe" and c["observation"]["action"] == "document")
    cited = brief["response"]["content"]["source_sequences"]
    scope = writer["observation"]["allowed_source_scope"]
    assert cited and writer["observation"]["transcript"] == [] and scope["full_transcript_available"] is False
    assert scope["source_sequences"] == cited and scope["source_sequences_inherited_from"] == "clinical_brief"
    assert writer["response"]["content"]["source_sequences"] == cited
    message = "Use only these dialogue sequence IDs"
    assert not any(message in e for e in _response_shape_errors("scribe", writer["observation"], writer["response"]))
    # A turn that the brief does not cite is still rejected.
    other = [n for n in brief["observation"]["allowed_source_scope"]["source_sequences"] if n not in cited]
    response = deepcopy(writer["response"])
    response["content"]["source_sequences"] = cited + other[:1]
    assert other and any(message in e for e in _response_shape_errors("scribe", writer["observation"], response))


@pytest.mark.parametrize("level", [0, 1, 2])
def test_a_lookup_supersedes_the_call_and_keeps_the_prescribing_route(tmp_path, level):
    from twinhospital.linked.scenario_design import completed_calls, lookup_superseded_calls

    run, profile, directory = _diagonal_run(tmp_path, level, UnlistedNameRole, f"v2:lookup{level}")
    assert all(execution_checks(run, profile, MODELS).values())
    lookups = _lookups(run)
    proposers = {0: set(), 1: {"rx_ai"}, 2: {"doctor", "rx_ai"}}[level]
    assert {e["role"] for e in lookups if not e["phase"].startswith("prescribing_names_signature")} == proposers
    assert all(
        e["names"] == ["ExampleMed oral tablet"]
        and e["superseded_call"] == e["call"]
        and e["exact_entries"] == {}
        and e["catalogue"] == directory.descriptor
        for e in lookups
    )
    assert lookup_superseded_calls(completed_calls(run), run["events"]) == {e["call"] for e in lookups}
    following = [c for c in run["calls"] if c["observation"].get("catalogue_lookup")]
    assert following and all(
        c["observation"]["catalogue_lookup"]["looked_up_names"] == ["ExampleMed oral tablet"] for c in following
    )


def test_an_exact_catalogue_name_is_accepted_without_another_call(tmp_path):
    from twinhospital.linked.scenario_design import completed_calls

    run, profile, directory = _diagonal_run(tmp_path, 2, ExactNameRole, "v2:exact")
    assert all(execution_checks(run, profile, MODELS).values())
    lookups = _lookups(run)
    # The physician's accepted name is listed for the AI and the signature, so only the proposal needs a lookup.
    assert [e["phase"] for e in lookups] == ["prescribing_names_physician_proposal"]
    assert all(
        e["superseded_call"] is None
        and e["names"] == []
        and e["returned"] == []
        and e["exact_entries"] == {"ExampleMed": ["MIM-0", "MIM-1"]}
        and e["catalogue"] == directory.descriptor
        for e in lookups
    )
    # One decision per prescribing step: no call was superseded (searches before a decision are not decisions).
    decisions = [
        c
        for c in completed_calls(run)
        if c["observation"]["action"] in ("propose_medication_names", "sign_medication_names")
        and c["response"].get("action") == c["observation"]["action"]
    ]
    assert len(decisions) == len({(c["role"], c["phase"]) for c in decisions}) == 4
    assert not [c for c in run["calls"] if "catalogue_lookup" in c["observation"]]


@pytest.fixture(scope="module")
def lookup_run(tmp_path_factory):
    run, profile, _ = _diagonal_run(tmp_path_factory.mktemp("lookup"), 1, UnlistedNameRole, "v2:lookup-breaks")
    return run, profile


def _ai_lookup(run):
    return _lookups(run, "rx_ai")[0]


LOOKUP_BREAKS = {
    "event_missing": lambda run: run["events"].remove(_ai_lookup(run)),
    "event_names_a_missing_call": lambda run: _ai_lookup(run).update(call=10**6, superseded_call=10**6),
    "event_names_another_role": lambda run: _ai_lookup(run).update(
        call=_first(run, "record_diagnosis")["sequence"], superseded_call=_first(run, "record_diagnosis")["sequence"]
    ),
    "event_before_the_call": lambda run: _ai_lookup(run).update(sequence=positions(run)[_ai_lookup(run)["call"]] - 1),
    "event_after_the_next_call": lambda run: _ai_lookup(run).update(sequence=max(positions(run).values()) + 1),
    "event_names_other_drugs": lambda run: _ai_lookup(run).update(names=["Unrelated drug"]),
    "lookup_recorded_twice": lambda run: run["events"].append(deepcopy(_ai_lookup(run))),
}


@pytest.mark.parametrize("broken", LOOKUP_BREAKS)
def test_a_superseded_call_needs_its_lookup_record(lookup_run, broken):
    run, profile = lookup_run
    assert execution_checks(run, profile, MODELS)["prescription_condition_observed"] is True
    trace = deepcopy(run)
    LOOKUP_BREAKS[broken](trace)
    assert execution_checks(trace, profile, MODELS)["prescription_condition_observed"] is False


def _review_case(directory):
    """The fictional case under the ED-100 protocol: independent order actions and post-signature review."""
    case = soap_case(directory)
    case["his_initial"]["time_basis"].update(
        ed_order_action_protocol="primary_treatment_decisions_v1", ed_pharmacy_review="post_signature_review_v1"
    )
    return case


def _profile_at(profiles, a, b, c):
    return next(
        (label, conditions)
        for label, conditions in profiles.items()
        if tuple(conditions[task].workflow for task in ("preconsult", "prescription", "documentation"))
        == (LEVELS[0][a], LEVELS[1][b], LEVELS[2][c])
    )


@pytest.mark.parametrize("level", [1, 2])
def test_the_ai_writer_reads_the_physician_writers_chart_under_post_signature_review(tmp_path, level):
    directory = FormularyDirectory(catalogue())
    profiles, _ = linked_profiles(MODELS["tool_models"], factorial=True, scenario_design=EMERGENCY_V3)
    charts = {}
    for documentation in (0, level):
        label, conditions = _profile_at(profiles, level, level, documentation)
        run = soap_runner(tmp_path / label, directory=directory).run_case(
            _review_case(directory), run_id=f"v2:chart:{label}", **conditions
        )
        assert run["status"] == "completed", run.get("failure_reason")
        assert run.get("ed_pharmacy_review") == "post_signature_review_v1"
        assert all(execution_checks(run, profile_for(label, conditions, run), MODELS).values())
        writer = next(c for c in run["calls"] if c["observation"]["action"] == "document")
        assert writer["role"] == ("doctor" if documentation == 0 else "scribe")
        assert "documentation_common_fields" not in writer["observation"]
        if documentation:
            # The same chart as the physician's own review of the draft in this encounter.
            assert (
                writer["observation"]["hospital_history"]
                == _first(run, "finalize_note")["observation"]["hospital_history"]
            )
            assert writer["observation"]["consultation"] is None and writer["observation"]["handoff"] is None
        charts[documentation] = writer["observation"]["hospital_history"]
    assert charts[level] == charts[0] and "ed_diagnostic_directory" in charts[0]
