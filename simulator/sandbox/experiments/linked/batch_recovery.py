"""Finish an interrupted ED comparison in a new recovery batch.

A batch can end early in two ways:
- a stop: provider, budget, operator or workflow halt. The runner writes its summary.
- a runner exit: power loss, crash or kill. ``run_batch --close-interrupted`` writes the
  summary afterwards from the records on disk.

A recovery batch reruns, as new isolated encounters, only the assignments of the closed
batch that never produced a final result. The report then merges the batches.
An assignment that finished is never rerun, even one that failed, because choosing
reruns by outcome would bias the comparison. Interruptions come from the
infrastructure, not from the assignment's own result.
"""
from collections import Counter
from datetime import datetime, timezone
from hashlib import sha256
import json
import os
from pathlib import Path
import shutil

PLAN_VERSION = 'twinhospital.interrupted-assignment-recovery/1'
CLOSE_POLICY = 'close_after_runner_exit_v1'
REASONS = ('not_started', 'interrupted', 'retry_not_finished')
MAX_ATTEMPT_DIRECTORIES = 10

# Recorded statuses without a final result. Each comes from a batch stop or the
# infrastructure, never from the clinical work of the assignment itself.
NOT_STARTED = frozenset({
    'not_run_operator_interruption', 'not_run_provider_unavailable', 'not_run_budget_limit',
    'not_run_submission_window', 'not_run_workflow_halt', 'not_run_native_reconciliation',
    'not_run_process_exit'})
INTERRUPTED = frozenset({'interrupted_process_exit', 'interrupted_requires_audit',
                         'stopped_provider', 'stopped_budget'})
SERVICE_STOPS = frozenset({'ProviderUnavailable', 'BudgetExceeded'})

# Specification fields that may differ between a batch and its recovery batch.
# Every other field, including code hashes, inputs, models and policies, must match.
VARIABLE_FIELDS = frozenset({'batch', 'execution_policy', 'workflow_observation_policy',
                             'linked_acceptance', 'native_observation', 'budget_ledger'})


def _read(path):
    return json.loads(Path(path).read_bytes())


def file_sha256(path):
    digest = sha256()
    with open(path, 'rb') as stream:
        for block in iter(lambda: stream.read(1 << 20), b''):
            digest.update(block)
    return digest.hexdigest()


def recovery_reason(record, max_fresh_retries=0):
    """Why an assignment is rerun, or None when its recorded result is final.

    ``max_fresh_retries`` is the source batch's technical retry limit. A technical failure
    within it would have been retried had the batch not ended first, so it has no final result.
    """
    status = record.get('status')
    if status in NOT_STARTED:
        return 'not_started'
    if status == 'waiting_retry':
        # A same-encounter retry that reached its limit halted the batch: a recorded outcome.
        return None if record.get('same_encounter_retry_limit_reached') else 'interrupted'
    if status in INTERRUPTED or (status == 'failed' and record.get('error_type') in SERVICE_STOPS):
        return 'interrupted'
    if record.get('fresh_retry_queued'):
        return ('retry_not_finished' if 'queued_retry_not_started' in record
                or 'queued_retry_interrupted' in record else None)
    if (record.get('technical_failure_code') and status != 'completed'
            and record.get('attempt_number', 1) <= max_fresh_retries):
        return 'retry_not_finished'
    return None


def _saved_result(directory):
    """The one saved result of an attempt directory, or None if it saved none."""
    found = list(Path(directory).glob('runs/*/run.json'))
    if len(found) > 1:
        raise ValueError(f'Ambiguous attempt directory: {directory}')
    return found[0] if found else None


def _attempt_directories(case_root, label, attempt_label):
    return [attempt_label(label, number) for number in range(1, MAX_ATTEMPT_DIRECTORIES + 1)
            if (case_root / attempt_label(label, number)).is_dir()]


def close_records(batch_root, units, config_ids, attempt_label, settle):
    """Give every planned assignment of an exited runner a final record.

    ``units`` lists the planned (case_id, profile) pairs. A pair with no record and no attempt
    directory never started. An attempt that saved its result before the runner exited, but was
    not yet indexed, gets the record ``settle(case_id, profile, attempt_number, run_path)`` builds
    from that result, as dispatch would have. A pair with an attempt directory but no saved
    result was in flight when the runner exited; its hospital effects are unknown, so it is
    retained and never continued.
    """
    root = Path(batch_root)
    indices = {}
    for case_id, label in units:
        if case_id not in indices:
            path = root / case_id / 'attempts.json'
            indices[case_id] = _read(path) if path.exists() else {'case_id': case_id, 'attempts': {}}
        attempts = indices[case_id]['attempts']
        record = attempts.get(label)
        if record is None:
            started = _attempt_directories(root / case_id, label, attempt_label)
            saved = _saved_result(root / case_id / attempt_label(label, 1)) if started else None
            if saved is not None:
                attempts[label] = settle(case_id, label, 1, saved)
            else:
                attempts[label] = ({'status': 'interrupted_process_exit', 'config_id': config_ids[label],
                                    'attempt_dirs': started, 'native_effects_started': None,
                                    'model_requests_sent': None, 'close_policy': CLOSE_POLICY}
                                   if started else
                                   {'status': 'not_run_process_exit', 'config_id': config_ids[label],
                                    'native_effects_started': False, 'model_requests_sent': False,
                                    'close_policy': CLOSE_POLICY})
        elif record.get('fresh_retry_queued') and 'queued_retry_not_started' not in record:
            number = record.get('attempt_number', 1) + 1
            directory = root / case_id / attempt_label(label, number)
            saved = _saved_result(directory) if directory.is_dir() else None
            if saved is not None:
                # Keep the earlier attempt as dispatch does when a fresh retry finishes.
                indices[case_id].setdefault('prior_attempts', {}).setdefault(label, []).append(record)
                attempts[label] = settle(case_id, label, number, saved)
            elif directory.is_dir():
                record['queued_retry_interrupted'] = {'attempt_number': number,
                                                      'attempt_dir': attempt_label(label, number)}
            else:
                record['queued_retry_not_started'] = {'status': 'not_run_process_exit',
                                                      'native_effects_started': False,
                                                      'model_requests_sent': False}
    return indices


def unfinished_session(journal):
    """The last dispatcher session that started and never finished, or None."""
    started, finished = [], set()
    if Path(journal).is_file():
        with open(journal) as stream:
            for line in stream:
                event = json.loads(line)
                if event['event'] == 'batch_session_started':
                    started.append(event['session_id'])
                elif event['event'] == 'batch_session_finished':
                    finished.add(event['session_id'])
    open_sessions = [session for session in started if session not in finished]
    return open_sessions[-1] if open_sessions else None


def planned_pairs(spec):
    design = spec.get('linked_acceptance') or {}
    if not design.get('profiles') or design.get('independent_crossed'):
        raise ValueError('Recovery applies to linked comparisons, not held-out or single-condition batches.')
    rows = (design.get('assignment_plan') or {}).get('assignments')
    pairs = ([(row['case_id'], row['profile']) for row in rows] if rows else
             [(case['case_id'], profile['label']) for case in spec['cases'] for profile in design['profiles']])
    if len(pairs) != design['planned_unique_encounters'] or len(set(pairs)) != len(pairs):
        raise ValueError('The batch summary does not match its planned assignments.')
    return pairs


def build_plan(batch):
    """Plan a recovery batch from a closed batch: rerun only assignments without a final result."""
    batch = Path(batch).resolve()
    spec_path, summary_path = batch / 'specification.json', batch / 'batch_summary.json'
    if not summary_path.is_file():
        raise ValueError('The batch has no summary. If its runner exited, close it first.')
    spec, summary = _read(spec_path), _read(summary_path)
    if spec.get('mode') != 'linked-acceptance' or not spec.get('medication_names_only'):
        raise ValueError('Recovery batches apply to ED medication-name comparisons.')
    observation = summary.get('native_observation')
    if observation is not None and observation.get('status') != 'closed':
        raise ValueError('The batch left OpenHIS writes unresolved. Reconcile them before recovery.')
    profiles = {profile['label']: profile for profile in spec['linked_acceptance']['profiles']}
    groups = {case['case_id']: case['group'] for case in spec['cases']}
    attempts = {case['case_id']: case.get('attempts', {}) for case in summary['cases']}
    pairs = planned_pairs(spec)
    retries = ((spec.get('execution_policy') or {}).get('technical_attempt_recovery') or {}).get(
        'maximum_fresh_retries_per_assignment', 0)
    rows, kept = [], Counter()
    for case_id, label in pairs:
        record = attempts.get(case_id, {}).get(label)
        if record is None:
            raise ValueError('The batch summary lacks a planned assignment.')
        reason = recovery_reason(record, retries)
        if reason is None:
            kept[record['status']] += 1
            continue
        rows.append({'case_id': case_id, 'profile': label, 'group': groups[case_id],
                     'config_id': profiles[label]['config_id'], 'source_status': record['status'],
                     'recovery_reason': reason})
    if not rows:
        raise ValueError('Every planned assignment already has a final result; nothing to recover.')
    intake = batch / 'intake_reports'
    reports = ({path.name: file_sha256(path) for path in sorted(intake.glob('*.json'))}
               if intake.is_dir() else {})
    return {'version': PLAN_VERSION, 'created_at': datetime.now(timezone.utc).isoformat(),
            'source_batch': str(batch), 'source_batch_name': spec['batch'],
            'source_specification_sha256': file_sha256(spec_path),
            'source_summary_sha256': file_sha256(summary_path),
            'scenario_design': spec['scenario_design'], 'source_case_count': len(spec['cases']),
            'source_planned_assignments': len(pairs), 'kept_final_statuses': dict(kept),
            'rerun_reasons': dict(Counter(row['recovery_reason'] for row in rows)),
            'selected_case_count': len({row['case_id'] for row in rows}),
            'planned_assignments': len(rows), 'shared_intake_reports': reports, 'assignments': rows}


def is_recovery(spec):
    return ((spec.get('linked_acceptance') or {}).get('assignment_plan') or {}).get('version') == PLAN_VERSION


def source_specification(plan):
    """The source batch's specification, unchanged since the plan was made."""
    source = Path(plan['source_batch'])
    if (file_sha256(source / 'specification.json') != plan['source_specification_sha256']
            or file_sha256(source / 'batch_summary.json') != plan['source_summary_sha256']):
        raise ValueError('The source batch changed after its recovery plan was made.')
    return _read(source / 'specification.json')


def require_same_setup(source, current):
    """Refuse to pool batches that differ in anything but name, timing window and ledger."""
    differing = sorted(key for key in (set(source) | set(current)) - VARIABLE_FIELDS
                       if source.get(key) != current.get(key))
    if source['linked_acceptance']['profiles'] != current['linked_acceptance']['profiles']:
        differing.append('linked_acceptance.profiles')
    observed = [{key: value for key, value in (spec.get('native_observation') or {}).items()
                 if key != 'workflow_policy_hash'} for spec in (source, current)]
    if observed[0] != observed[1]:
        differing.append('native_observation')
    if differing:
        raise ValueError('A recovery batch must repeat its source setup exactly. Differs in: '
                         + ', '.join(differing))


def seed_intake_reports(plan, batch_root):
    """Copy the source batch's frozen intake reports, so a case's workflows keep one shared report."""
    reports = plan.get('shared_intake_reports') or {}
    source = Path(plan['source_batch']) / 'intake_reports'
    target = Path(batch_root) / 'intake_reports'
    for name, digest in sorted(reports.items()):
        if Path(name).name != name or not name.endswith('.json'):
            raise ValueError('Invalid intake report name in the recovery plan.')
        destination = target / name
        if destination.exists():
            if file_sha256(destination) != digest:
                raise ValueError('A seeded intake report differs from the source batch.')
            continue
        if file_sha256(source / name) != digest:
            raise ValueError('A source intake report changed after the recovery plan was made.')
        target.mkdir(mode=0o700, parents=True, exist_ok=True)
        temporary = destination.with_suffix('.seeding')
        shutil.copyfile(source / name, temporary)
        os.chmod(temporary, 0o600)
        os.replace(temporary, destination)
    return len(reports)


def merge_rows(earlier, current, plan, batch_name):
    """Replace each rerun assignment's source row with its row from the recovery batch."""
    if len(current) != len(plan['assignments']):
        raise ValueError('The recovery batch rows differ from its plan.')
    merged = dict(earlier)
    for row in plan['assignments']:
        key = (row['case_id'], row['config_id'])
        if key not in merged or key not in current:
            raise ValueError('A recovery assignment falls outside the source comparison.')
        if merged[key]['status'] != row['source_status']:
            raise ValueError('A source assignment changed after its recovery plan was made.')
        merged[key] = {**current[key], 'recovered_in_batch': batch_name, 'source_status': row['source_status']}
    return merged


def merge_halt_counts(earlier, current):
    """Sum workflow halts across batches. Each batch keeps its own dispatch counts."""
    batches = [*earlier.get('by_batch', [earlier]), current]
    statuses = {row.get('status') for row in batches}
    merged = {'status': 'observed' if statuses == {'observed'} else next(
        status for status in (row.get('status') for row in batches) if status != 'observed'),
        'by_batch': batches, 'counts': None}
    if merged['status'] == 'observed':
        merged['counts'] = {category: {key: sum(row['counts'][category][key] for row in batches)
                                       for key in current['counts'][category]}
                            for category in current['counts']}
    return merged


def recovery_summary(earlier, plan, batch_name):
    """Lineage of a merged report: the batches and what each recovery batch reran."""
    lineage = earlier or {'version': PLAN_VERSION, 'batches': [plan['source_batch_name']], 'recoveries': []}
    return {**lineage, 'batches': [*lineage['batches'], batch_name],
            'recoveries': [*lineage['recoveries'], {
                'batch': batch_name, 'source_batch': plan['source_batch_name'],
                'rerun_assignments': plan['planned_assignments'], 'rerun_reasons': plan['rerun_reasons'],
                'source_statuses': dict(Counter(row['source_status'] for row in plan['assignments'])),
                'seeded_intake_reports': len(plan.get('shared_intake_reports') or {})}]}
