"""The frozen emergency-v3 workflow on fictional ED cases and role clients."""
from copy import deepcopy
from itertools import product

import pytest

from handoff import ed_metrics, timeline
from sandbox.experiments.linked import emergency, note_verifier, scenario_design as design, soap_visit
from sandbox.experiments.linked.formulary_search import FormularyDirectory
from sandbox.experiments.linked.linked_acceptance import linked_profiles
from test_medication_names import MODELS
from sandbox.experiments.linked.clinical import LinkedEncounterRunner
from test_soap_visit import RoleActors, SoapActors, SoapHIS, SoapRole, catalogue, profile_for, soap_case, soap_runner, visit_order_holds


def profiles_v3():
    return linked_profiles(MODELS['tool_models'], factorial=True, scenario_design=design.EMERGENCY_V3)[0]


def test_v3_crosses_each_consultation_prescription_and_documentation_condition_once():
    profiles = profiles_v3()
    tasks = ('preconsult', 'prescription', 'documentation')
    levels = {tuple(conditions[task].workflow for task in tasks) for conditions in profiles.values()}
    assert len(profiles) == len(levels) == 27
    assert levels == set(product(*(design.WORKFLOWS[task] for task in tasks)))
    assert emergency.SOAP_DESIGNS == (design.EMERGENCY_V2, design.EMERGENCY_V3)
    ed = {'encounter_setting': 'emergency'}
    assert design.design_for(ed) == design.EMERGENCY
    assert design.design_for(ed, design.EMERGENCY_V3) == design.EMERGENCY_V3
    assert design.design_for({'encounter_setting': 'outpatient'}, design.EMERGENCY_V3) == design.VERSION


def run_profile(tmp_path, label, conditions, actors=None):
    directory = FormularyDirectory(catalogue())
    case = soap_case(directory)
    runner = LinkedEncounterRunner(actors or SoapActors(), SoapHIS(), medication_directory=directory,
                                   close_prescription_loop=True, medication_names_only=True,
                                   verify_document_facts=True, scenario_design=design.EMERGENCY_V3,
                                   shared_intake_directory=tmp_path / 'intake', output_dir=tmp_path / 'runs')
    run = runner.run_case(case, run_id='fixture-v3:' + label, **conditions)
    assert run['status'] == 'completed', run.get('failure_reason')
    profile = profile_for(label, conditions, run)
    checks = design.execution_checks(run, profile, MODELS)
    assert set(soap_visit.CHECKS) | set(design.V3_EXECUTION_CHECKS) <= checks.keys()
    assert all(checks.values()), [name for name, ok in checks.items() if not ok]
    assert run['scenario_design'] == design.EMERGENCY_V3 and visit_order_holds(run)
    assert emergency.verified_closure(run)['disposition_record']['code'] == 'admit'
    return run, profile, case


@pytest.mark.slow
@pytest.mark.parametrize('label,conditions', list(profiles_v3().items()), ids=list(profiles_v3()))
def test_all_v3_encounters_match_their_frozen_workflow(tmp_path, label, conditions):
    run_profile(tmp_path, label, conditions)


@pytest.mark.parametrize('label,conditions', [
    (label, conditions) for label, conditions in profiles_v3().items()
    if tuple(conditions[task].workflow for task in design.WORKFLOWS) in zip(*design.WORKFLOWS.values())
], ids=lambda value: value if isinstance(value, str) else '')
def test_diagonal_v3_encounters_match_their_frozen_workflow(tmp_path, label, conditions):
    run_profile(tmp_path, label, conditions)


def test_v3_budget_evidence_and_offline_readers(tmp_path):
    label, conditions = next(iter(profiles_v3().items()))
    run, profile, case = run_profile(tmp_path,label,conditions)
    assert note_verifier.verify_encounter(run, case=case)['versions']['signed']['statements_total'] > 0
    assert timeline.workload(run)
    assert ed_metrics.medication_name_process_measures(run, emergency.verified_closure(run))
    altered = deepcopy(run)
    writer = next(c for c in altered['calls'] if c['observation']['action'] == 'document')
    writer['observation'].pop('output_limits')
    assert not design.execution_checks(altered,profile,MODELS)['v3_output_limits_observed']
    wrong_design = deepcopy(run)
    for c in wrong_design['calls']:
        c['observation'].pop('scenario_design', None)
    assert not design.execution_checks(wrong_design,profile,MODELS)['v3_output_limits_observed']


class ConfirmedBindingRole(SoapRole):
    def respond(self, observation):
        response = super().respond(observation)
        if observation['action'] != 'sign_medication_names' or observation.get('pharmacist_return'):
            return response
        feedback = observation.get('catalogue_page_feedback')
        if feedback and not feedback['reused']:
            return {'action': 'search_formulary', 'queries': [feedback['pages'][0]['query'].swapcase()], 'offset': 0}
        if response.get('action') == 'sign_medication_names':
            correction = observation.get('primary_binding_confirmation', {})
            if correction.get('original_signature_rows'):
                response['medications'] = [rows[-1] for rows in correction['original_signature_rows'].values()]
            else:
                other = {**response['medications'][0], 'problem_id': observation['allowed_problem_ids'][-1]}
                response['medications'].append(other)
        return response


def test_v3_cache_and_physician_binding_require_matching_trace_events(tmp_path):
    label, conditions = next(iter(profiles_v3().items()))
    run, profile, _ = run_profile(tmp_path, label, conditions, RoleActors(ConfirmedBindingRole))
    reuse = next(e for e in run['events'] if e['event'] == 'medication_name_search_reused')
    request = next(e for e in run['events'] if e['event'] == 'medication_primary_binding_requested')
    assert len(next(iter(request['conflicts'].values()))) == 2
    altered = deepcopy(run)
    next(e for e in altered['events'] if e == reuse)['available_count'] = -1
    assert not design.execution_checks(altered, profile, MODELS)['v3_formulary_pages_verified']
    altered = deepcopy(run)
    altered['events'].remove(request)
    assert not design.execution_checks(altered, profile, MODELS)['v3_primary_bindings_confirmed']


def test_v3_pack_configure_and_runner_preflight(tmp_path, monkeypatch):
    import json
    import sys
    from handoff import inputs, prepare_synthetic_ed, run as handoff_run

    source, bundle, assets, dest = (tmp_path/name for name in ('source', 'bundle', 'assets', 'dest'))
    prepare_synthetic_ed.write(source)
    for name in inputs.RELEASE_REQUIRED:
        file = assets / name
        file.parent.mkdir(parents=True, exist_ok=True)
        file.write_text('fictional release marker')
    monkeypatch.setattr(sys, 'argv', list(map(str, ['inputs', 'pack', '--manifest', source/'manifest.json',
                              '--assets', assets, '--output', bundle, '--catalog', source/'catalog.json',
                              '--diagnosis-catalog', source/'diagnosis_mapping.json', '--fixture', source/'products.sql',
                              '--fixture', source/'conditions.sql'])))
    inputs.main()
    monkeypatch.setattr(sys, 'argv', list(map(str, ['inputs', 'configure', '--bundle', bundle, '--assets', assets,
                             '--output', dest, '--batch', 'fictional-ed-v3', '--mode', 'comparison',
                             '--scenario-design', design.EMERGENCY_V3, '--medication-names-only',
                             '--verify-document-facts', '--prescribing-diagnosis', 'own_assessment'])))
    inputs.main()
    cfg = handoff_run.RunConfig(dest/'run.local.json')
    assert cfg.scenario_design == design.EMERGENCY_V3 and cfg.fields['prescribing_diagnosis'] == 'own_assessment'
    cmd = cfg.command(dest/'provider.local.json')
    spec = handoff_run.preflight(cfg, cmd, dest/'preflight.log')
    assert spec['scenario_design'] == design.EMERGENCY_V3
    assert spec['linked_acceptance']['planned_unique_encounters'] == 27
    assert json.loads((dest/'workflow.local.json').read_text())['scenario_design'] == design.EMERGENCY_V3

    # Close a synthetic source summary with one interrupted assignment. Its other 26 are already final.
    profiles = spec['linked_acceptance']['profiles']
    case = spec['cases'][0]
    cfg.batch.mkdir(parents=True)
    (cfg.batch/'specification.json').write_text(json.dumps(spec))
    attempts = {profile['label']: {'config_id': profile['config_id'],
                'status': 'completed' if i else 'not_run_operator_interruption'} for i,profile in enumerate(profiles)}
    summary = {'cases': [{'case_id': case['case_id'], 'attempts': attempts}], 'native_observation': {'status': 'closed'}}
    (cfg.batch/'batch_summary.json').write_text(json.dumps(summary))
    recovered = tmp_path/'recovered'
    handoff_run.plan_recovery(cfg, 'fictional-ed-v3-r1', recovered)
    next_cfg = handoff_run.RunConfig(recovered/'run.local.json')
    follow = handoff_run.preflight(next_cfg, next_cfg.command(next_cfg.path('provider_config')), recovered/'check.log')
    assert follow['scenario_design'] == design.EMERGENCY_V3
    assert follow['linked_acceptance']['planned_unique_encounters'] == 1
    assert follow['linked_acceptance']['assignment_plan']['kept_final_statuses'] == {'completed': 26}


def test_v2_keeps_its_legacy_observations_and_check_set(tmp_path):
    profiles, _ = linked_profiles(MODELS['tool_models'], factorial=True, scenario_design=design.EMERGENCY_V2)
    label, conditions = next(iter(profiles.items()))
    directory = FormularyDirectory(catalogue())
    run = soap_runner(tmp_path, directory=directory).run_case(soap_case(directory), run_id='fixture-v2', **conditions)
    assert run['status'] == 'completed'
    checks = design.execution_checks(run, profile_for(label, conditions, run), MODELS)
    assert all(checks.values()) and set(design.V3_EXECUTION_CHECKS).isdisjoint(checks)
    for call in run['calls']:
        obs = call['observation']
        assert 'output_limits' not in obs and 'primary_binding_confirmation' not in obs
        assert 'catalogue_page_feedback' not in obs and obs.get('scenario_design') != design.EMERGENCY_V3
    assert not any(e['event'] in {'medication_primary_binding_requested', 'medication_primary_binding_confirmed',
                                  'medication_name_search_reused'} for e in run['events'])
