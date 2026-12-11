"""Fictional encounters for the test suite."""

import json
from collections.abc import Set
from copy import deepcopy
from typing import Any

import pytest

from tests.support.pharmacy import Pharmacy
from tests.support.prescribing import DIAGNOSIS, RecordedHIS, RecordedRole, name_case
from twinhospital.linked import soap_visit
from twinhospital.linked.clinical import LinkedEncounterRunner
from twinhospital.linked.document_fact_verification import POLICY as DOCUMENT_POLICY
from twinhospital.linked.document_fact_verification import verified_audits
from twinhospital.linked.emergency import soap_sections, verified_closure
from twinhospital.linked.native_pharmacy import OPERATORS
from twinhospital.linked.scenario_design import EMERGENCY_V3

SECOND = {"code": "R68.89", "system": DIAGNOSIS["system"], "display": "Fixture second condition"}


UNKNOWN_TIME = {"basis": "History predating arrival; exact time is not recorded.", "event_time_known": False}


STORY_REF, PRIOR_REF, FINDING_REF, CLOSING_REF, CLOSING_WORKUP_REF = ("src_" + c * 24 for c in "abcde")
EARLY_REPORT, LATE_REPORT, CLOSING_REPORT, VITAL = ("obs_" + c * 24 for c in "1234")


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
    def __init__(self, pharmacy: Pharmacy | None = None):
        super().__init__()
        self.pharmacy = pharmacy

    def write_accounts(self):
        return self.pharmacy.write_accounts() if self.pharmacy else {}

    def execute(self, operation, payload, context):
        if operation in OPERATORS:
            assert self.pharmacy is not None
            return self.pharmacy.port.execute(operation, payload, context)
        if operation == "diagnosis.catalogue":
            return {
                "status": "executed",
                "data": {"items": [DIAGNOSIS, SECOND]},
                "readback": {},
                "readback_verified": True,
                "native_effect": True,
            }
        result = super().execute(operation, payload, context)
        if self.pharmacy:
            self.pharmacy.clinical_write(operation, payload, context, result)
        return result


def soap_runner(
    tmp_path, *, setting=None, verify=False, revise_note=False, directory=None, actors=None, design=EMERGENCY_V3
):
    return LinkedEncounterRunner(
        actors or SoapActors(revise_note),
        SoapHIS(Pharmacy(tmp_path / "native") if design == "emergency-v4" else None),
        medication_directory=directory,
        close_prescription_loop=True,
        medication_names_only=True,
        verify_document_facts=verify,
        scenario_design=design,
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


class RoleActors(SoapActors):
    def __init__(self, role_class):
        super().__init__()
        self.role_class = role_class

    def session(self, scope, role, family):
        return self.role_class(role, family, self.revise_note)
