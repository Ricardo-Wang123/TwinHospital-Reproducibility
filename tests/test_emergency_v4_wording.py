"""Emergency-v4 wording replaces whole shared sentences and leaves emergency-v3 prompts unchanged."""

from copy import deepcopy

import pytest

from twinhospital.agents.ai_tools import DocumentationTool, IntakeTool, PrescriptionTool
from twinhospital.agents.doctor_agent import DoctorAgent
from twinhospital.agents.pharmacist_agent import PharmacistAgent
from twinhospital.linked import soap_visit, soap_visit_v4, v4_responses, v4_wording
from twinhospital.linked.emergency import DESIGN_V3, DESIGN_V4

AGENTS = (DoctorAgent, PharmacistAgent, IntakeTool, PrescriptionTool, DocumentationTool)
ACTIONS = (None, "document", "finalize_note", "sign_medication_names")


def test_cited_actions_match_the_contracts():
    from twinhospital.agents.base_agent import CITED_ACTIONS

    assert CITED_ACTIONS == set(v4_responses.INSTRUCTIONS)


def test_inputs_before_the_diagnosis_keep_the_v3_wording():
    for agent in (DoctorAgent, IntakeTool):
        for action in (None, "interview", "record_diagnosis"):
            assert agent.system_prompt(DESIGN_V4, action=action) == agent.system_prompt(DESIGN_V3, action=action)


def prompts(design):
    """System prompts of the inputs that receive the emergency-v4 wording."""
    return [
        agent.system_prompt(design, action=action)
        for agent in AGENTS
        for action in ACTIONS
        if v4_wording.applies(agent.role, action, v4_responses.INSTRUCTIONS)
    ]


@pytest.mark.parametrize(("old", "new"), v4_wording.SYSTEM)
def test_each_system_replacement_applies_to_v4_only(old, new):
    assert any(old in prompt for prompt in prompts(DESIGN_V3))
    assert not any(old in prompt for prompt in prompts(DESIGN_V4))
    assert any(new in prompt for prompt in prompts(DESIGN_V4))


def test_observation_replacements_name_the_shared_text():
    from twinhospital.linked.simulation_scope import POLICY

    assert soap_visit_v4.SHARED_WORDING == {
        "PRESCRIBING_TASK": soap_visit.PRESCRIBING_TASK,
        "CLINICAL_DECISIONS": POLICY["clinical_decisions"],
    }
    shared = {"tables": [], "time_basis": soap_visit.RESULT_TIME_BASIS}  # results stay exactly as released
    policy = {"clinical_decisions": POLICY["clinical_decisions"], "other": "kept"}
    obs = {
        "action": "review_medication_names",
        "ed_results": {"presentation": shared},
        "clinical_context": {"ed_prescribing_task": soap_visit.PRESCRIBING_TASK, "policy": policy},
        "evidence_use": "First." + v4_wording.PATIENT_QUESTION,
    }
    before = deepcopy(obs)
    v4_wording.observation(obs, soap_visit_v4.SHARED_WORDING)
    assert obs["ed_results"]["presentation"] is shared
    assert obs["clinical_context"]["ed_prescribing_task"] == v4_wording.PRESCRIBING_TASK
    assert obs["clinical_context"]["policy"] == {"clinical_decisions": v4_wording.CLINICAL_DECISIONS, "other": "kept"}
    assert obs["evidence_use"] == "First."
    # Containers shared with the execution state are copied, never changed in place.
    assert shared == before["ed_results"]["presentation"] and policy == before["clinical_context"]["policy"]


def test_note_reviewers_receive_the_writer_item_fields():
    assert v4_responses.ITEM_FIELDS in v4_responses.INSTRUCTIONS["document"]
    assert v4_responses.ITEM_FIELDS in v4_responses.INSTRUCTIONS["finalize_note"]
    assert "not the diagnosis or its code" in v4_responses.INSTRUCTIONS["finalize_note"]
