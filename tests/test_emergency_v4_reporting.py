"""Exercise the cited visit from a fictional patient reply through reporting."""

from copy import deepcopy

import pytest

from tests.support.cited_notes import CitedRole, run_cited
from tests.support.encounters import RoleActors
from twinhospital.handoff import ed_metrics, timeline
from twinhospital.linked import document_fact_verification as audit
from twinhospital.linked import v4_responses


class PartiallyAnswered(CitedRole):
    def respond(self, observation):
        reply = super().respond(observation)
        if observation["action"] == "answer":
            reply["unanswered"] = True
        return reply


@pytest.fixture(scope="module")
def encounter(tmp_path_factory):
    return run_cited(tmp_path_factory.mktemp("mixed"), actors=RoleActors(PartiallyAnswered))


def test_partial_answer_has_both_sources(encounter):
    run, _, _ = encounter
    doc = next(c for c in run["calls"] if c["observation"]["action"] == "document")
    table = doc["evidence_ledger"]
    fact = next(e for e in table["entries"] if e["id"].startswith("F"))
    assert table["keys"][fact["said_at"]] == fact["said_at"]


def test_cited_receipt_survives_report_aggregation(encounter):
    run, profile, _ = encounter
    audits = audit.verified_audits(run, policy=audit.POLICY, assisted=True)
    row = {
        **audits,
        "case_id": run["case_id"],
        "config_id": run["config_id"],
        "document_verification_status": "structurally_verified",
    }
    summary = audit.batch_audit_summary([row, row], {run["config_id"]: profile})
    assert summary["intake"]["distinct_reports"] == 1
    assert summary["cited_notes"] == {"structurally_verified": 2, "clinical_support": "not_scored"}
    assert summary["soap_by_documentation"] == {}


def test_typed_edits_reach_workload_and_report(encounter):
    run, _, _ = encounter
    load = timeline.workload(run)
    review = next(a for a in load["actions"] if a["action"] == "finalize_note")
    assert review["note_item_changes"] == 1 and review["displayed_citations"] > 0
    priced = timeline.price(
        load, timeline.central(timeline.load_parameters(timeline.DEFAULT_PARAMETERS)), timeline=True
    )
    published = next(a for a in priced["timeline"] if a.get("action") == "finalize_note")
    assert published["displayed_citations"] == review["displayed_citations"]
    assert published["note_item_changes"] == 1
    assert review["quantities"].get("editing", 0) + review["quantities"].get("pull", 0) > 0
    assert not set(load["unclassified"]["keys"]) & {"evidence", "review_items"}
    first = run["artifacts"]["note_versions"][0]
    content = deepcopy(first["content"])
    content["items"]["Assessment"]["p1"][0]["cites"].append("F1")
    result = ed_metrics.note_edit_measures(
        {
            "scenario_design": run["scenario_design"],
            "artifacts": {"note_versions": [first], "confirmed_soa_note": {"version": 2, "content": content}},
        }
    )
    assert result == {"draft_confirmed_unchanged": False, "note_revision_count": 1}


def test_only_format_changes_or_missing_items_can_be_repaired(encounter):
    run, _, _ = encounter
    doc = next(c for c in run["calls"] if c["observation"]["action"] == "document")
    before = deepcopy(doc["response"])
    before["content"]["Assessment"]["p1"] = []
    before["content"]["Subjective"]["Chief Complaint"][0]["text"] += " "
    obs = {**doc["observation"], "schema_correction": {"previous_invalid_response": before}}
    with pytest.raises(ValueError):
        v4_responses.canonical_response(doc["observation"], before)
    assert v4_responses.canonical_response(obs, doc["response"]) == doc["response"]
    other = deepcopy(doc["response"])
    other["content"]["Subjective"]["Chief Complaint"][0]["text"] = "Different symptom."
    with pytest.raises(ValueError, match="Preserve"):
        v4_responses.canonical_response(obs, other)
