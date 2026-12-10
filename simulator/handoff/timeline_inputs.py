"""Read only the final assignment records of completed ED recovery chains."""

from pathlib import Path
import json

from handoff.medication_name_results import require_same_comparison
from sandbox.experiments.linked import batch_recovery
from sandbox.experiments.linked.linked_acceptance import attempt_label


def _final_records(tip):
    merged = {}
    for batch in batch_recovery.lineage(tip):
        spec = json.loads((batch / 'specification.json').read_bytes())
        summary = json.loads((batch / 'batch_summary.json').read_bytes())
        if spec.get('mode') != 'linked-acceptance' or not spec.get('medication_names_only'):
            raise ValueError('Expected a closed ED medication-name comparison batch.')
        observation = summary.get('native_observation')
        if observation is not None and observation.get('status') != 'closed':
            raise ValueError('The batch still has unresolved hospital writes.')
        planned = set(batch_recovery.planned_pairs(spec))
        profiles = {p['label']: p for p in spec['linked_acceptance']['profiles']}
        frozen = {case['case_id']: case for case in spec['cases']}
        if batch == tip:
            priors = batch_recovery.technical_attempts_before(spec)
            recovery = (spec.get('execution_policy') or {}).get('technical_attempt_recovery') or {}
            retry_limit = recovery.get('maximum_fresh_retries_per_assignment', 0)
        rows = {}
        for case in summary['cases']:
            cid = case['case_id']
            for label, record in case['attempts'].items():
                key = (cid, label)
                if key not in planned or record.get('config_id') != profiles[label]['config_id']:
                    raise ValueError('An indexed attempt differs from the frozen assignment.')
                planned.remove(key)
                if batch == tip and batch_recovery.recovery_reason(record, retry_limit, priors.get(key, 0)):
                    raise ValueError('The supplied batch still has assignments to recover.')
                rows[cid, record['config_id']] = {
                    'status': record['status'], 'record': record, 'batch': batch, 'profile': label,
                    'input_hash': frozen[cid]['runtime_input_hash'], 'design': spec['scenario_design'],
                    'prescribing_diagnosis': spec.get('prescribing_diagnosis'),
                    'conditions': profiles[label]['conditions'],
                }
        if planned:
            raise ValueError('The batch summary omits frozen assignments.')
        if batch_recovery.is_recovery(spec):
            plan = spec['linked_acceptance']['assignment_plan']
            batch_recovery.require_same_setup(batch_recovery.source_specification(plan), spec)
            merged = batch_recovery.merge_rows(merged, rows, plan, spec['batch'])
        else:
            merged = rows
    return spec, merged


def final_runs(tips, coverage, partition_plan=None):
    """Yield each selected trace once. A failed final assignment can have no saved trace."""
    return (run for _, _, run in final_attempts(tips, coverage, partition_plan))


def final_attempts(tips, coverage, partition_plan=None):
    """Yield the final record row, trace path and trace of each selected assignment with a saved trace."""
    first, cases = None, set()
    partitions = []
    for tip in tips:
        spec, rows = _final_records(Path(tip).resolve())
        if first is None:
            first = spec
        require_same_comparison(first, spec, partition_plan)
        if partition_plan is not None:
            partitions.append(spec['native_partition']['part'])
        part_cases = {cid for cid, _ in rows}
        if cases & part_cases:
            raise ValueError('A case appears in more than one supplied batch lineage.')
        cases.update(part_cases)
        for (cid, config), row in rows.items():
            coverage['final_assignments'] += 1
            record, batch = row['record'], row['batch']
            if record.get('invalidated'):
                raise ValueError('A selected final result was invalidated.')
            file = record.get('result_path')
            if not file:
                if record['status'] == 'completed':
                    raise ValueError('A completed assignment lacks its saved trace.')
                coverage['without_trace'] += 1
                continue
            path = (batch / file).resolve()
            if not path.is_relative_to((batch / cid).resolve()):
                raise ValueError('The indexed trace falls outside its case directory.')
            number = record.get('attempt_number', 1)
            if type(number) is not int or number < 1:
                raise ValueError('Invalid attempt number in the final record.')
            expected = {'case_id': cid, 'config_id': config, 'input_hash': row['input_hash'],
                        'run_id': f"{batch.name}:{cid}:{attempt_label(row['profile'], number)}",
                        'status': record['status'], 'scenario_design': row['design'],
                        'prescribing_diagnosis': row['prescribing_diagnosis'], 'conditions': row['conditions']}
            run = json.loads(path.read_bytes())
            if any(run.get(k) != value for k, value in expected.items()):
                raise ValueError('The selected trace differs from its frozen assignment or recorded outcome.')
            coverage['with_trace'] += 1
            yield row, path, run
    if partition_plan is not None:
        partition_plan.require_complete(partitions)
