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
            if o["action"] in ("propose_medication_names", "sign_medication_names"):
                assert "Use up to six searches per request" in o["required_response"]["shape_description"]
                assert o["required_response"]["shape_description"].endswith(v4_responses.MEDICATION)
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


def test_provider_schema_uses_only_table_ids(tmp_path):
    import json

    from twinhospital.linked import vllm

    run, _, _ = run_cited(tmp_path, "brief_to_note")

    def cite_schemas(obj):
        if isinstance(obj, list):
            for child in obj:
                yield from cite_schemas(child)
        elif isinstance(obj, dict):
            if "cites" in obj.get("properties", {}):
                yield obj["properties"]["cites"]
            for child in obj.values():
                yield from cite_schemas(child)

    for c in run["calls"]:
        obs = c["observation"]
        if obs["action"] not in v4_responses.INSTRUCTIONS:
            continue
        schema = vllm.response_format([{"role": "user", "content": json.dumps(obs)}])
        assert isinstance(schema, dict) and "uniqueItems" not in json.dumps(schema)
        citations = list(cite_schemas(schema))
        assert citations and all(
            x["maxItems"] == 4 and x["items"]["enum"] == [e["id"] for e in obs["evidence"]] for x in citations
        )
        if obs["action"] == "document":
            assessment = schema["properties"]["content"]["properties"]["Assessment"]
            assert assessment["additionalProperties"] is False and assessment["required"] == ["p1", "p2"]


def test_a_format_repair_preserves_the_decision_and_clinical_fields(tmp_path):
    run, _, _ = run_cited(tmp_path)
    review = next(c for c in run["calls"] if c["observation"]["action"] == "finalize_note")
    original = review["response"]
    obs = {**review["observation"], "schema_correction": {"previous_invalid_response": original}}
    with pytest.raises(ValueError):
        v4_responses.canonical_response(obs, {"decision": "accept", "reason": original["reason"]})
    different = deepcopy(original)
    different["changes"][0]["new"]["text"] = "Another conclusion."
    with pytest.raises(ValueError):
        v4_responses.canonical_response(obs, different)


def test_original_signature_rows_are_the_only_binding_choices(tmp_path):
    from tests.support.cited_notes import CitedRole
    from tests.support.encounters import RoleActors

    class BindingRole(CitedRole):
        def respond(self, observation):
            response = super().respond(observation)
            if response.get("action") == "sign_medication_names" and not observation.get("pharmacist_return"):
                binding = observation.get("primary_binding_confirmation")
                if binding:
                    response["medications"] = [rows[-1] for rows in binding["original_signature_rows"].values()]
                else:
                    response["medications"].append(
                        {**response["medications"][0], "problem_id": "p2", "cites": ["A:p2:1"]}
                    )
            return response

    run, _, _ = run_cited(tmp_path, actors=RoleActors(BindingRole))
    version = run["artifacts"]["medication_name_versions"][0]
    assert version["medication_rationales"][0]["cites"] == ["A:p2:1"]
    assert version["medication_rationales"][0]["problem_id"] == "p2"


def test_unfinalized_revision_goes_back_to_the_physician(tmp_path):
    from tests.support.cited_notes import CitedRole
    from tests.support.encounters import RoleActors

    class ReviewAgain(CitedRole):
        def respond(self, observation):
            if observation["action"] == "finalize_note" and observation["version"] == 2:
                return {"decision": "accept", "reason": "Confirmed the saved correction."}
            response = super().respond(observation)
            if observation["action"] == "finalize_note":
                response["finalized"] = False
            return response

    run, _, _ = run_cited(tmp_path, "postvisit", actors=RoleActors(ReviewAgain))
    assert [r["decision"] for r in run["artifacts"]["note_reviews"]] == ["revise", "accept"]


@pytest.mark.parametrize("matches", [True, False])
def test_assigned_diagnosis_needs_a_recorded_assessment(tmp_path, matches):
    from tests.support.cited_notes import CitedRole
    from tests.support.encounters import RoleActors, profile_for, soap_case, soap_runner
    from tests.support.prescribing import MODELS, catalogue
    from tests.support.workflows import profiles_v3
    from twinhospital.linked.formulary_search import FormularyDirectory
    from twinhospital.linked.scenario_design import execution_checks

    directory = FormularyDirectory(catalogue())
    case = soap_case(directory)
    if not matches:
        case["ed_prescribing_target"] = {**case["ed_prescribing_target"], "code": "J44.1", "display": "Fixture target"}
    runner = soap_runner(tmp_path, setting="assigned", verify=True, directory=directory, actors=RoleActors(CitedRole))
    runner.scenario_design = emergency.DESIGN_V4
    label, conditions = next(iter(profiles_v3().items()))
    run = runner.run_case(case, run_id="fixture-assigned", **conditions)
    if matches:
        assert run["status"] == "completed", run.get("failure_reason")
        assert all(execution_checks(run, profile_for(label, conditions, run), MODELS).values())
        assert all(r["problem_id"] == "t1" for r in run["artifacts"]["approved_medication_rationales"])
    else:
        assert run["status"] == "incomplete_clinical_decision", run.get("failure_reason")
        assert not run["artifacts"].get("approved_medication_names")
        assert all("ed_prescribing_target" not in c["observation"] for c in run["calls"])
