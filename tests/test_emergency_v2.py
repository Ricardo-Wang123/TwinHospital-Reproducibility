"""The SOAP-ordered ED design (emergency-v2) on fictional fixtures."""

import pytest

from sandbox.experiments.linked import scenario_design
from sandbox.experiments.linked.scenario_design import EMERGENCY, EMERGENCY_V2, design_for, is_emergency


def test_ed_cases_run_the_requested_ed_design_and_default_to_v1():
    ed, outpatient = {'encounter_setting': 'emergency'}, {'encounter_setting': 'outpatient'}
    assert design_for(ed) == EMERGENCY == 'emergency-v1'
    assert design_for(ed, EMERGENCY_V2) == EMERGENCY_V2 == 'emergency-v2'
    assert design_for(ed, scenario_design.VERSION) == EMERGENCY
    assert design_for(outpatient, EMERGENCY_V2) == scenario_design.VERSION
    assert is_emergency(EMERGENCY) and is_emergency(EMERGENCY_V2) and not is_emergency(scenario_design.VERSION)
    assert set(scenario_design.DESIGNS) == {scenario_design.VERSION, EMERGENCY, EMERGENCY_V2}


@pytest.mark.parametrize('design', [EMERGENCY, EMERGENCY_V2])
def test_ed_workflow_policy_accepts_both_ed_designs(design):
    from sandbox.experiments.linked.emergency import WINDOW_CONSTRAINTS, WINDOW_END
    from sandbox.experiments.linked.workflow_analysis import validate_policy

    policy = {'clock': 'per_run_monotonic_seconds', 'start_boundary': 'queue_entry_persisted',
              'end_boundary': WINDOW_END, 'constraints': list(WINDOW_CONSTRAINTS),
              'denominator': 'all_frozen_complete_encounter_cases'}
    _, errors = validate_policy({'workflow_observation_policy': policy, 'scenario_design': design}, {})
    assert 'unsupported_clock_or_boundaries' not in errors
    assert 'denominator_or_constraints_not_frozen' not in errors
