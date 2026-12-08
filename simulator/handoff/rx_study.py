"""Plan, freeze reports, execute and score the two-stage TwinHospital study."""

import argparse
from collections import Counter
from contextlib import contextmanager
from copy import deepcopy
import json
from pathlib import Path
import re
import uuid

from sandbox.experiments.linked import prescribing_trial as trial
from sandbox.experiments.linked.cases import GROUPS, load_case
from sandbox.experiments.linked.clinical import LinkedEncounterRunner, _Execution
from sandbox.experiments.linked.contracts import digest, runtime_case
from sandbox.experiments.linked.file_lock import acquire_exclusive
from sandbox.experiments.linked.formulary_search import directory_for_case
from sandbox.experiments.linked.intake import SHARED_REPORT_POLICY
from sandbox.experiments.linked.run_batch import _atomic, code_fingerprint, file_sha256


def read(path):
    return json.loads(Path(path).read_bytes())


@contextmanager
def locked(path):
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    with path.open('a') as lock:
        acquire_exclusive(lock)
        yield


def freeze(path, value):
    with locked(path.with_suffix('.lock')):
        if path.exists() and read(path) != value:
            raise ValueError(f'Frozen study input changed at {path.name}')
        if not path.exists():
            _atomic(path, value)


def validate_schedule(spec):
    seeds = trial.PROTOCOL_SEEDS.get(spec.get('protocol'))
    if (seeds is None or tuple(spec.get('seeds', ())) != seeds
            or tuple(spec.get('conditions', ())) != trial.CONDITIONS or spec.get('report_seed') != trial.INTAKE_SEED):
        raise ValueError('The seeds or workflows differ from the frozen prescribing protocol')


def assignment_ids(spec):
    validate_schedule(spec)
    for case in spec['cases']:
        for workflow in spec['conditions']:
            for seed in spec['seeds']:
                yield case, workflow, seed


def implementation_hash():
    base = Path(__file__).resolve()
    files = code_fingerprint()
    # Retrospective scoring is versioned in the output and does not generate encounters.
    # The worker, retry-format and queue-recovery modules shape model inputs on resumed assignments.
    for p in (base, Path(trial.__file__), Path(trial.ed_destination.__file__),
              *(base.with_name(name) for name in ('rx_batch_worker.py', 'rx_retry_format.py', 'rx_queue_recovery.py'))):
        files[p.name] = file_sha256(p)
    return digest(files)


def plan(root, pack, *, pilot=False):
    pack = pack.resolve()
    rows = read(pack / 'manifest.json')['cases']
    if (
        not rows
        or len({r['case_id'] for r in rows}) != len(rows)
        or len({r['patient_key'] for r in rows}) != len(rows)
    ):
        raise ValueError('One index visit per distinct patient is required')
    if not pilot and Counter(r['group'] for r in rows) != {g: 20 for g in GROUPS}:
        raise ValueError('The full study requires 20 distinct patients in each of the five disease groups')
    cases = []
    for row in rows:
        if not re.fullmatch(r'[A-Za-z0-9_-]+', row['case_id']):
            raise ValueError('Invalid case identifier')
        path = (pack / row['path']).resolve()
        case = load_case(path)
        if any(case.get(k) != row[k] for k in ('case_id', 'patient_key', 'group')):
            raise ValueError('Case identity differs from the manifest')
        basis = case['his_initial']['time_basis']
        if not case.get('ed_prescribing_target') or len(basis.get('ed_order_checkpoints', [])) != 1:
            raise ValueError(
                'Use the aligned ED single-prescription pack with the assigned principal diagnosis'
            )
        directory = directory_for_case(case, path)
        if case.get('data_kind') == 'mimic_derived':
            directory.require_mimic_products()
        cases.append(
            {
                'case_id': row['case_id'],
                'group': row['group'],
                'path': str(path),
                'sha256': file_sha256(path),
                'formulary': directory.descriptor,
            }
        )
    reference = pack / 'reference.private.json'
    source_rows = read(reference)
    for case in cases:
        trial.ed_destination.source_label(source_rows[case['case_id']])
    spec = {
        'primary_reference': 'clinician',
        'ed_stay_reference_path': str(reference),
        'historical_reference_sha256': file_sha256(reference),
        'protocol': trial.PROTOCOL,
        'model': trial.MODEL,
        'conditions': list(trial.CONDITIONS),
        'seeds': list(trial.SEEDS),
        'report_seed': trial.INTAKE_SEED,
        'cases': cases,
        'pilot': pilot,
        'implementation': implementation_hash(),
    }
    freeze(root / 'plan.json', spec)
    return {
        'patients': len(rows),
        'assignments': sum(1 for _ in assignment_ids(spec)),
        'cases_by_group': dict(Counter(r['group'] for r in rows)),
    }


def load_profile(path, seed):
    from sandbox.experiments.linked import provider_profile

    profile = deepcopy(read(path))
    model = profile['role_model']
    if profile.get('local_runtime') != 'ollama':
        raise ValueError('Use the local Ollama profile for this Gemma study')
    if model != trial.MODEL:
        raise ValueError(f'This protocol requires the Gemma checkpoint {trial.MODEL}')
    policy = profile['generation_policy']
    settings = policy['models'][model]
    params = settings.setdefault('request_parameters', {})
    if set(params) - {'seed'} or settings['thinking'] is not False:
        raise ValueError('Use the recorded temperature and seed with thinking disabled for this checkpoint')
    params['seed'] = seed
    policy['models'] = {model: settings}
    profile['tool_models'] = {'tool_a': model}
    profile['pricing_cny_per_million_tokens'] = {model: profile['pricing_cny_per_million_tokens'][model]}
    profile['prescribing_study'] = trial.PROTOCOL
    provider_profile.validate(profile)
    if profile.get('key_file'):
        profile['key_file'] = str((path.parent / Path(profile['key_file']).expanduser()).resolve())
    return profile


def runtime_revision(profile, expected=None):
    """Read the installed weight digest without loading a model or sending a case."""
    from sandbox.experiments.linked.ollama import OllamaChat

    with OllamaChat(profile['endpoint'], profile['generation_policy']['models']) as client:
        response = client.get(profile['endpoint'] + '/api/tags', timeout=10)
        response.raise_for_status()
        matches = {
            tag['digest']
            for tag in response.json()['models']
            if trial.MODEL in (tag.get('model'), tag.get('name'))
        }
    if len(matches) != 1:
        raise ValueError('The selected Gemma tag must resolve to one installed local weight digest')
    revision = matches.pop().removeprefix('sha256:')
    if not re.fullmatch('[0-9a-f]{64}', revision):
        raise ValueError('Ollama returned an invalid model digest')
    if expected and expected.removeprefix('sha256:') != revision:
        raise ValueError('The installed Gemma weights differ from the requested digest')
    return revision


def frozen_profile(root, profile, revision):
    if not revision.strip():
        raise ValueError('Declare the immutable Gemma weight revision or manifest digest')
    settings = deepcopy(profile['generation_policy']['models'][trial.MODEL])
    settings['request_parameters'].pop('seed')
    freeze(
        root / 'profile.json',
        {
            'model': trial.MODEL,
            'revision': revision,
            'settings': settings,
            'endpoint': profile['endpoint'],
            'runtime': profile.get('local_runtime'),
            'data_policy_hash': digest(profile.get('data_policy', {})),
        },
    )
    return profile


def shared_identity(case, *, protocol=trial.PROTOCOL):
    if protocol == trial.PROTOCOL:
        case = trial.ed_destination.predecision_case(case)
    return {'case_id': case['case_id'], 'input_hash': digest(runtime_case(case)), 'family': 'tool_a'}


def require_report(root, case, *, protocol=trial.PROTOCOL):
    ident = shared_identity(case, protocol=protocol)
    path = root / 'intake' / f'{digest(ident)}.json'
    report = read(path)
    if (
        report['policy'] != SHARED_REPORT_POLICY
        or report['identity'] != ident
        or report['report_hash'] != digest(report['report'])
        or report['dialogue_hash'] != digest(report['dialogue'])
    ):
        raise ValueError('The common intake report failed verification')
    prep_identity = (
        root / 'preparation' / case['case_id'] / 'intake' / str(trial.INTAKE_SEED) / 'identity.json'
    )
    if report['source_run_id'] != read(prep_identity)['run_id']:
        raise ValueError('Report did not originate from this study preparation')
    return report['report_hash']


def work_one(args, spec, row, workflow, seed, profile):
    from sandbox.experiments.linked.camel_provider import BudgetedCamelFactory
    from sandbox.experiments.linked.continuation import EncounterContinuation
    from sandbox.experiments.linked.fhir_his import fhir_workflow
    from sandbox.experiments.linked.native_his import NativeOpenHISPort, isolated_port
    from sandbox.experiments.linked.provider import BudgetedTransport, BudgetLedger, check_data_policy
    from sandbox.experiments.linked.protocol_his import PaperProtocolPort

    study, path = args.study.resolve(), Path(row['path'])
    if file_sha256(path) != row['sha256']:
        raise ValueError('Case input changed after planning')
    case = load_case(path)
    directory = directory_for_case(case, path)
    if directory.descriptor != row['formulary']:
        raise ValueError('Formulary changed after planning')
    prep = args.command == 'intake'
    unit = study / ('preparation' if prep else 'runs') / row['case_id'] / workflow / str(seed)
    with locked(unit / 'run.lock'):
        if prep:
            report_file = study / 'intake' / f'{digest(shared_identity(case))}.json'
            if report_file.exists():
                require_report(study, case)
                return 'frozen'
        report_hash = require_report(study, case) if not prep and workflow[1] != '1' else None
        descriptor = {
            'plan': spec['implementation'],
            'case_hash': row['sha256'],
            'condition': workflow,
            'model': profile['role_model'],
            'revision': args.revision,
            'seed': seed,
            'report_hash': report_hash,
        }
        if not (unit / 'identity.json').exists():
            _atomic(unit / 'identity.json', {'run_id': uuid.uuid4().hex, 'assignment': descriptor})
        identity = read(unit / 'identity.json')
        if identity['assignment'] != descriptor:
            raise ValueError('This assignment changed since its original dispatch')
        rid = identity['run_id']
        saved = unit / 'result.json'
        previous = read(saved) if saved.exists() else None
        if previous is not None and previous['status'] == 'completed':
            issued = previous['prescribing_study']
            if (issued['protocol'] != spec['protocol'] or issued['seed'] != seed
                    or previous['run_id'] != rid or previous['case_id'] != row['case_id']
                    or previous['config_id'] != workflow):
                raise ValueError('Stored encounter differs from the selected assignment')
            trial.verify(previous)
            return 'completed'
        check_data_policy(case['data_kind'], profile.get('data_policy', {}), profile['endpoint'], formal=True)
        ledger = BudgetLedger(study / 'budget.sqlite')
        transport = BudgetedTransport(
            profile,
            ledger,
            unit / 'requests',
            key='local-inference' if profile.get('local_runtime') == 'ollama' else None,
        )
        factory = BudgetedCamelFactory(
            profile,
            ledger,
            unit / 'requests',
            case_id=case['case_id'],
            data_kind=case['data_kind'],
            run_id=rid,
            config_id=workflow,
            transport=transport,
        )
        continuation = EncounterContinuation(unit / 'continuation.json', identity, retry_output_limit=True)
        common = dict(
            close_prescription_loop=True,
            medication_names_only=True,
            medication_directory=directory,
            continuation=continuation,
            shared_intake_directory=study / 'intake',
        )
        factory = continuation.factory(factory)
        if prep:
            runner = LinkedEncounterRunner(factory, None, **common)
            ex = _Execution(runner, trial.ed_destination.predecision_case(case), rid, 'frozen_intake')
            ex.prepare_shared_intake('tool_a')
            require_report(study, case)
            return 'frozen'
        if not args.credentials:
            raise ValueError('The isolated OpenHIS account file is required for a study encounter')
        mapping = read(path.parent.parent / 'catalog.json')
        diagnosis = read(args.diagnosis_mapping) if args.diagnosis_mapping else None
        native = NativeOpenHISPort(
            unit / 'native',
            catalog_mapping=mapping,
            diagnosis_mapping=diagnosis,
            credentials_path=args.credentials,
            base_url=f'http://127.0.0.1:{isolated_port()}/api/app',
        )
        with fhir_workflow(PaperProtocolPort(native), case_id=case['case_id'], run_id=rid) as port:
            runner = LinkedEncounterRunner(factory, continuation.backend(port), **common)
            result = trial.run_encounter(runner, case, rid, workflow, seed, report_hash)
        _atomic(saved, result)
        if result['status'] != 'completed' or not result['native_complete']:
            raise RuntimeError(
                f"Assignment stopped with status {result['status']}. See its private result.json."
            )
        return result['status']


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    sub = parser.add_subparsers(dest='command', required=True)
    p = sub.add_parser('plan')
    p.add_argument('--pack', type=Path, required=True)
    p.add_argument('--pilot', action='store_true', help='Permit a smaller development cohort')
    for name in ('intake', 'run'):
        p = sub.add_parser(name)
        p.add_argument('--profile', type=Path, required=True)
        p.add_argument('--revision', help='Optional expected SHA-256 for the installed Gemma tag')
        p.add_argument('--data-policy', type=Path, help='Existing local data-processing configuration')
        p.add_argument('--case', help='Select one case from the frozen manifest')
        if name == 'run':
            p.add_argument('--condition', choices=trial.CONDITIONS)
            p.add_argument('--seed', type=int, choices=trial.SEEDS)
            p.add_argument('--credentials', type=Path, required=True)
            p.add_argument('--diagnosis-mapping', type=Path)
    p = sub.add_parser('freeze-clinician')
    p.add_argument('--reference', type=Path, required=True)
    p = sub.add_parser('score')
    p.add_argument('--reference', type=Path, required=True)
    p.add_argument('--output', type=Path, required=True)
    p.add_argument('--comparison', choices=('clinician', 'mimic'),
                   help='Clinical scoring uses the independently frozen physician sheet')
    p.add_argument(
        '--secondary-reference',
        action='store_true',
        help='Label a separately supplied reference as supplementary',
    )
    for p in sub.choices.values():
        p.add_argument('--study', type=Path, required=True)
    args = parser.parse_args(argv)
    if args.command == 'plan':
        print(json.dumps(plan(args.study, args.pack, pilot=args.pilot)))
        return
    spec = read(args.study / 'plan.json')
    validate_schedule(spec)
    if args.command == 'freeze-clinician':
        from .rx_scores import clinician_reference
        receipt = clinician_reference(args.study, spec, args.reference, seal=True)
        print(json.dumps({'cases': receipt['cases'], 'reference_sha256': receipt['reference_sha256']}))
        return
    if args.command == 'score':
        from .rx_scores import score

        if args.secondary_reference and args.comparison:
            parser.error('--comparison and --secondary-reference select distinct outputs')
        kind = {'clinician': 'clinician_primary', 'mimic': 'historical_mimic', None: None}[args.comparison]
        print(
            json.dumps(
                score(
                    args.study,
                    spec,
                    args.reference,
                    args.output,
                    reference_kind=kind,
                    secondary_reference=args.secondary_reference,
                )
            )
        )
        return
    if spec['protocol'] != trial.PROTOCOL:
        raise ValueError('This archived study can be scored; create a single-round plan for new encounters')
    if spec['implementation'] != implementation_hash():
        raise ValueError('Implementation changed after freezing this study')
    rows = [r for r in spec['cases'] if not args.case or r['case_id'] == args.case]
    if not rows:
        raise ValueError('Case is not in this study')
    units = (
        [(row, 'intake', trial.INTAKE_SEED) for row in rows]
        if args.command == 'intake'
        else [
            (row, w, s)
            for row in rows
            for w in spec['conditions']
            if args.condition in (None, w)
            for s in spec['seeds']
            if args.seed in (None, s)
        ]
    )
    args.revision = runtime_revision(load_profile(args.profile, trial.INTAKE_SEED), args.revision)
    for row, workflow, seed in units:
        profile = load_profile(args.profile, seed)
        if args.data_policy:
            profile['data_policy'] = read(args.data_policy)
        profile = frozen_profile(args.study, profile, args.revision)
        status = work_one(args, spec, row, workflow, seed, profile)
        print(
            json.dumps({'case': row['case_id'], 'condition': workflow, 'seed': seed, 'status': status}),
            flush=True,
        )


if __name__ == '__main__':
    main()
