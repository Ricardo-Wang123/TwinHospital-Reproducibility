"""Fictional v3 fixtures for action-specific bounds, explicit signatures, and formulary pagination."""

import json
from copy import deepcopy
from types import SimpleNamespace
from typing import Any, cast

import pytest
import requests
from jsonschema import Draft202012Validator, ValidationError, validate

from twinhospital.linked import clinical, medication_names, response_contracts, soap_visit, vllm
from twinhospital.linked.scenario_design import EMERGENCY_V3
from twinhospital.linked.technical_attempts import TechnicalWorkflowFailure


def note():
    return {
        "sections": {
            "Subjective": {h: ["fixture"] for h in soap_visit.SUBJECTIVE},
            "Objective": {h: ["fixture"] for h in soap_visit.OBJECTIVE},
            "Assessment": "fictional assessment",
        },
        "source_sequences": [],
    }


def observation(action, design):
    return {
        "action": action,
        "scenario_design": design,
        "soa_note_template": True,
        "allowed_source_scope": {"source_sequences": list(range(150))},
    }


def messages(obs):
    return [{"role": "user", "content": json.dumps(obs)}]


@pytest.mark.parametrize("action", ["document", "finalize_note", "review_medication_names"])
def test_wire_schemas_bound_only_v3_actions_without_changing_token_budget(monkeypatch, action):
    captured = []

    def capture(self, url, *, json, **kwargs):
        captured.append(json)
        return SimpleNamespace(status_code=503)

    monkeypatch.setattr(requests.Session, "post", capture)
    endpoint = "http://127.0.0.1:8123/v1"
    client = vllm.VLLMChat(endpoint, {"fake": {"context_window_tokens": 65536}})
    body = {
        "model": "fake",
        "stream": False,
        "max_tokens": 16384,
        "temperature": 0,
        "messages": messages(observation(action, EMERGENCY_V3)),
    }
    client.post(endpoint + "/chat/completions", json=body)
    assert captured[-1]["max_tokens"] == 16384
    schema = captured[-1]["response_format"]["json_schema"]["schema"]
    if action == "document":
        good = {"action": "draft_note", "content": note()}
        good["action"] = schema["properties"]["action"]["enum"][0]
        bad = deepcopy(good)
        bad["content"]["sections"]["Objective"]["Results"] *= 13
    elif action == "finalize_note":
        good = {"decision": "accept", "reason": "checked"}
        bad = {**good, "reason": "a" * 601}
    else:
        good = {"action": action, "decision": "return", "reason": "review concern"}
        bad = {**good, "reason": "a" * 601}
    validate(good, schema)
    with pytest.raises(ValidationError):
        validate(bad, schema)
    assert response_contracts.v3_output_errors(observation(action, EMERGENCY_V3), bad)


def test_total_and_references_are_bounded_without_truncating_the_response():
    obs = observation("document", EMERGENCY_V3)
    response = {"content": note()}
    for block in ["Subjective", "Objective"]:
        for heading in response["content"]["sections"][block]:
            response["content"]["sections"][block][heading] = ["x" * 390] * 4
    original = deepcopy(response)
    assert "combined" in response_contracts.v3_output_errors(obs, response)[0] and response == original
    response = {"content": note()}
    response["content"]["source_sequences"] = list(range(129))
    assert "source" in response_contracts.v3_output_errors(obs, response)[0]
    assert response_contracts.v3_output_limits(observation("write_brief", EMERGENCY_V3)) is None


class SearchExecution:
    def __init__(self, actions, design=EMERGENCY_V3):
        self.design = design
        self.runner = SimpleNamespace(scenario_design=design)
        self.ed_prescribing_replies = {}
        self.medication_directory = SimpleNamespace(
            orderable_names={"Alpha", "Beta", "Gamma"}, search_names=self.search
        )
        self.actions = iter(actions)
        self.reads, self.calls, self.events = [], [], []

    def clinical_context(self):
        return {}

    def available_history_sections(self, role):
        return []

    def role_response(self, role, obs, **kwargs):
        self.calls.append({"sequence": len(self.calls) + 1, "observation": deepcopy(obs)})
        return next(self.actions)

    def event(self, name, **fields):
        self.events.append({"event": name, **fields})

    def search(self, q, offset):
        self.reads.append((q, offset))
        items = {"alpha": ["Alpha", "Gamma"], "beta": ["Beta"]}.get(q.strip().casefold(), [])
        return {"query": q, "offset": offset, "page_size": 1, "total": len(items), "names": items[offset : offset + 1]}


def query(*qs, offset=0):
    return {"action": "search_formulary", "queries": list(qs), "offset": offset}


@pytest.mark.parametrize("role,action", [("doctor", "sign_medication_names"), ("rx_ai", "propose_medication_names")])
@pytest.mark.parametrize("route", ["choose_visible", "next_page", "new_query"])
def test_cached_page_enables_explicit_choices_without_another_identical_lookup(role, action, route):
    selected = {"choose_visible": "Alpha", "next_page": "Gamma", "new_query": "Beta"}[route]
    extra = {"choose_visible": [], "next_page": [query("alpha", offset=1)], "new_query": [query("beta")]}[route]
    decision = {"action": action, "medication_names": [selected], "reason": "fixture choice"}
    ex = SearchExecution([query("alpha", "absent"), query(" ABSENT ", "ALPHA"), *extra, decision])
    # The fixture implements the prescribing operations exercised here.
    result = medication_names.choose(ex, role, {"action": action}, phase="fixture")  # pyright: ignore[reportArgumentType]
    assert result == decision and len(ex.reads) == 2 + len(extra)
    (reuse,) = (e for e in ex.events if e["event"] == "medication_name_search_reused")
    assert reuse["role"] == role and reuse["call_sequence"] == 2 and reuse["available_count"] == 1
    feedback = ex.calls[2]["observation"]["catalogue_page_feedback"]
    pages = {p["query"]: p for p in feedback["pages"]}
    assert pages["alpha"]["next_offset"] == 1 and pages["absent"]["next_offset"] is None
    assert pages["absent"]["total"] == pages["absent"]["returned_count"] == 0
    assert ex.calls[2]["observation"]["available_medication_names"] == ["Alpha"]
    assert selected in ex.calls[-1]["observation"]["available_medication_names"]


@pytest.mark.parametrize("design,reads,reuse", [(EMERGENCY_V3, 1, 2)])
def test_stubborn_query_fails_without_fabricating_a_decision(design, reads, reuse):
    ex = SearchExecution([query("absent")] * 3, design)
    with pytest.raises(TechnicalWorkflowFailure) as error:
        # The fixture implements the prescribing operations exercised here.
        medication_names.choose(ex, "rx_ai", {"action": "propose_medication_names"}, phase="fixture")  # pyright: ignore[reportArgumentType]
    assert error.value.reason_code == "repeated_formulary_lookup"
    assert len(ex.reads) == reads and len(ex.calls) == 3
    assert sum(e["event"] == "medication_name_search_reused" for e in ex.events) == reuse


def test_distinct_searches_have_a_finite_budget():
    ex = SearchExecution([query(f"unknown{i}") for i in range(medication_names.V3_FORMULARY_REQUEST_LIMIT + 1)])
    with pytest.raises(clinical.WorkflowFailure, match="limit"):
        # The fixture implements the prescribing operations exercised here.
        medication_names.choose(ex, "rx_ai", {"action": "propose_medication_names"}, phase="fixture")  # pyright: ignore[reportArgumentType]
    assert len(ex.reads) == 12 and ex.events[-1]["event"] == "medication_name_search_limit_reached"


def test_binding_repair_requires_an_explicit_original_row_and_preserves_other_medicines():
    obs = {
        "scenario_design": EMERGENCY_V3,
        "action": "sign_medication_names",
        "allowed_problem_ids": ["p1", "p2", "p3"],
        "available_medication_names": ["Alpha", "Beta"],
        "medication_rationale_sources": {"E1": {}, "E2": {}},
    }
    rows = [
        {"name": "Alpha", "problem_id": "p1", "evidence_id": "E1", "reason": "first indication"},
        {"name": "Alpha", "problem_id": "p2", "evidence_id": "E2", "reason": "second indication"},
        {"name": "Beta", "problem_id": "p3", "evidence_id": "E1", "reason": "third indication"},
    ]
    original = {
        "action": obs["action"],
        "medications": rows,
        "reason": "fixture",
        "disposition": {"code": "admit", "reason": "fixture"},
    }
    assert medication_names.response_errors(obs, original) == []  # proposal pending independent confirmation
    patch = medication_names.v3_binding_correction(obs, original)
    assert cast(dict[str, Any], patch)["candidate_problem_ids"] == {"Alpha": ["p1", "p2"]}
    assert cast(dict[str, Any], patch)["preserve_problem_ids"] == {"Beta": "p3"}
    prompted = {**obs, "primary_binding_confirmation": patch}
    schema = cast(dict[str, Any], vllm.response_format(messages(prompted)))
    for chosen in rows[:2]:
        explicit = {**original, "medications": [chosen, rows[2]]}
        validate(explicit, schema)
        assert clinical._response_shape_errors("doctor", prompted, explicit) == []
    for wrong in (
        [{**rows[0], "problem_id": "p3"}, rows[2]],
        [rows[0], {**rows[2], "evidence_id": "E2"}],
        [rows[0], rows[1]],
        [rows[0]],
    ):
        assert clinical._response_shape_errors("doctor", prompted, {**original, "medications": wrong})
    assert response_contracts.v3_output_errors(prompted, query("alpha"))


@pytest.mark.parametrize("confirm", [True, False])
def test_v3_visit_requires_the_same_physician_to_resolve_cross_problem_signature(tmp_path, monkeypatch, confirm):
    from test_medication_names import MODELS, catalogue
    from test_soap_visit import SoapRole, diagonal, soap_case, soap_runner
    from twinhospital.linked.formulary_search import FormularyDirectory
    from twinhospital.linked.linked_acceptance import linked_profiles

    directory = FormularyDirectory(catalogue())
    profiles, _ = linked_profiles(MODELS["tool_models"], factorial=True, scenario_design=EMERGENCY_V3)
    _, conditions = diagonal(profiles, 1)
    normal = SoapRole.respond

    def respond(self, obs):
        if obs["action"] == "review_medication_names":
            return {"action": obs["action"], "decision": "approve", "reason": "fixture check complete"}
        if obs["action"] == "sign_medication_names" and "EXAMPLEMED" not in obs["available_medication_names"]:
            return query("EXAMPLEMED")
        result = normal(self, obs)
        if obs["action"] != "sign_medication_names" or result.get("action") != obs["action"]:
            return result
        if patch := obs.get("primary_binding_confirmation", {}).get("original_signature_rows"):
            opts = next(iter(patch.values()))
            return {**result, "medications": [deepcopy(opts[1])] if confirm else deepcopy(opts)}
        initial = {**result["medications"][0], "name": "EXAMPLEMED"}
        return {
            **result,
            "medications": [
                initial,
                {**initial, "problem_id": obs["allowed_problem_ids"][1], "reason": "second fictional indication"},
            ],
        }

    monkeypatch.setattr(SoapRole, "respond", respond)
    runner = soap_runner(tmp_path, directory=directory)
    runner.scenario_design = EMERGENCY_V3
    run = runner.run_case(soap_case(directory), run_id="v3:binding", **conditions)
    (requested,) = [e for e in run["events"] if e["event"] == "medication_primary_binding_requested"]
    assert requested["role"] == "doctor" and list(requested["conflicts"].values()) == [["p1", "p2"]]
    attempts = [c for c in run["calls"] if c["observation"].get("primary_binding_confirmation")]
    assert len(attempts) == 1 and attempts[0]["role"] == "doctor"
    assert "schema_correction" not in attempts[0]["observation"]
    assert attempts[0]["phase"] == requested["phase"] + "_primary_binding_confirmation"
    signed = [e for e in run["events"] if e["event"] == "medication_names_signed"]
    writes = [
        e for e in run["events"] if e["event"] == "business_request_intent" and e.get("operation") == "order.save"
    ]
    if confirm:
        assert run["status"] == "completed", run.get("failure_reason")
        assert len(signed) == len(writes) == 1
        assert signed[0]["physician_call"] == attempts[0]["sequence"]
        assert signed[0]["medication_rationales"][0]["problem_id"] == "p2"
        assert soap_visit.verified_closure(run) == run["artifacts"]["ed_closure"]
    else:
        assert run["status"] == "failed" and not signed and not writes


@pytest.mark.parametrize("ids", [[], ["first", "second"]])
def test_patient_responds_with_only_released_facts_or_unknown(ids):
    observation = {
        "action": "answer",
        "scenario_design": EMERGENCY_V3,
        "patient_memory": {"patient_facts": [{"fact_id": i} for i in ids]},
    }
    messages = [{"role": "user", "content": json.dumps(observation)}]
    schema = Draft202012Validator(cast(dict[str, Any], vllm.response_format(messages)))

    def answer(selected, unknown):
        return {"action": "answer", "expressed_fact_ids": selected, "unanswered": unknown}

    assert schema.is_valid(answer([], True))
    assert not schema.is_valid(answer(["absent"], False))
    if ids:
        assert schema.is_valid(answer(ids, False)) and schema.is_valid(answer([ids[1]], True))
        assert not schema.is_valid(answer([ids[0], ids[0]], False))
    else:
        assert not schema.is_valid(answer([], False))


def test_medication_history_and_catalogue_have_distinct_v3_actions():
    observation = {
        "action": "sign_medication_names",
        "scenario_design": EMERGENCY_V3,
        "available_medication_names": ["ExampleMed"],
        "allowed_problem_ids": ["p1"],
        "medication_rationale_sources": {"fact": "Fixture evidence"},
        "available_chart_sections": ["historical_orders"],
    }
    schema = Draft202012Validator(cast(dict[str, Any], vllm.response_format(messages(observation))))
    lookup = {"action": "read_history", "section": "formulary", "term": "ExampleMed", "offset": 0, "limit": 5}
    assert not schema.is_valid(lookup)
    assert schema.is_valid({**lookup, "section": "historical_orders"})
    assert not schema.is_valid({**lookup, "section": "ed_closing_reports"})
    assert schema.is_valid({"action": "search_formulary", "queries": ["examplemed"], "offset": 0})
