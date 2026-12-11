"""The v4 visit, pharmacist review, provider-independent schemas and the fictional CLI."""

from copy import deepcopy

import pytest

from tests.support.cited_notes import run_cited
from tests.support.workflows import configure_v3, packed_v3_bundle
from twinhospital.handoff.run import RunConfig, preflight
from twinhospital.linked import emergency, v4_responses
from twinhospital.linked.actors import role_type
from twinhospital.linked.note_fields import validate_schema


@pytest.mark.parametrize("mode,prefix", [("manual_documentation", "F"), ("brief_to_note", "BR"), ("postvisit", "AD")])
def test_cited_visit(tmp_path, mode, prefix):
    run, _, _ = run_cited(tmp_path, mode)
    actions = {c["observation"]["action"]: c for c in run["calls"]}
    obs = actions["document"]["observation"]
    ids = [r["id"] for r in obs["evidence"]]
    assert any(i.startswith(prefix) for i in ids)
    if mode == "brief_to_note":
        assert not any(i.startswith(("F", "T", "I")) for i in ids)
    versions = run["artifacts"]["note_versions"]
    assert len(versions) == 3
    assert all(v["content"]["items"]["Assessment"]["p1"] for v in versions)
    assert "A:p1:1" not in versions[0]["content"]["text"]
    assert "A:p1:1" in versions[-1]["content"]["text"].split("\nPlan:\n")[1]
    assert actions["finalize_note"]["observation"]["review_items"][0]["evidence"]
    for c in run["calls"]:
        o = c["observation"]
        if o["action"] in v4_responses.INSTRUCTIONS:
            assert o["required_response"]["shape_description"].startswith(v4_responses.INTRO)
            assert o["evidence"] == c["evidence_ledger"]["entries"]
            validate_schema(c["response"], v4_responses.response_schema(o))
    for action in ("sign_medication_names", "review_medication_names"):
        call = actions[action]
        bad = deepcopy(call["response"])
        if action == "review_medication_names":
            bad["decision"] = "return"
        else:
            bad["medications"][0]["cites"] = ["unseen"]
        with pytest.raises(ValueError):
            v4_responses.canonical_response(call["observation"], bad)


def test_cited_design_uses_same_role_prompts():
    for role in ("doctor", "patient", "pharmacist", "preconsult_ai", "rx_ai", "scribe"):
        actor = role_type(role)
        assert actor.system_prompt(emergency.DESIGN_V4) == actor.system_prompt(emergency.DESIGN_V3)


def test_fictional_v4_configuration(tmp_path, monkeypatch):
    bundle, assets = packed_v3_bundle(tmp_path, monkeypatch)
    dest = tmp_path / "v4"
    configure_v3(monkeypatch, bundle, assets, dest, "--scenario-design", emergency.DESIGN_V4)
    cfg = RunConfig(dest / "run.local.json")
    assert cfg.scenario_design == emergency.DESIGN_V4
    spec = preflight(cfg, cfg.command(dest / "provider.local.json"), dest / "preflight.log")
    assert spec["scenario_design"] == emergency.DESIGN_V4
    assert spec["linked_acceptance"]["planned_unique_encounters"] == 27
