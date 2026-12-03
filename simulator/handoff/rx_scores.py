"""Patient-paired evaluation of signed catalogue-name sets."""

from collections import Counter, defaultdict
from itertools import combinations
from hashlib import sha256
import random
from statistics import mean

from sandbox.experiments.linked import prescribing_trial as trial
from sandbox.experiments.linked.formulary_search import directory_for_case
from sandbox.experiments.linked.contracts import digest
from sandbox.experiments.linked.run_batch import _atomic, file_sha256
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


def score(root, spec, reference_path, output, *, reference_kind=None, secondary_reference=False):
    from .rx_study import assignment_ids, read, require_report, validate_schedule

    validate_schedule(spec)
    archived_repeats = spec['protocol'] == trial.LEGACY_PROTOCOL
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
        if reference_kind == 'clinician_primary' and ref == {'status': 'insufficient_evidence'}:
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
                report_hashes[cid] = require_report(root, read(case['path']))
            if info['report_hash'] != report_hashes[cid]:
                raise ValueError('Encounter used a different intake report')
        bound = trial.verify(run)
        if bound != run['artifacts']['signed_prescription_readback']:
            raise ValueError('Final list differs from native receipts')
        signed = bound['medication_names']
        signed_receipts[cid, workflow, seed] = digest([run['run_id'], bound])
        if not set(signed) <= coverage[cid]['catalogue']:
            raise ValueError('Non-catalogue drug in the final signed set')
        key = (cid, workflow)
        private.setdefault(key, {})[seed] = signed
        states['verified'] += 1
    cells = {}
    per_patient = []
    enrollment = {r['case_id']: r['group'] for r in spec['cases']}
    for (cid, workflow), signed in private.items():
        ref = coverage[cid]['expected']
        for seed, names in signed.items():
            measures = compare(names, ref) if ref is not None else {'status': 'no_clinician_reference'}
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
    _atomic(output / 'medication_scores.private.json', per_patient)
    _atomic(output / 'summary.json', aggregate)
    return {
        k: aggregate[k]
        for k in ('status', 'patients', 'planned', 'verified', 'reference_fully_selectable_cases')
    }
