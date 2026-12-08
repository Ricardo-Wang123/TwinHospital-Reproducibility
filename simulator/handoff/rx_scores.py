"""Patient-paired evaluation of signed catalogue-name sets."""

from collections import Counter, defaultdict
from itertools import combinations
from hashlib import sha256
from math import isfinite
from pathlib import Path
import json
import random
from statistics import mean

from sandbox.experiments.linked import prescribing_trial as trial
from sandbox.experiments.linked.formulary_search import directory_for_case
from sandbox.experiments.linked.contracts import digest
from sandbox.experiments.linked.run_batch import _atomic, file_sha256
from sandbox.experiments.linked.scenario_design import elapsed_seconds
from .ed_metrics import distribution, first_treatment_dialogue, measured_operations
from .medication_name_results import prescription_reference, reference_names
from .physician_sheet import read_answers
from .prescription_reference import PrescriptionReference, SCORING_RULE, catalogue_keys, name_key

CATEGORIES = ('exact', 'omission_only', 'addition_only', 'omission_and_addition')


def compare(observed, expected):
    rule = expected if isinstance(expected, PrescriptionReference) else PrescriptionReference.fixed(expected)
    return rule.compare(observed)


def patient_scores(prescriptions, expected):
    if len(prescriptions) not in (1, 3):
        raise ValueError('Score a single signed prescription or all three archived repeats')
    per_run = [compare(p, expected) for p in prescriptions]
    values = {k: defined_mean(row[k] for row in per_run) for k in ('recall', 'precision')}
    values.update({k: sum(row['category'] == k for row in per_run) / len(per_run) for k in CATEGORIES})
    if len(per_run) == 1:
        return values
    sets = [{name_key(n) for n in p} for p in prescriptions]
    distances = [len(a ^ b) / len(a | b) for a, b in combinations(sets, 2)]
    values.update(repeat_disagreement=mean(distances), all_three_identical=int(sets[0] == sets[1] == sets[2]))
    return values


def defined_mean(values):
    observed = [value for value in values if value is not None]
    return sum(observed) / len(observed) if observed else None


def average(cells):
    return {k: defined_mean(c[k] for c in cells) for k in cells[0]} if cells else None


def workflow_measures(run, checkpoint_events=()):
    """Use observed, same-clock readbacks for the endpoint of each protocol."""
    events = run['events']
    talk = first_treatment_dialogue(run)
    transcript = run['artifacts'].get('transcript')
    report = next((event for event in events if event['event'] == 'preconsult_report_read'), {})
    report_boundary = report.get('physician_dialogue_segments')
    calls = {call['sequence']: call for call in run['calls']}
    durations = [call.get('wall_seconds') for call in calls.values()]
    read_duration = calls.get(report.get('physician_call'), {}).get('wall_seconds')
    operations = measured_operations(run)

    # A replay can verify a transaction but supplies no new timestamp for that transaction.
    native = {
        event['operation']: event for event in events
        if event['event'] == 'business_operation'
        and event['response'].get('native_effect') is True
        and event['response'].get('readback_verified') is True
        and event['response'].get('status') in {'executed', 'ok'}
    }
    if checkpoint_events:
        # A resumed assignment retains its original receipt and clock in the durable journal.
        current = {e.get('request_id'): e for e in events if e['event'] == 'business_operation' and e.get('request_id')}
        for old in checkpoint_events:
            op = old.get('operation')
            if old.get('event') != 'business_operation' or op not in (
                    'registration.create', 'encounter.begin_consultation', 'order.attest', trial.ed_destination.OPERATION):
                continue
            present = current.get(old.get('request_id'))
            if not present or old.get('clock_id') != run.get('workflow_clock_id'):
                continue
            if any(old.get(k) != present.get(k) for k in ('run_id', 'case_id', 'operation', 'payload_hash', 'sequence')):
                continue
            original, received = old['response'], present['response']
            if (original.get('status') in {'executed', 'ok'} and original.get('native_effect') is True
                    and original.get('readback_verified') is True and original.get('data') == received.get('data')
                    and original.get('readback') == received.get('readback')):
                native[op] = old
    registration = native.get('registration.create')
    reception = native.get('encounter.begin_consultation')
    issuance = native.get('order.attest')
    signature_call = run['artifacts']['physician_signature']['call']
    decision = next((event for event in events if event['event'] == 'role_call'
                     and event['call_sequence'] == signature_call), None)

    metrics = {
        'physician_turns_before_assessment': (
            sum(turn['speaker_role'] == 'doctor' for turn in talk) if talk is not None else None),
        'physician_turns_after_report': (
            sum(turn['speaker_role'] == 'doctor' for turn in talk[report_boundary:])
            if talk is not None and type(report_boundary) is int and 0 <= report_boundary <= len(talk) else None),
        'patient_dialogue_turns': (
            sum(turn['speaker_role'] == 'patient' for turn in transcript) if transcript is not None else None),
        'physician_actions': sum(op['counts_as_role_action'] and op['role'] == 'doctor' for op in operations),
        'physician_chart_queries': sum(event['event'] == 'history_lookup' and bool(event.get('request', {}).get('term'))
                                       for event in events),
        'physician_catalogue_searches': sum(event['event'] == 'medication_names_searched'
                                           and event.get('role') == 'doctor' for event in events),
        'report_read_seconds': (
            read_duration if type(read_duration) in (int, float) and isfinite(read_duration) and read_duration >= 0
            else None),
        'model_call_seconds': (
            sum(durations) if durations and all(type(t) in (int, float) and isfinite(t) and t >= 0 for t in durations)
            else None),
        'registration_to_consultation_seconds': elapsed_seconds(run, registration, reception),
        'consultation_to_medication_decision_seconds': elapsed_seconds(run, reception, decision),
        'medication_decision_to_issue_seconds': elapsed_seconds(run, decision, issuance),
        'registration_to_issue_seconds': elapsed_seconds(run, registration, issuance),
    }
    if run['prescribing_study']['protocol'] == trial.PROTOCOL:
        disposition = native.get(trial.ed_destination.OPERATION)
        metrics['issue_to_disposition_seconds'] = elapsed_seconds(run, issuance, disposition)
        metrics['registration_to_disposition_seconds'] = elapsed_seconds(run, registration, disposition)
    return metrics


def recorded_workflow_measures(unit, run, identity):
    from .rx_queue_recovery import additional_role_seconds

    measures = workflow_measures(run)
    if run['prescribing_study']['protocol'] == trial.PROTOCOL and any(
            measures[k] is None for k in ('registration_to_disposition_seconds', 'registration_to_issue_seconds',
                                          'registration_to_consultation_seconds', 'issue_to_disposition_seconds')):
        file = unit / 'continuation.json'
        if file.is_file():
            from .rx_study import read
            journal = read(file)
            if journal.get('identity') == identity:
                measures = workflow_measures(run, journal.get('events', ()))
    if measures['model_call_seconds'] is not None:
        measures['model_call_seconds'] += additional_role_seconds(unit, run)
    return measures


def workflow_summary(rows):
    if not rows:
        return {}
    summary = {}
    for name in rows[0]:
        values = [row[name] for row in rows if row[name] is not None]
        summary[name] = {'mean': mean(values) if values else None, **distribution(values)}
    return summary


def paired_difference(rows, *, draws=2000):
    """Resample patients within disease strata, retaining their paired conditions."""
    if not rows:
        return None
    observed = {k: defined_mean(row[1][k] for row in rows) for k in rows[0][1]}
    strata = defaultdict(list)
    for group, values in rows:
        strata[group].append(values)
    rng = random.Random(3917)
    samples = {k: [] for k in observed}
    for _ in range(draws):
        patients = [r for group in strata.values() for r in rng.choices(group, k=len(group))]
        for k in samples:
            value = defined_mean(r[k] for r in patients)
            if value is not None:
                samples[k].append(value)
    result = {}
    for k, est in observed.items():
        ranked = sorted(samples[k])
        result[k] = {
            'difference': est,
            'ci95': [ranked[int(0.025 * len(ranked))], ranked[int(0.975 * len(ranked))]] if ranked else None,
        }
    return {'patients': len(rows), 'effects': result}


def clinician_reference(root, spec, reference_path, *, seal=False, content=None):
    """Bind independent physician labels to frozen inputs outside every role's context."""
    from .rx_study import freeze, read
    content = reference_path.read_bytes() if content is None else content
    versions = {case['formulary']['sha256'] for case in spec['cases']}
    refs = read_answers(reference_path, content=content, expected_catalogues=versions)
    case_ids = {case['case_id'] for case in spec['cases']}
    if not isinstance(refs, dict) or set(refs) != case_ids:
        raise ValueError('The clinician sheet must account for every enrolled case')
    for case in spec['cases']:
        label = refs[case['case_id']]
        if label == {'status': 'insufficient_evidence'}:
            continue
        if not isinstance(label, dict) or set(label) not in ({'medication_names'}, {'medication_expression'}):
            raise ValueError('The primary reference requires independent physician catalogue names')
        if 'medication_names' in label and len(reference_names(label)) != len(label['medication_names']):
            raise ValueError(f'{case["case_id"]}: duplicate catalogue name in the clinician set')
        directory = directory_for_case({'formulary_directory': case['formulary']}, case['path'])
        keys = catalogue_keys(directory.orderable_names)
        try:
            rule = prescription_reference(label, keys)
            if rule.names - keys:
                raise ValueError('Clinician reference contains a name outside the shared catalogue')
        except ValueError as error:
            raise ValueError(f'{case["case_id"]}: {error}') from error
    receipt = {'reference_sha256': sha256(content).hexdigest(), 'cases': len(case_ids),
               'case_inputs': {case['case_id']: case['sha256'] for case in spec['cases']}}
    lock = root / 'evaluation' / 'clinician_reference.json'
    if seal:
        freeze(lock, receipt)
    elif not lock.is_file() or read(lock) != receipt:
        raise ValueError('Freeze the independent clinician reference for these cases before primary scoring')
    return receipt


def destination_summary(results, planned):
    choices = trial.ed_destination.CHOICES
    matrix = {actual: dict.fromkeys(choices, 0) for actual in choices}
    for row in results:
        matrix[row['reference']][row['registered']] += 1
    matched = sum(matrix[code][code] for code in choices)
    return {'planned': planned, 'registered': len(results), 'matched': matched,
            'agreement': matched / len(results) if results else None,
            'reference_by_registered': matrix}


def score(root, spec, reference_path, output, *, reference_kind=None, secondary_reference=False):
    from .rx_study import assignment_ids, read, require_report, validate_schedule

    validate_schedule(spec)
    archived_repeats = spec['protocol'] == trial.LEGACY_PROTOCOL
    has_destination = spec['protocol'] == trial.PROTOCOL
    source_labels = {}
    if has_destination:
        label_bytes = Path(spec['ed_stay_reference_path']).read_bytes()
        if sha256(label_bytes).hexdigest() != spec['historical_reference_sha256']:
            raise ValueError('ED-stay disposition reference differs from the frozen plan')
        source_rows = json.loads(label_bytes)
        source_labels = {c['case_id']: trial.ed_destination.source_label(source_rows[c['case_id']])
                         for c in spec['cases']}
    content = reference_path.read_bytes()
    reference_digest = sha256(content).hexdigest()
    if reference_kind is None:
        if secondary_reference:
            reference_kind = 'supplementary'
        elif reference_digest != spec['historical_reference_sha256'] and (
                spec.get('primary_reference') == 'clinician' or (root / 'evaluation' / 'clinician_reference.json').is_file()):
            reference_kind = 'clinician_primary'
        else:
            reference_kind = 'historical_mimic'
    if reference_kind == 'clinician_primary':
        clinician_reference(root, spec, reference_path, content=content)
    elif reference_kind == 'historical_mimic' and reference_digest != spec['historical_reference_sha256']:
        raise ValueError('Historical reference differs from the frozen plan')
    elif reference_kind not in {'historical_mimic', 'supplementary'}:
        raise ValueError('Unknown reference kind')
    summary = output / 'summary.json'
    if summary.exists():
        previous = read(summary)
        previous_kind = previous.get('reference_kind')
        if previous_kind == 'frozen_historical':
            previous_kind = 'historical_mimic'
        if (previous.get('reference_sha256') != reference_digest or previous_kind != reference_kind
                or previous.get('scoring_rule') != SCORING_RULE or previous.get('protocol') != spec['protocol']):
            raise ValueError('Use a separate output directory for each reference, scoring rule and study protocol')
    refs = read_answers(reference_path, content=content)
    private = {}
    states = Counter()
    coverage = {}
    report_hashes = {}
    profile = None
    for case in spec['cases']:
        cid = case['case_id']
        if file_sha256(case['path']) != case['sha256']:
            raise ValueError('Case contents changed after planning')
        ref = refs.get(cid)
        if not isinstance(ref, dict):
            raise ValueError(f'Missing scoring reference for {cid}')
        directory = directory_for_case({'formulary_directory': case['formulary']}, case['path'])
        keys = catalogue_keys(directory.orderable_names)
        if ref == {'status': 'insufficient_evidence'}:
            if reference_kind != 'clinician_primary':
                raise ValueError(f'{cid}: an insufficient-evidence answer can only be scored as the primary '
                                 f'clinician reference, not as a {reference_kind} reference')
            expected = None
        else:
            expected = prescription_reference(ref, keys)
        if (expected is None or not expected.groups) and reference_kind != 'clinician_primary':
            raise ValueError(f'Empty scoring reference for {cid}')
        absent = expected.names - keys if expected is not None else set()
        if ('medication_names' in ref or 'medication_expression' in ref) and absent:
            raise ValueError('Clinician reference contains a name outside the shared catalogue')
        coverage[cid] = {'expected': expected, 'unavailable': absent, 'catalogue': directory.orderable_names}
    signed_receipts = {}
    destinations = {}
    workflow_records = defaultdict(dict)
    for case, workflow, seed in assignment_ids(spec):
        cid = case['case_id']
        path = root / 'runs' / cid / workflow / str(seed) / 'result.json'
        if not path.exists():
            states['unobserved'] += 1
            continue
        run = read(path)
        if run['status'] != 'completed':
            states[run['status']] += 1
            continue
        identity = read(path.parent / 'identity.json')
        info = run['prescribing_study']
        if profile is None:
            profile = read(root / 'profile.json')
        if (
            run['case_id'] != cid
            or run['run_id'] != identity['run_id']
            or run['config_id'] != workflow
            or info['protocol'] != spec['protocol']
            or info['model'] != trial.MODEL
            or info['seed'] != seed
            or not run['native_complete']
            or identity['assignment']['plan'] != spec['implementation']
            or identity['assignment']['condition'] != workflow
            or identity['assignment']['seed'] != seed
            or identity['assignment']['model'] != trial.MODEL
            or identity['assignment']['report_hash'] != info['report_hash']
            or identity['assignment']['case_hash'] != case['sha256']
            or (info['model'], identity['assignment']['revision']) != (profile['model'], profile['revision'])
        ):
            raise ValueError('Saved encounter differs from the frozen assignment')
        if workflow[1] != '1':
            if cid not in report_hashes:
                report_hashes[cid] = require_report(root, read(case['path']), protocol=spec['protocol'])
            if info['report_hash'] != report_hashes[cid]:
                raise ValueError('Encounter used a different intake report')
        bound = trial.verify(run)
        if bound != run['artifacts']['signed_prescription_readback']:
            raise ValueError('Final list differs from native receipts')
        signed = bound['medication_names']
        if has_destination:
            observed = run['artifacts']['ed_disposition_readback']['code']
            destinations[cid, workflow, seed] = {
                'registered': observed, 'reference': source_labels[cid], 'match': observed == source_labels[cid]}
        signed_receipts[cid, workflow, seed] = digest([run['run_id'], bound])
        if not set(signed) <= coverage[cid]['catalogue']:
            raise ValueError('Non-catalogue drug in the final signed set')
        key = (cid, workflow)
        private.setdefault(key, {})[seed] = signed
        if not archived_repeats:
            workflow_records[workflow][cid] = recorded_workflow_measures(path.parent, run, identity)
        states['verified'] += 1
    cells = {}
    per_patient = []
    enrollment = {r['case_id']: r['group'] for r in spec['cases']}
    for (cid, workflow), signed in private.items():
        ref = coverage[cid]['expected']
        for seed, names in signed.items():
            measures = compare(names, ref) if ref is not None else {'status': 'no_clinician_reference'}
            if not archived_repeats:
                measures['workflow_metrics'] = workflow_records[workflow][cid]
            if has_destination:
                measures['ed_disposition'] = destinations[cid, workflow, seed]
            per_patient.append(
                {'case_id': cid, 'workflow': workflow, 'seed': seed, 'names': names,
                 'signed_readback_sha256': signed_receipts[cid, workflow, seed], **measures}
            )
        if ref is not None and set(signed) == set(spec['seeds']):
            cells[cid, workflow] = patient_scores([signed[s] for s in spec['seeds']], ref)
    planned = sum(states.values())
    complete = states['verified'] == planned
    aggregate = {
        'protocol': spec['protocol'],
        'encounter_seeds': list(spec['seeds']),
        'assignments_per_patient': len(spec['conditions']) * len(spec['seeds']),
        'model': trial.MODEL,
        'reference_sha256': reference_digest,
        'reference_kind': reference_kind,
        'scoring_rule': SCORING_RULE,
        'patients': len(enrollment),
        'planned': planned,
        'verified': states['verified'],
        'status': 'complete' if complete else 'incomplete',
        'statuses': dict(states),
        'reference_fully_selectable_cases': sum(x['expected'] is not None and not x['unavailable'] for x in coverage.values()),
        'reference_cases_with_drugs': sum(x['expected'] is not None and bool(x['expected'].groups) for x in coverage.values()),
        'reference_cases_without_drugs': sum(x['expected'] is not None and not x['expected'].groups for x in coverage.values()),
        'reference_cases_with_alternatives': sum(x['expected'] is not None and any(
            len(group) > 1 for group in x['expected'].groups) for x in coverage.values()),
        'reference_cases_insufficient_evidence': sum(x['expected'] is None for x in coverage.values()),
        'signed_readback_sha256': digest([(*k, v) for k, v in sorted(signed_receipts.items())]),
        'cells': {},
        'paired_differences': {},
    }
    if has_destination:
        aggregate['end_to_end_time_metric'] = 'registration_to_disposition_seconds'
        gaps = [{'case_id': cid, 'workflow': w} for w, cases in workflow_records.items() for cid, m in cases.items()
                if any(m[k] is None for k in ('registration_to_disposition_seconds', 'registration_to_issue_seconds',
                                               'issue_to_disposition_seconds'))]
        aggregate['timing_coverage'] = {'verified_assignments': states['verified'],
                                        'fully_timed': states['verified'] - len(gaps),
                                        'requiring_clock_audit': len(gaps)}
        if gaps and complete:
            aggregate['status'] = 'incomplete_timing'
        aggregate['ed_disposition'] = destination_summary(list(destinations.values()), planned)
        aggregate['ed_disposition']['reference_source'] = 'MIMIC-IV-ED edstays.disposition'
        aggregate['ed_disposition']['reference_patients'] = dict(Counter(source_labels.values()))
    for workflow in trial.CONDITIONS:
        matched = [(cid, cells[cid, workflow]) for cid in enrollment if (cid, workflow) in cells]
        selectable = [value for cid, value in matched if not coverage[cid]['unavailable']]
        aggregate['cells'][workflow] = {
            'scored_patients': len(matched),
            'full_reference': average([value for cid, value in matched]),
            'selectable_cases': len(selectable),
            'selectable_reference_sensitivity': average(selectable),
        }
        if archived_repeats:
            aggregate['cells'][workflow]['complete_triplets'] = len(matched)
        else:
            aggregate['cells'][workflow]['workflow_metrics'] = workflow_summary(list(workflow_records[workflow].values()))
        if has_destination:
            results = [v for (_, w, _), v in destinations.items() if w == workflow]
            aggregate['cells'][workflow]['ed_disposition'] = destination_summary(results, len(enrollment))
    if complete:
        contrast_metrics = ('recall', 'exact', 'repeat_disagreement') if archived_repeats else ('recall', 'exact')
        contrasts = {}
        for b in (1, 2, 3):
            for left, right in ((2, 1), (3, 1), (2, 3)):
                contrasts[f'A{left}_minus_A{right}_at_B{b}'] = (f'A{left}-B{b}', f'A{right}-B{b}')
        for a in (1, 2, 3):
            for left, right in ((2, 1), (3, 1), (3, 2)):
                contrasts[f'B{left}_minus_B{right}_at_A{a}'] = (f'A{a}-B{left}', f'A{a}-B{right}')
        for name, (left, right) in contrasts.items():
            rows = [
                (
                    group,
                    {
                        k: (cells[cid, left][k] - cells[cid, right][k]) if cells[cid, left][k] is not None else None
                        for k in contrast_metrics
                    },
                )
                for cid, group in enrollment.items() if (cid, left) in cells and (cid, right) in cells
            ]
            aggregate['paired_differences'][name] = paired_difference(rows)
    output.mkdir(mode=0o700, parents=True, exist_ok=True)
    if has_destination and (gaps or (output / 'timing_audit.private.json').exists()):
        _atomic(output / 'timing_audit.private.json', gaps)
    _atomic(output / 'medication_scores.private.json', per_patient)
    _atomic(output / 'summary.json', aggregate)
    return {
        k: aggregate[k]
        for k in ('status', 'patients', 'planned', 'verified', 'reference_fully_selectable_cases')
    }
