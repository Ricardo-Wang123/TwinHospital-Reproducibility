"""A fictional note item that reaches the decoding limit, and a physician revision that changes nothing."""

import re

import pytest

from tests.support.cited_notes import CitedRole, run_cited
from tests.support.encounters import RoleActors
from tests.test_emergency_v4_fields import PROBLEMS, draft
from twinhospital.handoff import timeline
from twinhospital.linked import batch_recovery, note_fields, v4_responses

CAP = note_fields.LIMITS["characters_per_item"]
SHORT = "The fictional cough improved after rest."


def review():
    return {
        "action": "finalize_note",
        "recorded_problems": PROBLEMS,
        "evidence": [{"id": "F1"}],
        "content": note_fields.note_content(draft(), PROBLEMS, ["F1"]),
    }


def revise(text, reason="Complete the assessment."):
    return {
        "decision": "revise",
        "reason": reason,
        "finalized": True,
        "changes": [{"action": "replace", "item": "A:p1:1", "new": {"text": text, "cites": ["F1"]}}],
    }


def test_a_cut_off_edit_is_returned_and_its_repair_may_only_shorten_that_field():
    obs = review()
    # Constrained decoding closes a string at the limit, so a field of that length was cut off.
    with pytest.raises(ValueError, match=r"changes\.0\.new\.text reached the 400-character item limit"):
        v4_responses.canonical_response(obs, revise("a" * CAP))
    assert v4_responses.canonical_response(obs, revise("a" * (CAP - 1))) == revise("a" * (CAP - 1))
    repair = {**obs, "schema_correction": {"previous_invalid_response": revise("a" * CAP)}}
    assert v4_responses.canonical_response(repair, revise(SHORT)) == revise(SHORT)
    with pytest.raises(ValueError, match="reached the 400-character"):
        v4_responses.canonical_response(repair, revise("b" * CAP))
    with pytest.raises(ValueError, match="Preserve"):
        v4_responses.canonical_response(repair, revise(SHORT, reason="Another reason."))
    # A field below the limit keeps the ordinary rule: a format repair cannot reword it.
    below = {**obs, "schema_correction": {"previous_invalid_response": revise("a" * (CAP - 1))}}
    with pytest.raises(ValueError, match="Preserve"):
        v4_responses.canonical_response(below, revise(SHORT))


@pytest.mark.parametrize("action", ["document", "write_brief", "dictate_addendum"])
def test_drafts_and_dictations_name_the_cut_off_field(action):
    obs = {"action": action, "recorded_problems": PROBLEMS, "evidence": [{"id": "F1"}]}
    if action == "document":
        content = draft()
        content["Subjective"]["History of Present Illness"] = [{"kind": "finding", "text": "a" * CAP, "cites": ["F1"]}]
        response, field = (
            {"action": "draft", "content": content},
            "content.Subjective.History of Present Illness.0.text",
        )
    else:
        reply = {"write_brief": "clinical_brief", "dictate_addendum": "clinical_addendum"}[action]
        response = {"action": reply, "content": {"items": [{"text": "a" * CAP, "cites": ["F1"]}]}}
        field = "content.items.0.text"
    with pytest.raises(ValueError, match=re.escape(field) + " reached"):
        v4_responses.canonical_response(obs, response)


class RepeatedEditRole(CitedRole):
    """Returns the displayed Assessment item unchanged, then accepts once told nothing was saved."""

    def respond(self, observation):
        if observation["action"] != "finalize_note":
            return super().respond(observation)
        if "previous_revision_unchanged" in observation:
            return {"decision": "accept", "reason": "The current version is complete."}
        item = observation["content"]["items"]["Assessment"]["p1"][0]
        return {
            "decision": "revise",
            "reason": "Restate the assessment.",
            "finalized": False,
            "changes": [{"action": "replace", "item": item["id"], "new": {k: v for k, v in item.items() if k != "id"}}],
        }


def test_an_unchanged_revision_is_reported_in_the_next_review(tmp_path):
    run, _, _ = run_cited(tmp_path, actors=RoleActors(RepeatedEditRole))
    reviews = [c for c in run["calls"] if c["observation"]["action"] == "finalize_note"]
    assert len(reviews) == 2 and "previous_revision_unchanged" not in reviews[0]["observation"]
    assert reviews[1]["observation"]["previous_revision_unchanged"] == {
        "version": 1,
        "instruction": v4_responses.UNCHANGED_REVISION,
    }
    assert [r["revision_saved"] for r in run["artifacts"]["note_reviews"]] == [False, False]
    assert [r["reviewed_version"] for r in run["artifacts"]["note_reviews"]] == [1, 1]
    versions = run["artifacts"]["note_versions"]
    assert [(v["version"], v["author_role"], v["reason"]) for v in versions] == [
        (1, "doctor", "initial_draft"),
        (2, "system", "plan_from_approved_order_and_disposition"),
    ]
    assert "previous_revision_unchanged" in timeline.PROTOCOL_KEYS


def test_the_amendment_covers_the_result_field_files_and_reruns_nothing_else():
    rule = batch_recovery.AMENDMENTS[batch_recovery.NOTE_CUTOFF]
    assert set(batch_recovery.RESULT_FILES) < set(rule["files"])
    assert {"soap_visit.py", "v4_responses.py", "src/twinhospital/handoff/timeline.py"} <= set(rule["files"])
    assert rule["attempt_affected"] is None and rule["preconsult_workflows"] is None
