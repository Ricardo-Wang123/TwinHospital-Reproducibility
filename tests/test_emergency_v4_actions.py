"""The v4 visit, pharmacist review, provider-independent schemas and the fictional CLI."""

from copy import deepcopy

import pytest

from tests.support.cited_notes import CitedRole, run_cited
from tests.support.encounters import RoleActors
from tests.support.workflows import configure_v3, packed_v3_bundle
from twinhospital.handoff.run import RunConfig, preflight
from twinhospital.linked import emergency, v4_responses
from twinhospital.linked.actors import role_type
from twinhospital.linked.note_fields import validate_schema


def test_prescriber_keeps_earlier_pages_and_can_choose_after_a_cached_lookup():
    from tests.test_emergency_v3_actions import SearchExecution, query
    from twinhospital.linked import medication_names

    decision = {"action": "propose_medication_names", "medications": [{"name": "Gamma"}]}
    ex = SearchExecution(
        [query("alpha"), query("beta"), query("ALPHA"), query("alpha", offset=1), decision], emergency.DESIGN_V4
    )
    selected = medication_names.choose(ex, "rx_ai", {"action": "propose_medication_names"}, phase="fixture")  # pyright: ignore[reportArgumentType]
    after_repeat = ex.calls[3]["observation"]
    assert after_repeat["catalogue_page_feedback"]["reused"]
    assert [(p["query"], p["names"]) for p in after_repeat["catalogue_page_feedback"]["earlier_pages"]] == [
        ("beta", ["Beta"])
    ]
    final = ex.calls[-1]["observation"]
    assert final["available_medication_names"] == ["Alpha", "Beta", "Gamma"]
    assert [(p["query"], p["offset"]) for p in final["catalogue_page_feedback"]["earlier_pages"]] == [
        ("alpha", 0),
        ("beta", 0),
    ]
    assert selected == decision and len(ex.reads) == 3


@pytest.mark.parametrize("stubborn,reason", [(3, "repeated_page"), (0, "request_limit")])
def test_v4_closes_the_search_instead_of_failing(stubborn, reason):
    from tests.test_emergency_v3_actions import SearchExecution, query
    from twinhospital.linked import medication_names

    limit = medication_names.V3_FORMULARY_REQUEST_LIMIT
    searches = [query("alpha")] * stubborn if stubborn else [query(f"term{i}") for i in range(limit)] + [query("beta")]
    decision = {"action": "propose_medication_names", "medications": [{"name": "Alpha"}]}
    ex = SearchExecution(searches + [decision], emergency.DESIGN_V4)
    observation = {
        "action": "propose_medication_names",
        "allowed_response_actions": ["propose_medication_names", "search_formulary"],
        "required_response": {"shape_description": "Decide." + medication_names.SEARCH_OFFER + "\nCite."},
    }
    if not stubborn:
        observation["available_medication_names"] = ["Alpha"]
    selected = medication_names.choose(ex, "rx_ai", observation, phase="fixture")  # pyright: ignore[reportArgumentType]
    assert selected == decision
    (closed,) = (e for e in ex.events if e["event"] == "medication_name_search_closed")
    assert closed["reason"] == reason and closed["call_sequence"] == len(searches)
    assert len(ex.reads) == (1 if stubborn else limit)
    final = ex.calls[-1]["observation"]
    assert final["formulary_search_closed"] and "formulary_search" not in final
    assert final["allowed_response_actions"] == ["propose_medication_names"]
    assert final["required_response"]["shape_description"] == (
        "Decide. " + medication_names.SEARCH_CLOSED_NOTE + "\nCite."
    )
    assert final["catalogue_page_feedback"]["search_closed"] == reason
    assert "Alpha" in final["available_medication_names"]
    assert medication_names.response_errors(final, query("alpha")) == [medication_names.SEARCH_CLOSED_ERROR]
    unseen = {"action": "propose_medication_names", "medications": [{"name": "Beta"}]}
    if stubborn:
        assert medication_names.response_errors(final, unseen) == [medication_names.SEARCH_CLOSED_ERROR]


class StubbornCitedRole(CitedRole):
    """Repeats its last formulary query until the v4 search closes, then signs a returned name."""

    def respond(self, observation):
        feedback = observation.get("catalogue_page_feedback")
        if (
            observation["action"] in ("propose_medication_names", "sign_medication_names")
            and not observation.get("pharmacist_return")
            and feedback
            and "search_closed" not in feedback
        ):
            return {"action": "search_formulary", "queries": [feedback["pages"][0]["query"]], "offset": 0}
        return super().respond(observation)


def test_closed_v4_search_passes_the_trace_checks(tmp_path):
    run, _, _ = run_cited(tmp_path, actors=RoleActors(StubbornCitedRole))
    closed = [e for e in run["events"] if e["event"] == "medication_name_search_closed"]
    assert closed and all(e["reason"] == "repeated_page" for e in closed)
    after = next(
        c for c in run["calls"] if c["sequence"] > closed[0]["call_sequence"] and c["role"] == closed[0]["role"]
    )
    obs = after["observation"]
    assert obs["formulary_search_closed"] and "formulary_search" not in obs
    assert "Use up to six searches per request" not in obs["required_response"]["shape_description"]
    schema = v4_responses.response_schema(obs)
    choices = schema.get("oneOf", [schema])
    assert all(c["properties"]["action"] != {"enum": ["search_formulary"]} for c in choices)
    decision = next(c for c in choices if c["properties"]["action"] == {"enum": [obs["action"]]})
    assert decision["properties"]["medications"]["items"]["properties"]["name"] == {
        "enum": sorted(obs["available_medication_names"])
    }
    validate_schema(after["response"], schema)
    with pytest.raises(ValueError):
        validate_schema({"action": "search_formulary", "queries": ["ExampleMed"], "offset": 0}, schema)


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
    review = actions["finalize_note"]["observation"]
    evidence = {entry["id"]: entry["text"] for entry in review["evidence"]}
    assert all(item["cites"] and all(evidence[i] for i in item["cites"]) for item in review["review_items"])
    for c in run["calls"]:
        o = c["observation"]
        if o["action"] in v4_responses.INSTRUCTIONS:
            assert o["required_response"]["shape_description"].startswith(v4_responses.INTRO)
            assert o["evidence"] == c["evidence_ledger"]["entries"]
            if o["action"] in ("propose_medication_names", "sign_medication_names"):
                assert "Use up to six searches per request" in o["required_response"]["shape_description"]
                prompt = o["required_response"]["shape_description"]
                assert prompt.endswith(v4_responses.MEDICATION)
                assert "evidence_id" not in prompt and "medication_rationale_sources" not in prompt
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
    from twinhospital.linked import v4_wording

    for role in ("doctor", "patient", "preconsult_ai"):
        actor = role_type(role)
        assert actor.system_prompt(emergency.DESIGN_V4) == actor.system_prompt(emergency.DESIGN_V3)
    # Roles that act only after the diagnosis receive the declared emergency-v4 wording and nothing else.
    for role in ("pharmacist", "rx_ai", "scribe"):
        actor = role_type(role)
        v3 = actor.system_prompt(emergency.DESIGN_V3)
        assert actor.system_prompt(emergency.DESIGN_V4) == v4_wording.system(v3) != v3
    doctor = role_type("doctor")
    assert doctor.system_prompt(emergency.DESIGN_V4, action="record_diagnosis") == doctor.system_prompt(
        emergency.DESIGN_V3
    )
    for role, action in (("doctor", "document"), ("doctor", "finalize_note"), ("scribe", "document")):
        prompt = role_type(role).system_prompt(emergency.DESIGN_V4, action=action)
        assert "Existing items are kept automatically" in prompt and "return content.sections" not in prompt


def test_fictional_v4_configuration(tmp_path, monkeypatch, capsys):
    bundle, assets = packed_v3_bundle(tmp_path, monkeypatch)
    dest = tmp_path / "v4"
    configure_v3(monkeypatch, bundle, assets, dest, "--scenario-design", emergency.DESIGN_V4)
    cfg = RunConfig(dest / "run.local.json")
    assert cfg.scenario_design == emergency.DESIGN_V4
    spec = preflight(cfg, cfg.command(dest / "provider.local.json"), dest / "preflight.log")
    assert spec["scenario_design"] == emergency.DESIGN_V4
    assert spec["pharmacy_npc"] is True
    assert spec["linked_acceptance"]["planned_unique_encounters"] == 27
    disabled = tmp_path / "disabled"
    configure_v3(monkeypatch, bundle, assets, disabled, "--scenario-design", emergency.DESIGN_V4, "--no-pharmacy-npc")
    cfg = RunConfig(disabled / "run.local.json")
    assert cfg.fields["pharmacy_npc"] is False
    assert (
        preflight(cfg, cfg.command(disabled / "provider.local.json"), disabled / "preflight.log")["pharmacy_npc"]
        is False
    )
    with pytest.raises(SystemExit):
        configure_v3(monkeypatch, bundle, assets, tmp_path / "invalid", "--no-pharmacy-npc")
    assert "requires emergency-v4" in capsys.readouterr().err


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
        citations = [schema["$defs"]["cites"] if "$ref" in s else s for s in cite_schemas(schema)]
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


def test_coding_confirmation_keeps_the_released_objective_record():
    from unittest.mock import Mock

    from twinhospital.linked import soap_visit_v4
    from twinhospital.linked.clinical import _Execution

    execution = Mock(
        spec=_Execution, ed_results={"presentation": {"tables": []}}, current_measurement_panel={"records": []}
    )
    obs = {"action": "resolve_diagnosis_coding"}
    assert soap_visit_v4.prepare_call(execution, obs, "doctor") is None
    assert obs["ed_results"] == execution.ed_results
    assert obs["current_encounter_measurements"] == execution.current_measurement_panel
    assert obs["ed_results"] is not execution.ed_results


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
    runner = soap_runner(
        tmp_path,
        setting="assigned",
        verify=True,
        directory=directory,
        actors=RoleActors(CitedRole),
        design=emergency.DESIGN_V4,
    )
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


def test_opening_followup_is_already_answered(tmp_path):
    class RepeatFollowup(CitedRole):
        def respond(self, observation):
            if observation["action"] == "interview":
                return {
                    "action": "ask",
                    "question": "Could you describe the symptom?",
                    "recipient": "patient",
                    "question_purpose": "diagnostic",
                }
            return super().respond(observation)

    run, _, _ = run_cited(tmp_path, actors=RoleActors(RepeatFollowup))
    asked = [c for c in run["calls"] if c["observation"].get("question") == "Could you describe the symptom?"]
    assert len(asked) == 1
    last = next(c for c in run["calls"] if c["observation"]["action"] == "interview")
    end = next(e for e in run["events"] if e["event"] == "interview_ended")
    assert end["reason"] == "no_new_information" and end["physician_call"] == last["sequence"]


@pytest.mark.parametrize("mode", ["question", "reaction"])
def test_mixed_allergy_reply_keeps_uncertainty_and_other_facts(mode):
    from twinhospital.linked.intake import patient_answer

    facts = [
        {"fact_id": "s", "topic": "symptom", "value": "I feel dizzy."},
        {"fact_id": "a", "topic": "allergy_history", "value": "I react to latex."},
    ]
    obs = {
        "scenario_design": emergency.DESIGN_V4,
        "allergy_dialogue": mode,
        "question": "What reactions do you get, and when did the dizziness begin?",
        "patient_memory": {"patient_facts": facts},
    }
    reply = patient_answer(obs, {"expressed_fact_ids": ["s"], "unanswered": True})
    assert reply["expressed_fact_ids"] == ["s", "a"] and reply["unanswered"]
    assert reply["text"].endswith("I don't know.")


def test_released_home_medication_reaches_patient_and_ledger(tmp_path, monkeypatch):
    from tests.support import workflows
    from tests.support.encounters import soap_case
    from twinhospital.linked.patient_medications import HOME_MEDICATION

    def medication_case(directory):
        case = soap_case(directory)
        case["his_initial"]["ed_workup"].append(
            {
                "kind": "home_medication_history",
                "display": "Fixture daily medicine",
                "source_kind": "ed.medrecon",
                "source_ref": "src_" + "9" * 24,
                "time": {"recorded_offset_hours": 0.1},
            }
        )
        return case

    class Recall(CitedRole):
        def respond(self, observation):
            if observation["action"] == "answer":
                meds = [
                    f["fact_id"]
                    for f in observation["patient_memory"]["patient_facts"]
                    if f["topic"] == HOME_MEDICATION
                ]
                if meds:
                    return {"action": "answer", "expressed_fact_ids": meds, "unanswered": False}
            return super().respond(observation)

    monkeypatch.setattr(workflows, "soap_case", medication_case)
    run, _, _ = run_cited(tmp_path, actors=RoleActors(Recall))
    answers = [c for c in run["calls"] if c["role"] == "patient"]
    intake = next(c for c in answers if c["phase"] == "preconsult_collection")
    assert all(f["topic"] != HOME_MEDICATION for f in intake["observation"]["patient_memory"]["patient_facts"])
    call = next(c for c in answers if c["phase"] == "consultation")
    med = next(f for f in call["response"]["source_facts"] if f["topic"] == HOME_MEDICATION)
    doc = next(c for c in run["calls"] if c["observation"]["action"] == "document")
    assert any(doc["evidence_ledger"]["keys"].get(e["id"]) == med["fact_id"] for e in doc["observation"]["evidence"])


def test_review_restores_an_omitted_brief_item_and_skips_noop_writes(tmp_path):
    class BriefReview(CitedRole):
        def respond(self, observation):
            if observation["action"] == "finalize_note":
                rounds = len(observation["previous_review_index"])
                return {
                    "decision": "revise",
                    "reason": "Include the dictated symptom once.",
                    "finalized": rounds >= 2,
                    "changes": [
                        {
                            "action": "add",
                            "heading": "History of Present Illness",
                            "new": {"kind": "finding", "text": "Dizziness.", "cites": ["BR2"]},
                        }
                    ],
                }
            response = super().respond(observation)
            if observation["action"] == "write_brief":
                items = response["content"]["items"]
                items.append({"text": "Dizziness.", "cites": items[0]["cites"]})
            return response

    run, _, _ = run_cited(tmp_path, "brief_to_note", actors=RoleActors(BriefReview))
    reviews = run["artifacts"]["note_reviews"]
    assert [(r["reviewed_version"], r["revision_saved"], r["finalized"]) for r in reviews] == [
        (1, True, False),
        (2, False, False),
        (2, False, True),
    ]
    assert run["artifacts"]["confirmed_soa_note"]["version"] == 2
