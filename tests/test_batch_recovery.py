"""Interrupted ED comparisons close cleanly and rerun only assignments without a final result."""
from argparse import Namespace
from datetime import datetime, timedelta, timezone
import fcntl
import json
from pathlib import Path

import pytest

from handoff.run import ROOT, RunConfig, plan_recovery
from sandbox.experiments.linked import batch_recovery
from sandbox.experiments.linked.assignment_repeat import VERSION as REPEAT_VERSION, freeze
from sandbox.experiments.linked.campaign import validate_window
from sandbox.experiments.linked.contracts import linked_config_id
from sandbox.experiments.linked.emergency import WINDOW_CONSTRAINTS, WINDOW_END
from sandbox.experiments.linked.linked_acceptance import linked_profiles
from sandbox.experiments.linked.native_his import isolated_port
from sandbox.experiments.linked.run_batch import close_interrupted_batch
from sandbox.experiments.linked.scenario_design import EMERGENCY

MODELS = {'tool_a': 'fixture-tool'}
CASES = [{'case_id': 'fixture-a', 'group': 'copd'}, {'case_id': 'fixture-b', 'group': 'uti'}]
PROFILES = [{'label': 'P1', 'config_id': 'c1'}, {'label': 'P2', 'config_id': 'c2'}]
PAIRS = [('fixture-a', 'P1'), ('fixture-a', 'P2'), ('fixture-b', 'P1'), ('fixture-b', 'P2')]


def write(path, value):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(value), encoding='utf-8')


def specification(name='fixture-batch'):
    return {'batch': name, 'mode': 'linked-acceptance', 'medication_names_only': True,
            'scenario_design': EMERGENCY, 'cases': CASES, 'code_hashes': {'run_batch.py': 'a' * 64},
            'linked_acceptance': {'version': REPEAT_VERSION, 'profiles': PROFILES, 'planned_unique_encounters': 4,
                                  'assignment_plan': {'assignments': [
                                      {'case_id': case, 'profile': label} for case, label in PAIRS]}},
            'execution_policy': {'workers': 2}, 'evaluation_protocol': 'fixture', 'clinical_evaluation': 'fixture'}


class Ledger:
    def summary(self):
        return {'provider_unavailable': False}


def exited_batch(root):
    """A batch whose runner exited: one result saved, one in flight, one unstarted, one retry in flight."""
    batch = root / 'fixture-batch'
    write(batch / 'specification.json', specification())
    journal = [{'event': 'batch_session_started', 'session_id': 'session-1'},
               {'event': 'workflow_halt_triggered', 'session_id': 'session-1', 'case_id': 'fixture-a',
                'config_id': 'c1', 'category': 'fixture', 'reason_code': 'fixture'}]
    (batch / 'batch_sessions.jsonl').write_text(''.join(json.dumps(row) + '\n' for row in journal))
    write(batch / 'fixture-a' / 'attempts.json', {'case_id': 'fixture-a', 'attempts': {
        'P1': {'status': 'completed', 'config_id': 'c1'}}})
    (batch / 'fixture-a' / 'P2').mkdir()
    write(batch / 'fixture-b' / 'attempts.json', {'case_id': 'fixture-b', 'attempts': {
        'P2': {'status': 'failed', 'config_id': 'c2', 'attempt_number': 1, 'fresh_retry_queued': True}}})
    (batch / 'fixture-b' / 'P2__retry_2').mkdir()
    (batch / 'intake_reports').mkdir()
    write(batch / 'intake_reports' / 'frozen.json', {'report': 'fixture'})
    return batch


def close(root, spec=None):
    spec = spec or specification()
    args = Namespace(output=root, batch='fixture-batch', close_prescription_loop=True,
                     capture_native=False, medication_names_only=True)
    close_interrupted_batch(args, spec, spec['linked_acceptance'], CASES, Ledger())


def saved_run(batch, case_id, attempt, config_id, **fields):
    """A result the runner saved before it exited, not yet indexed in attempts.json."""
    write(batch / case_id / attempt / 'runs' / 'run-1' / 'run.json',
          {'case_id': case_id, 'config_id': config_id, 'run_id': f'fixture-batch:{case_id}:{attempt}',
           'status': 'failed', 'error_type': 'WorkflowFailure', 'events': [], **fields})


@pytest.mark.parametrize(('record', 'reason'), [
    ({'status': 'not_run_process_exit'}, 'not_started'),
    ({'status': 'not_run_provider_unavailable'}, 'not_started'),
    ({'status': 'interrupted_process_exit'}, 'interrupted'),
    ({'status': 'waiting_retry'}, 'interrupted'),
    ({'status': 'stopped_provider'}, 'interrupted'),
    ({'status': 'failed', 'error_type': 'ProviderUnavailable'}, 'interrupted'),
    ({'status': 'failed', 'fresh_retry_queued': True, 'queued_retry_not_started': {}}, 'retry_not_finished'),
    ({'status': 'waiting_retry', 'same_encounter_retry_limit_reached': True}, None),
    ({'status': 'completed'}, None),
    ({'status': 'completed', 'invalidated': True}, None),
    ({'status': 'failed', 'error_type': 'WorkflowFailure'}, None),
    ({'status': 'incomplete_clinical_decision'}, None),
    ({'status': 'driver_error'}, None),
])
def test_only_assignments_without_a_final_result_are_rerun(record, reason):
    assert batch_recovery.recovery_reason(record) == reason


def test_closing_an_exited_runner_records_every_planned_assignment(tmp_path):
    batch = exited_batch(tmp_path)
    close(tmp_path)
    summary = json.loads((batch / 'batch_summary.json').read_text())
    records = {(case['case_id'], label): record for case in summary['cases']
               for label, record in case['attempts'].items()}
    assert set(records) == set(PAIRS)
    assert records['fixture-a', 'P1']['status'] == 'completed'
    assert records['fixture-a', 'P2']['status'] == 'interrupted_process_exit'
    assert records['fixture-a', 'P2']['native_effects_started'] is None
    assert records['fixture-b', 'P1'] == {'status': 'not_run_process_exit', 'config_id': 'c1',
                                          'native_effects_started': False, 'model_requests_sent': False,
                                          'close_policy': batch_recovery.CLOSE_POLICY}
    assert records['fixture-b', 'P2']['queued_retry_interrupted']['attempt_dir'] == 'P2__retry_2'
    assert summary['acceptance_progression_stop']['case_id'] == 'fixture-a'
    finished = json.loads((batch / 'batch_sessions.jsonl').read_text().splitlines()[-1])
    assert finished['event'] == 'batch_session_finished' and finished['closed_after_runner_exit'] is True
    assert batch_recovery.unfinished_session(batch / 'batch_sessions.jsonl') is None
    with pytest.raises(ValueError, match='without a closing summary'):
        close(tmp_path)


def test_a_technical_failure_cut_short_by_the_batch_end_is_rerun():
    record = {'status': 'failed', 'technical_failure_code': 'model_service_interruption', 'attempt_number': 1}
    assert batch_recovery.recovery_reason(record, 1) == 'retry_not_finished'
    assert batch_recovery.recovery_reason({**record, 'attempt_number': 2}, 1) is None
    assert batch_recovery.recovery_reason(record, 0) is None


def test_closing_records_results_the_runner_saved_but_had_not_indexed(tmp_path):
    batch = exited_batch(tmp_path)
    saved_run(batch, 'fixture-a', 'P2', 'c2')
    saved_run(batch, 'fixture-b', 'P2__retry_2', 'c2')
    close(tmp_path)
    cases = {case['case_id']: case for case in json.loads((batch / 'batch_summary.json').read_text())['cases']}
    first = cases['fixture-a']['attempts']['P2']
    assert (first['status'], first['attempt_number'], first['indexed_by']) == (
        'failed', 1, batch_recovery.CLOSE_POLICY)
    retry = cases['fixture-b']['attempts']['P2']
    assert (retry['status'], retry['attempt_number']) == ('failed', 2)
    assert cases['fixture-b']['prior_attempts']['P2'][0]['fresh_retry_queued'] is True
    plan = batch_recovery.build_plan(batch)
    assert [(row['case_id'], row['profile']) for row in plan['assignments']] == [('fixture-b', 'P1')]
    assert plan['kept_final_statuses'] == {'completed': 1, 'failed': 2}


def test_closing_refuses_a_saved_result_of_another_assignment(tmp_path):
    batch = exited_batch(tmp_path)
    saved_run(batch, 'fixture-a', 'P2', 'c1')
    with pytest.raises(ValueError, match='config_id'):
        close(tmp_path)
    assert not (batch / 'batch_summary.json').exists()


def test_a_saved_technical_failure_halts_and_is_retried_by_the_recovery(tmp_path):
    spec = specification()
    spec['execution_policy'] = {'workers': 2, 'app_iii_halt_logging': True,
                                'technical_attempt_recovery': {'maximum_fresh_retries_per_assignment': 1}}
    batch = exited_batch(tmp_path)
    write(batch / 'specification.json', spec)
    (batch / 'batch_sessions.jsonl').write_text(
        json.dumps({'event': 'batch_session_started', 'session_id': 'session-1'}) + '\n')
    saved_run(batch, 'fixture-a', 'P2', 'c2', error_type='TechnicalWorkflowFailure',
              technical_failure_code='openhis_readback_mismatch')
    close(tmp_path, spec)
    summary = json.loads((batch / 'batch_summary.json').read_text())
    record = next(case for case in summary['cases'] if case['case_id'] == 'fixture-a')['attempts']['P2']
    assert record['technical_failure_code'] == 'openhis_readback_mismatch'
    halt = summary['acceptance_progression_stop']
    assert (halt['profile'], halt['reason_code'], halt['recorded_after_runner_exit']) == (
        'P2', 'openhis_readback_mismatch', True)
    plan = batch_recovery.build_plan(batch)
    assert {(row['case_id'], row['profile']): row['recovery_reason'] for row in plan['assignments']}[
        'fixture-a', 'P2'] == 'retry_not_finished'


def test_closing_skips_a_capture_that_never_started(tmp_path, monkeypatch):
    from sandbox.experiments.linked import batch_observation

    monkeypatch.setattr(batch_observation, 'deployment_metadata', lambda *_: {'fixture': True})
    args = Namespace(capture_native=True, observation_deploy=tmp_path, observation_metadata={'fixture': True})
    assert batch_observation.close_abandoned_capture(args, tmp_path / 'fixture-batch') is None


def test_a_batch_held_by_a_live_runner_is_not_closed(tmp_path):
    batch = exited_batch(tmp_path)
    with (batch / 'batch.lock').open('w') as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        with pytest.raises(BlockingIOError):
            close(tmp_path)
    assert not (batch / 'batch_summary.json').exists()


def test_plan_reruns_unfinished_assignments_and_carries_the_intake_reports(tmp_path):
    batch = exited_batch(tmp_path)
    close(tmp_path)
    plan = batch_recovery.build_plan(batch)
    assert {(row['case_id'], row['profile']): row['recovery_reason'] for row in plan['assignments']} == {
        ('fixture-a', 'P2'): 'interrupted', ('fixture-b', 'P1'): 'not_started',
        ('fixture-b', 'P2'): 'retry_not_finished'}
    assert plan['kept_final_statuses'] == {'completed': 1}
    assert plan['planned_assignments'] == 3 and plan['selected_case_count'] == 2
    recovery = tmp_path / 'recovery'
    assert batch_recovery.seed_intake_reports(plan, recovery) == 1
    assert (recovery / 'intake_reports' / 'frozen.json').read_bytes() == (
        batch / 'intake_reports' / 'frozen.json').read_bytes()
    write(batch / 'intake_reports' / 'frozen.json', {'report': 'changed'})
    with pytest.raises(ValueError, match='changed'):
        batch_recovery.seed_intake_reports(plan, tmp_path / 'another')


def test_plan_refuses_open_or_finished_batches(tmp_path):
    batch = exited_batch(tmp_path)
    with pytest.raises(ValueError, match='close it first'):
        batch_recovery.build_plan(batch)
    close(tmp_path)
    summary = json.loads((batch / 'batch_summary.json').read_text())
    summary['native_observation'] = {'status': 'quarantined_unresolved'}
    write(batch / 'batch_summary.json', summary)
    with pytest.raises(ValueError, match='Reconcile'):
        batch_recovery.build_plan(batch)
    for case in summary['cases']:
        for record in case['attempts'].values():
            record.clear()
            record.update(status='completed', config_id='c1')
    summary['native_observation'] = {'status': 'closed'}
    write(batch / 'batch_summary.json', summary)
    with pytest.raises(ValueError, match='nothing to recover'):
        batch_recovery.build_plan(batch)


def test_recovery_must_repeat_the_source_setup():
    source, current = specification(), specification('fixture-batch-r1')
    current['execution_policy'] = {'workers': 4}
    current['native_observation'] = {'source_hashes': {}, 'workflow_policy_hash': 'new'}
    source['native_observation'] = {'source_hashes': {}, 'workflow_policy_hash': 'old'}
    batch_recovery.require_same_setup(source, current)
    current['code_hashes'] = {'run_batch.py': 'b' * 64}
    with pytest.raises(ValueError, match='code_hashes'):
        batch_recovery.require_same_setup(source, current)
    current = specification('fixture-batch-r1')
    current['linked_acceptance'] = {**current['linked_acceptance'], 'profiles': PROFILES[:1]}
    with pytest.raises(ValueError, match='profiles'):
        batch_recovery.require_same_setup(source, current)


def test_assignment_freeze_accepts_a_recovery_plan():
    profiles, _ = linked_profiles(MODELS, factorial=True, scenario_design=EMERGENCY)
    label = sorted(profiles)[0]
    row = {'case_id': 'fixture-a', 'profile': label, 'group': 'copd',
           'config_id': linked_config_id(profiles[label]), 'recovery_reason': 'interrupted'}
    plan = {'version': batch_recovery.PLAN_VERSION, 'source_case_count': 2, 'selected_case_count': 1,
            'planned_assignments': 1, 'assignments': [row]}
    frozen = freeze({'profiles': []}, plan, CASES, profiles, plan_sha256='0' * 64)
    assert frozen['version'] == REPEAT_VERSION
    assert frozen['selection_scope'] == 'unfinished_assignments_of_an_interrupted_batch'
    plan['assignments'] = [{**row, 'recovery_reason': 'clinical_failure'}]
    with pytest.raises(ValueError, match='historical attribution'):
        freeze({'profiles': []}, plan, CASES, profiles, plan_sha256='0' * 64)


def test_report_rows_replace_only_rerun_assignments():
    earlier = {('fixture-a', 'c1'): {'status': 'completed'},
               ('fixture-a', 'c2'): {'status': 'interrupted_process_exit'}}
    plan = {'source_batch_name': 'fixture-batch', 'planned_assignments': 1, 'rerun_reasons': {'interrupted': 1},
            'assignments': [{'case_id': 'fixture-a', 'config_id': 'c2', 'source_status': 'interrupted_process_exit'}]}
    merged = batch_recovery.merge_rows(earlier, {('fixture-a', 'c2'): {'status': 'completed'}}, plan, 'r1')
    assert merged['fixture-a', 'c1'] == {'status': 'completed'}
    assert merged['fixture-a', 'c2'] == {'status': 'completed', 'recovered_in_batch': 'r1',
                                         'source_status': 'interrupted_process_exit'}
    earlier['fixture-a', 'c2'] = {'status': 'failed'}
    with pytest.raises(ValueError, match='changed'):
        batch_recovery.merge_rows(earlier, {('fixture-a', 'c2'): {'status': 'completed'}}, plan, 'r1')
    lineage = batch_recovery.recovery_summary(None, plan, 'r1')
    assert lineage['batches'] == ['fixture-batch', 'r1'] and lineage['recoveries'][0]['rerun_assignments'] == 1


def test_halt_counts_add_across_batches():
    one = {'status': 'observed', 'counts': {'model': {'copd': 1, 'uti': 0, 'total': 1}}}
    two = {'status': 'observed', 'counts': {'model': {'copd': 0, 'uti': 2, 'total': 2}}}
    merged = batch_recovery.merge_halt_counts(one, two)
    assert merged['counts'] == {'model': {'copd': 1, 'uti': 2, 'total': 3}}
    assert batch_recovery.merge_halt_counts(merged, {'status': 'halt_log_incomplete', 'counts': None})[
        'status'] == 'halt_log_incomplete'


def workflow_window(workers):
    window = json.loads((ROOT / 'config/workflow.template.json').read_text())
    window.update(scenario_design=EMERGENCY, end_boundary=WINDOW_END, constraints=list(WINDOW_CONSTRAINTS))
    window['resources'].pop('cash_settlement', None)
    window.setdefault('ed_prescribing_task', 'select_and_sign_regimen')
    window['resources']['model_endpoint'] = 'http://127.0.0.1:18000/v1'
    now = datetime.now(timezone.utc) - timedelta(hours=1)
    window['frozen_at'] = now.isoformat()
    window['submission_window'].update(opens_at=now.isoformat(), closes_at=(now + timedelta(hours=72)).isoformat())
    window['workers'] = workers
    validate_window(window, workers=workers, now=now, scenario_design=EMERGENCY)
    return window


def test_recovery_configuration_reuses_inputs_and_starts_a_fresh_window(tmp_path):
    source = tmp_path / 'source'
    exited_batch(source / 'batches')
    close(source / 'batches')
    write(source / 'workflow.local.json', workflow_window(2))
    fields = {'mode': 'comparison', 'batch': 'fixture-batch', 'scenario_design': EMERGENCY,
              'his_interface': 'fhir-r4', 'his_url': f'http://127.0.0.1:{isolated_port()}/api/app',
              'medication_names_only': True, 'manifest': 'manifest.local.json',
              'provider_config': 'provider.local.json', 'key_file': 'api.key', 'batches': 'batches',
              'model_evidence': 'model_calls', 'ledger': 'budget.sqlite', 'workers': 2,
              'workflow_policy': 'workflow.local.json', 'native_fixtures': ['fixtures/products.sql']}
    write(source / 'run.local.json', fields)
    plan_recovery(RunConfig(source / 'run.local.json'), 'fixture-batch-r1', tmp_path / 'recovery')
    recovery = RunConfig(tmp_path / 'recovery' / 'run.local.json')
    assert recovery.name == 'fixture-batch-r1' and recovery.mode == 'comparison'
    assert recovery.path('key_file') == (source / 'api.key').resolve()
    assert recovery.path('manifest') == (source / 'manifest.local.json').resolve()
    assert recovery.path('ledger') == (source / 'budget.sqlite').resolve()
    assert recovery.path('launcher_state') == (tmp_path / 'recovery' / 'handoff_runs').resolve()
    assert recovery.batch == (tmp_path / 'recovery' / 'batches' / 'fixture-batch-r1').resolve()
    assert recovery.fields['native_fixtures'] == [str((source / 'fixtures/products.sql').resolve())]
    plan = json.loads(recovery.path('assignment_plan').read_text())
    assert plan['version'] == batch_recovery.PLAN_VERSION and plan['planned_assignments'] == 3
    window = json.loads(recovery.path('workflow_policy').read_text())
    assert window['submission_window']['opens_at'] > json.loads(
        (source / 'workflow.local.json').read_text())['submission_window']['opens_at']
    with pytest.raises(ValueError, match='new safe name'):
        plan_recovery(RunConfig(source / 'run.local.json'), 'fixture-batch', tmp_path / 'again')
    inside = ROOT / 'fixture-recovery-config'
    with pytest.raises(ValueError, match='outside the checkout'):
        plan_recovery(RunConfig(source / 'run.local.json'), 'fixture-batch-r2', inside)
    assert not inside.exists()


def test_report_merges_a_recovery_batch_into_its_source(tmp_path):
    from hashlib import sha256

    from handoff.medication_name_results import write_medication_name_report
    from sandbox.experiments.linked import assignment_repeat
    from sandbox.experiments.linked.clinical import LinkedEncounterRunner
    from sandbox.experiments.linked.contracts import digest, runtime_case
    from sandbox.experiments.linked.formulary_search import FormularyDirectory
    from sandbox.experiments.linked.run_batch import record_batch_event
    from test_medication_names import MODELS as NAME_MODELS, RecordedActors, RecordedHIS, catalogue, name_case

    directory = FormularyDirectory(catalogue())
    case = name_case(directory)
    bundle = tmp_path / 'inputs'
    (bundle / 'cases').mkdir(parents=True)
    (bundle / 'formulary_directory.json').write_text(json.dumps(catalogue()))
    case_path = bundle / 'cases' / 'example.json'
    case_path.write_text(json.dumps(case))
    rows = [{**case, 'path': str(case_path)}]
    profiles, _ = linked_profiles(NAME_MODELS['tool_models'], factorial=True, scenario_design=EMERGENCY)
    finished, interrupted = sorted(profiles)[:2]
    profile_rows = [{'label': label, 'config_id': linked_config_id(profiles[label]),
                     'conditions': {task: value.to_dict() for task, value in profiles[label].items()}}
                    for label in (finished, interrupted)]

    def run(batch, label):
        runner = LinkedEncounterRunner(RecordedActors(), RecordedHIS(), medication_directory=directory,
                                       close_prescription_loop=True, medication_names_only=True,
                                       shared_intake_directory=batch / 'intake_reports',
                                       output_dir=batch / 'example' / label / 'runs')
        result = runner.run_case(case, run_id=f'{batch.name}:example:{label}', **profiles[label])
        assert result['status'] == 'completed', result.get('failure_reason')
        return {'status': 'completed', 'config_id': result['config_id'],
                'result_path': str(next(runner.output_dir.glob('*/run.json')))}

    def close_batch(batch, spec, attempts):
        write(batch / 'specification.json', spec)
        journal = batch / 'batch_sessions.jsonl'
        record_batch_event(journal, 'batch_session_started', session_id=batch.name)
        record_batch_event(journal, 'case_dispatched', session_id=batch.name, case_id='example')
        record_batch_event(journal, 'batch_session_finished', session_id=batch.name)
        write(batch / 'batch_summary.json', {'session_started_at': batch.name,
                                             'cases': [{'case_id': 'example', 'attempts': attempts}]})

    source_spec = {'batch': 'pilot', 'mode': 'linked-acceptance', 'medication_names_only': True,
                   'scenario_design': EMERGENCY, 'models': NAME_MODELS,
                   'execution_policy': {'app_iii_halt_logging': 'first_classified_terminal_anomaly_per_session'},
                   'cases': [{'case_id': 'example', 'group': case['group'],
                              'runtime_input_hash': digest(runtime_case(case))}],
                   'linked_acceptance': {'profiles': profile_rows, 'planned_unique_encounters': 2}}
    source = tmp_path / 'pilot'
    close_batch(source, source_spec, {
        finished: run(source, finished),
        interrupted: {'status': 'interrupted_process_exit', 'config_id': linked_config_id(profiles[interrupted])}})
    plan = batch_recovery.build_plan(source)
    plan_bytes = json.dumps(plan).encode()
    recovery_spec = {**source_spec, 'batch': 'pilot-r1', 'linked_acceptance': assignment_repeat.freeze(
        source_spec['linked_acceptance'], plan, [case], profiles, plan_sha256=sha256(plan_bytes).hexdigest())}
    recovery = tmp_path / 'pilot-r1'
    close_batch(recovery, recovery_spec, {interrupted: run(recovery, interrupted)})

    report = write_medication_name_report(recovery, rows, None, tmp_path / 'results')
    assert report['planned'] == 2 and report['assignment_statuses'] == {'completed': 2}
    assert report['interruption_recovery']['batches'] == ['pilot', 'pilot-r1']
    assert report['interruption_recovery']['recoveries'][0]['source_statuses'] == {'interrupted_process_exit': 1}
    assert report['app_iii_workflow_halts']['status'] == 'observed'
    merged = json.loads((tmp_path / 'results' / 'medication_names_workflow' / 'assignments.private.json').read_text())
    assert sorted(row.get('recovered_in_batch') for row in merged if 'recovered_in_batch' in row) == ['pilot-r1']

    write(recovery / 'specification.json', {**recovery_spec, 'models': {**NAME_MODELS, 'role_model': 'other'}})
    with pytest.raises(ValueError, match='Differs in: models'):
        write_medication_name_report(recovery, rows, None, tmp_path / 'other')
