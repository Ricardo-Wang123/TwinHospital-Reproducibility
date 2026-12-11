"""Each v4 execution check needs positive evidence in the stored encounter."""

from copy import deepcopy

import pytest

from tests.support.cited_notes import run_cited
from twinhospital.linked import soap_visit, v4_checks


@pytest.fixture(scope="module")
def completed(tmp_path_factory):
    return run_cited(tmp_path_factory.mktemp("cited"), "brief_to_note")[0]


def _action(run, name):
    return next(c for c in run["calls"] if c["observation"]["action"] == name and c["status"] == "completed")


def test_all_checks_require_an_encounter(completed):
    assert len(v4_checks.CHECKS) == 9
    assert all(v4_checks.execution_checks(completed).values())
    assert not any(v4_checks.execution_checks({}).values())


@pytest.mark.parametrize("check", [c.__name__ for c in v4_checks.CHECKS])
def test_check_rejects_broken_evidence(completed, check):
    run = deepcopy(completed)
    artifacts = run["artifacts"]
    match check:
        case "writes_use_designated_accounts":
            first = next(iter(run["fulfilment"]["write_accounts"].values()))
            first[0]["user_id"] = ""
        case "pharmacy_two_person_dispense":
            run["fulfilment"]["lines"][0]["quantity"] = 2
        case "evidence_table_matches_inputs":
            _action(run, "document")["evidence_ledger"]["entries"][0]["text"] = "Another finding."
        case "note_items_cite_visible_evidence":
            raw = _action(run, "document")["response"]["content"]
            raw["Subjective"]["Chief Complaint"][0]["cites"] = ["F1"]
        case "links_resolve_to_case_ids":
            record = _action(run, "document")["evidence_ledger"]
            root = record["links"]["BR1"][0]
            record["keys"][root] = "different-case-key"
        case "dictation_items_cite_sources":
            _action(run, "write_brief")["response"]["content"]["items"][0]["cites"] = ["S1"]
        case "assessment_covers_recorded_problems":
            artifacts["attested_note"]["content"]["items"]["Assessment"]["p2"] = []
        case "review_changes_applied":
            review = _action(run, "finalize_note")
            review["response"]["changes"][0]["new"]["text"] = "A different requested revision."
            artifacts["note_reviews"][0]["response"] = deepcopy(review["response"])
        case "signed_names_cite_evidence":
            version = artifacts["medication_name_versions"][0]
            c = next(c for c in run["calls"] if c["sequence"] == version["physician_call"])
            c["response"]["medications"][0]["cites"] = []
    assert not v4_checks.execution_checks(run)[check]


def test_derived_links_must_match_the_authored_items(completed):
    run = deepcopy(completed)
    record = _action(run, "document")["evidence_ledger"]
    other = next(e["id"] for e in record["entries"] if e["id"].startswith("R"))
    record["links"]["BR1"] = [other]
    next(e for e in record["entries"] if e["id"] == "BR1")["links"] = [other]
    assert not v4_checks.links_resolve_to_case_ids(run)


def test_missing_review_and_signed_version_do_not_pass(completed):
    run = deepcopy(completed)
    run["artifacts"]["note_reviews"] = []
    run["artifacts"]["medication_name_versions"] = []
    checks = v4_checks.execution_checks(run)
    assert not checks["review_changes_applied"] and not checks["signed_names_cite_evidence"]


@pytest.mark.parametrize(
    ("role", "field"),
    [
        ("pharmacist", "ed_results"),
        ("pharmacist", "current_encounter_measurements"),
        ("patient", "current_encounter_measurements"),
        ("preconsult_ai", "ed_results"),
    ],
)
def test_objective_record_delivery_is_checked_by_role(completed, role, field):
    run = deepcopy(completed)
    obs = next(c["observation"] for c in run["calls"] if c["role"] == role)
    if role == "pharmacist":
        del obs["clinical_context"][field]
    else:
        obs[field] = run["artifacts"][field]
    assert not soap_visit.execution_checks(run)["objective_record_shown"]


def test_release_evidence_identifies_the_interviewing_physician(completed):
    run = deepcopy(completed)
    end = next(e for e in run["events"] if e["event"] == "interview_ended")
    end["physician_call"] = next(c["sequence"] for c in run["calls"] if c["role"] == "patient")
    assert not soap_visit.execution_checks(run)["reassessment_released_before_diagnosis"]


def test_unclassified_write_and_missing_receipt_do_not_pass(completed):
    run = deepcopy(completed)
    read = next(
        e for e in run["events"] if e.get("operation") == "history.index" and e["event"] == "business_operation"
    )
    read["operation"] = "unclassified.write"
    assert not v4_checks.pharmacy_checks(run)["writes_use_designated_accounts"]
    run = deepcopy(completed)
    run["events"] = [
        e
        for e in run["events"]
        if not (e.get("operation") == "dispense.issue" and e["event"] == "business_request_outcome")
    ]
    assert not v4_checks.pharmacy_checks(run)["pharmacy_two_person_dispense"]
