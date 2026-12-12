"""Fictional v4 result rows and the separation of primary recovery from technical repeats."""

from copy import deepcopy

import pytest

from tests.support.batches import PAIRS, specification, write
from tests.test_emergency_v4_fields import PROBLEMS, draft
from twinhospital.linked import batch_recovery as recovery
from twinhospital.linked import note_fields, run_batch, v4_responses
from twinhospital.tools import batch_chains


def response(size):
    content = draft()
    content["Objective"]["Results"] = [
        {"test": "Fictional assay", "value": "a" * size, "unit": "", "finding": "reported", "cites": ["F1"]}
    ]
    return {"action": "draft", "content": content}


@pytest.mark.parametrize("size", [374, 375, 376, 400])
def test_result_join_keeps_every_character_and_citation(size):
    obs = {"action": "document", "recorded_problems": PROBLEMS, "evidence": [{"id": "F1"}]}
    original = response(size)
    text = f"Fictional assay {'a' * size} reported"
    assert len(text) == 25 + size
    assert v4_responses.canonical_response(obs, original) == original
    saved = note_fields.note_content(original["content"], PROBLEMS, ["F1"])
    assert text in saved["text"]
    row = saved["items"]["Objective"]["Results"][0]
    assert row["cites"] == ["F1"] and row["value"] == "a" * size
    change = {"action": "replace", "item": row["id"], "new": original["content"]["Objective"]["Results"][0]}
    assert note_fields.apply_changes(saved, [change], PROBLEMS, ["F1"]) == saved


def test_result_field_and_global_limits_remain_enforced():
    with pytest.raises(ValueError, match="maxLength"):
        note_fields.note_content(response(401)["content"], PROBLEMS, ["F1"])
    raw = response(400)["content"]
    with pytest.raises(ValueError, match="enum"):
        note_fields.note_content(raw, PROBLEMS, ["F2"])
    raw["Objective"]["Results"] *= 30
    with pytest.raises(ValueError, match="combined"):
        note_fields.note_content(raw, PROBLEMS, ["F1"])
    raw = draft()
    raw["Objective"]["Physical Examination"] = [
        {"system": "CV", "status": "normal", "finding": "b" * 400, "cites": ["F1"]}
    ]
    with pytest.raises(ValueError, match="note item exceeds"):
        note_fields.note_content(raw, PROBLEMS, ["F1"])


def test_amendment_separates_terminal_overflow_only(tmp_path, monkeypatch):
    spec = specification()
    spec["scenario_design"] = "emergency-v4"
    spec["code_hashes"] = dict.fromkeys(recovery.RESULT_FILES, "a" * 64)
    spec["execution_policy"]["technical_attempt_recovery"] = {"maximum_fresh_retries_per_assignment": 1}
    monkeypatch.setattr(run_batch, "code_fingerprint", lambda: dict.fromkeys(recovery.RESULT_FILES, "b" * 64))
    error = {
        "status": "failed",
        "technical_failure_code": "model_output_contract_invalid",
        "result_path": "overflow.json",
        "attempt_number": 2,
    }
    call = {
        "status": "invalid_schema",
        "observation": {"action": "document", "recorded_problems": PROBLEMS},
        "response": response(400),
        "response_schema_errors": ["The note item exceeds the character limit."],
    }
    write(tmp_path / "overflow.json", {"scenario_design": "emergency-v4", "status": "failed", "calls": [call]})
    other = deepcopy(call)
    other["response"] = response(40)
    write(tmp_path / "other.json", {"scenario_design": "emergency-v4", "status": "failed", "calls": [other]})
    write(tmp_path / "specification.json", spec)
    cases = [
        {
            "case_id": "fixture-a",
            "attempts": {"P1": {"status": "completed"}, "P2": error},
            "prior_attempts": {"P1": [{**error, "attempt_number": 1}]},
        },
        {
            "case_id": "fixture-b",
            "attempts": {"P1": {**error, "result_path": "other.json"}, "P2": {**error, "attempt_number": 1}},
        },
    ]
    write(tmp_path / "batch_summary.json", {"cases": cases})
    main = recovery.build_plan(tmp_path, recovery.RESULT_FIELDS)
    supplement = recovery.build_plan(tmp_path, recovery.RESULT_SUPPLEMENT)
    assert main["assignments"] == recovery.preview_assignments(tmp_path)
    assert [(r["case_id"], r["profile"]) for r in main["assignments"]] == [PAIRS[3]]
    assert [(r["case_id"], r["profile"]) for r in supplement["assignments"]] == [PAIRS[1]]
    assert supplement["supplement_only"] and supplement["excluded_unfinished"] == 1
    with pytest.raises(ValueError, match="Supplemental"):
        recovery.merge_rows({}, {}, supplement, "extra")


def test_unpinned_release_cannot_run_recovery(tmp_path):
    chain = batch_chains.Chains("fictional", tmp_path, echo=False)
    write(chain.dir / "plan.json", {"release_root": str(tmp_path / "registered")})
    write(chain.dir / "state.json", {"study_amendments": {}})
    with pytest.raises(ValueError, match="pinned amendment"):
        chain.load_plan(executing=True, recovery=True)
    with pytest.raises(ValueError, match="prepared release"):
        chain.load_plan(executing=True)
