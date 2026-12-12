"""Exercise the cited visit from a fictional patient reply through reporting."""

from copy import deepcopy

import pytest

from tests.support.cited_notes import CitedRole, run_cited
from tests.support.encounters import RoleActors
from twinhospital.handoff import ed_metrics, timeline
from twinhospital.linked import document_fact_verification as audit
from twinhospital.linked import v4_field_audit, v4_responses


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
    assert summary["cited_field_review"] == {
        "policy": v4_field_audit.POLICY,
        "notes_reviewed": 2,
        "notes_flagged": 0,
        "measurement_items": 2,
        "flag_counts": {},
    }
    assert summary["soap_by_documentation"] == {}


@pytest.mark.parametrize(
    "change,code",
    [
        ("number", "measurement_value_review"),
        ("unit", "measurement_unit_review"),
        ("label", "measurement_label_review"),
        ("omitted", "empty_vital_signs"),
        ("unrelated", "no_direct_measurement_source"),
        ("denial", "polarity_review"),
    ],
)
def test_visible_citations_do_not_guarantee_faithful_fields(tmp_path, change, code):
    class ChangedField(CitedRole):
        def respond(self, observation):
            reply = super().respond(observation)
            if observation["action"] == "document":
                content = reply["content"]
                vitals = content["Objective"]["Vital Signs"]
                if change == "omitted":
                    vitals.clear()
                elif change == "denial":
                    content["Subjective"]["History of Present Illness"] = [
                        {"kind": "denial", "text": "The patient reports a cough.", "cites": ["F1"]}
                    ]
                else:
                    vitals[0].update(
                        {
                            "number": {"value": "140"},
                            "unit": {"unit": "mmol/L"},
                            "label": {"name": "Temperature"},
                            "unrelated": {"cites": ["F1"]},
                        }[change]
                    )
            return reply

    run, _, _ = run_cited(tmp_path, actors=RoleActors(ChangedField))
    audits = audit.verified_audits(run, policy=audit.POLICY, assisted=True)
    assert audits["cited_note_verification"]["clinical_support"] == "not_scored"
    review = audits["cited_field_review"]
    assert [f["code"] for f in review["flags"]] == [code]
    assert v4_field_audit.summary([review])["flag_counts"] == {code: 1}


def test_result_matches_one_cited_record_and_numeric_formatting_is_ignored(encounter):
    run = deepcopy(encounter[0])
    items = run["artifacts"]["attested_note"]["content"]["items"]
    items["Objective"]["Vital Signs"][0]["value"] = "104.00"
    items["Subjective"]["History of Present Illness"] = [
        {"id": "S2", "text": "The patient reports no cough.", "kind": "denial"}
    ]
    result = {"id": "O2", "test": "Lactate", "value": "1", "unit": "mmol/L", "finding": "", "cites": ["R1", "R3"]}
    items["Objective"]["Results"] = [result]
    assert v4_field_audit.review(run)["flags"] == []
    result["value"] = "104"
    assert v4_field_audit.review(run)["flags"] == [{"item_id": "O2", "code": "measurement_value_review"}]
    result["value"] = ""
    assert v4_field_audit.review(run)["flags"] == [{"item_id": "O2", "code": "empty_result"}]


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
