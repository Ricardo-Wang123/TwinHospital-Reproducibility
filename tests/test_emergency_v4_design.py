"""All 27 v4 encounters and their role prompts, pinned using the v3 sweep's digest and marker rules."""

import json
import os
from pathlib import Path
from typing import Any

import pytest

from tests.support.cited_notes import CitedRole
from tests.support.encounters import RoleActors
from tests.support.prescribing import MODELS
from tests.support.workflows import profiles_v3, run_profile
from tests.test_emergency_v3_design import golden_parts, stable, stable_sha256, workflow_params
from twinhospital.linked import emergency, v4_checks, v4_responses
from twinhospital.linked.actors import role_type
from twinhospital.linked.linked_acceptance import linked_profiles
from twinhospital.linked.native_pharmacy import OPERATORS

GOLDEN = Path(__file__).parent / "fixtures" / "emergency_v4_golden.json"


def check_golden(name, actual, clinical=None):
    data: dict[str, Any] = json.loads(GOLDEN.read_text(encoding="utf-8")) if GOLDEN.exists() else {"digests": {}}
    previous = data["digests"][name]
    if clinical is not None:
        # A recording must still reproduce the recorded clinical encounter after projecting away pharmacy work,
        # unless TH_WRITE_CLINICAL=1 declares an intended change to the clinical encounter or its model inputs.
        if os.environ.get("TH_WRITE_CLINICAL") != "1":
            assert clinical == previous.get("clinical", previous), name
        actual = {**actual, "clinical": clinical}
    elif os.environ.get("TH_WRITE_CLINICAL") != "1":
        assert actual == previous, name
    if os.environ.get("TH_WRITE_GOLDEN") == "1":
        data["note"] = (
            "SHA-256 digests of the emergency-v4 encounters on the fictional ED case and of the role "
            "prompts, after removing clocks, durations and timestamps (tests/test_emergency_v4_design.py)."
        )
        data["digests"][name] = actual
        GOLDEN.write_text(json.dumps(data, indent=1, sort_keys=True) + "\n", encoding="utf-8", newline="\n")
    else:
        assert actual == data["digests"][name], name


@pytest.mark.parametrize("label,conditions", list(workflow_params()))
def test_all_cited_encounters(tmp_path, label, conditions):
    run, _, _ = run_profile(tmp_path, label, conditions, RoleActors(CitedRole), scenario_design=emergency.DESIGN_V4)
    assert all(v4_checks.execution_checks(run).values())
    proposal = None
    for call in run["calls"]:
        obs = call["observation"]
        if "prescribing_record" in obs:
            assert obs["consultation"] and "consultation" not in obs["clinical_context"]
            if proposal is not None:
                assert obs["physician_initial_reason"] == proposal["reason"]
        if call["role"] == "doctor" and call["response"].get("action") == "propose_medication_names":
            proposal = call["response"]
    assert run["fulfilment"]["status"] == "completed", run["fulfilment"]
    clinical = dict(run)
    del clinical["fulfilment"]
    (closed,) = (i for i, e in enumerate(run["events"]) if e["event"] == "ed_encounter_closed")
    clinical["events"] = []
    for i, event in enumerate(run["events"]):
        if event.get("operation") in OPERATORS:
            assert i > closed and event["event"] in {
                "business_request_intent",
                "business_request_outcome",
                "business_operation",
            }
        else:
            clinical["events"].append({**event, "sequence": len(clinical["events"]) + 1})
    check_golden(label, golden_parts(run), golden_parts(clinical))


def test_cited_profiles_and_prompts():
    assert (
        linked_profiles(MODELS["tool_models"], factorial=True, scenario_design=emergency.DESIGN_V4)[0] == profiles_v3()
    )
    prompts = {
        role: role_type(role).system_prompt(emergency.DESIGN_V4)
        for role in ("patient", "doctor", "pharmacist", "preconsult_ai", "rx_ai", "scribe")
    }
    for role, action in (("doctor", "document"), ("doctor", "finalize_note"), ("scribe", "document")):
        prompts[f"{role}:{action}"] = role_type(role).system_prompt(emergency.DESIGN_V4, action=action)
    check_golden("role_prompts", {"prompts": stable_sha256(prompts)})


@pytest.mark.parametrize("intake", ["direct_consultation", "report_before_consultation", "report_during_consultation"])
def test_identical_inputs_through_diagnosis(tmp_path, intake):
    label, conditions = next((n, c) for n, c in profiles_v3().items() if c["preconsult"].workflow == intake)
    v3 = run_profile(tmp_path / "old", label, conditions)[0]
    v4 = run_profile(tmp_path / "new", label, conditions, RoleActors(CitedRole), scenario_design=emergency.DESIGN_V4)[0]

    def early(run):
        observations = []
        for call in run["calls"]:
            obs = dict(call["observation"])
            if obs["action"] in v4_responses.INSTRUCTIONS:
                break
            assert obs.pop("scenario_design") == run["scenario_design"]
            observations.append(stable(obs))
        assert observations[-1]["action"] == "record_diagnosis"
        return observations

    assert early(v3) == early(v4)
