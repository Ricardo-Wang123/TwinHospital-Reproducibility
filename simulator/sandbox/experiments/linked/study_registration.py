"""Prospective local registration of the 100-case ED server comparison."""
from collections import Counter
from datetime import datetime, timezone
import hashlib
import json
import os
from pathlib import Path
import re
import shutil

from . import batch_recovery, provider_profile
from .contracts import digest
from .linked_acceptance import GROUPS, READER_DESIGN_VERSION, linked_profiles
from .provider import check_data_policy

VERSION = 'twinhospital.ed-server-study/1'
DECLARATION = 'study_comparison.json'
ROOT = Path(__file__).resolve().parents[4]
REFS = {'primary_reference_sha256': 'TH_REFERENCE', 'medication_reference_sha256': 'TH_MEDICATION_REFERENCE'}


def require(valid, message):
    if not valid:
        raise ValueError(message)


def sha(path):
    with Path(path).open('rb') as stream:
        return hashlib.file_digest(stream, 'sha256').hexdigest()


def read(path):
    return json.loads(Path(path).read_bytes())


def release_evidence(folder, plan, plan_hash):
    receipt = read(folder / 'release_receipt.json')
    prep = read(folder / 'preparation_receipt.json')
    manifest = folder / 'release_code_sha256.json'
    require(plan['release_root'] == receipt['release_root'] == str(ROOT) and
            receipt['plan_sha256'] == prep['plan_sha256'] == plan_hash and
            re.fullmatch('[a-f0-9]{40}', receipt['git_commit']) and
            Path(receipt['tracked_code_manifest']).resolve() == manifest and
            sha(manifest) == receipt['tracked_code_manifest_sha256'] and
            sha(receipt['archive']) == receipt['archive_sha256'],
            'Release, preparation and installed checkout must match this frozen plan.')
    files = read(manifest)
    require('simulator/sandbox/experiments/linked/study_registration.py' in files and
            len(files) == receipt['frozen_files'] and
            all((ROOT / f).resolve().is_relative_to(ROOT) and sha(ROOT / f) == h for f, h in files.items()),
            'Installed source differs from its frozen release manifest.')
    counts = prep['at_preparation']
    require(counts.get('new_parts', counts.get('new')) == len(plan['parts']) and
            counts['batch_folders'] == counts['native_instances'] == 0 and
            prep['source_manifest_sha256'] == plan['source_manifest_sha256'] == sha(plan['manifest']),
            'Preparation receipt must record a fresh comparison and the frozen source manifest.')
    return {'git_commit': receipt['git_commit'], 'code_manifest_sha256': sha(manifest),
            'release_receipt_sha256': sha(folder / 'release_receipt.json'),
            'preparation_receipt_sha256': sha(folder / 'preparation_receipt.json')}


def population(plan, work):
    from tools.batch_chains import frozen_bundle, part_routes
    from handoff.physician_sheet import read_answers

    original = read(plan['manifest'])['cases']
    source = {row['case_id']: row for row in original}
    require(len(source) == len(original) == 100 and len(plan['parts']) == 12, 'Expected 100 ED cases and 12 native partitions.')
    keys, patients, groups, routes = set(), set(), Counter(), Counter()
    ports = set()
    model_configuration = None
    endpoint_groups = Counter()
    for index, part in enumerate(plan['parts'], 1):
        name, route = part['part'], part['route']
        require(name == f'p{index}' and part['first_batch'] == f"{plan['tag']}_{name}" and
                part['bundle'] == f"inputs-{plan['tag']}-{name}" and part['port'] not in ports,
                'Partition identities or native gateway assignments changed.')
        ports.add(part['port'])
        folder = work / part['bundle']
        base = part_routes([('p1', route['provider'], route['data_policy'])], 1)['p1']
        profile = read(base['provider'])
        require(provider_profile.is_loopback(base['endpoint']) and provider_profile.is_explicit(profile)
                and profile.get('local_runtime') == 'vllm',
                'The study requires an explicit endpoint-scoped local provider.')
        settings = {key: value for key, value in profile.items() if key not in {'endpoint', 'credential_scope'}}
        require(model_configuration is None or settings == model_configuration,
                'The four local replicas must have the same model and generation settings.')
        model_configuration = settings
        policy = read(base['data_policy'])
        check_data_policy('mimic_derived', policy, base['endpoint'], formal=True)
        frozen = frozen_bundle(folder, base)
        require(all(part.get(key) == value for key, value in frozen.items()), 'Partition inputs, profile or policy changed.')
        rows = read(folder / 'manifest.json')['cases']
        require(len(rows) == part['cases'], 'Partition size changed.')
        for row in rows:
            cid, patient, group = row['case_id'], row['patient_key'], row['group']
            require(cid in source and cid not in keys and patient and patient not in patients and
                    row['data_kind'] == 'mimic_derived' and group == source[cid]['group'] and
                    (not source[cid].get('file_sha256') or source[cid]['file_sha256'] == row['file_sha256']),
                    'Each source patient and MIMIC-derived case must be present in exactly one partition.')
            keys.add(cid)
            patients.add(patient)
            groups[group] += 1
            endpoint_groups[base['endpoint'], group] += 1
        routes[base['endpoint']] += len(rows)
    require(keys == set(source) and groups == {g: 20 for g in GROUPS} and sorted(routes.values()) == [25]*4
            and all(endpoint_groups[endpoint, group] == 5 for endpoint in routes for group in GROUPS),
            'The reported study requires the full 100-case crossing and four 25-case replicas.')
    hashes = {}
    for key, var in REFS.items():
        path = Path(plan['environment'][var])
        raw = path.read_bytes()
        require(keys <= read_answers(path, content=raw).keys(), 'Evaluation reference omits study cases.')
        hashes[key] = hashlib.sha256(raw).hexdigest()
    require(len(set(hashes.values())) == 2, 'Two distinct ED evaluation references are required.')
    return hashes


def register(plan_path):
    from tools.batch_chains import Chains, write_json
    from .native_partition import NativePartitionPlan
    path = Path(plan_path).resolve()
    plan = read(path)
    work = Path(plan['environment']['TH_WORK']).resolve()
    chain = Chains(plan['tag'], work, echo=False)
    require(path == chain.dir / 'plan.json', 'Registration requires the native chain plan in its own workspace.')
    native = NativePartitionPlan(path)
    require('--quick' not in plan['configure_options'] and
            Path(plan['environment']['TH_NATIVE_BIN']).resolve() == ROOT/'simulator/deploy/openhis-native/bin',
            'Registration requires the native server deployment and a full comparison.')
    target = path.with_name(DECLARATION)
    with chain.locked_state() as state:
        require(set(state['parts']) == set(native.parts) and
                all(st['state'] == 'new' and not st.get('started') and not st.get('history') and
                    not (work / native.parts[name]['first_batch']).exists()
                    for name, st in state['parts'].items()), 'Register before any formal batch or dispatch exists.')
        evidence = release_evidence(chain.dir, plan, native.sha256)
        references = population(plan, work)
        record = {'version': VERSION, 'plan_tag': plan['tag'], 'scope': 'prospectively_registered_server_workflow_comparison',
                  'clinical_appropriateness': 'requires_separate_blinded_clinical_review',
                  'plan_sha256': native.sha256, **evidence, **references,
                  'planned_cases': 100, 'workflows_per_case': 27, 'planned_assignments': 2700}
        if target.exists():
            prior = read(target)
            require({k: v for k,v in prior.items() if k != 'registered_at_utc'} == record,
                    'An existing prospective registration cannot be changed.')
        else:
            require(not state.get('study_registration_sha256'), 'The registered study declaration is missing.')
            record['registered_at_utc'] = datetime.now(timezone.utc).isoformat()
            write_json(target, record)
        checksum = sha(target)
        require(state.get('study_registration_sha256', checksum) == checksum, 'Registered declaration hash changed.')
        state['study_registration_sha256'] = checksum
    return checksum


def pin(plan_path, part):
    path = Path(plan_path).resolve()
    declaration = path.with_name(DECLARATION)
    state_file = path.with_name('state.json')
    checksum = read(state_file).get('study_registration_sha256') if state_file.exists() else None
    if not checksum and not declaration.exists():
        return None
    require(checksum and declaration.is_file() and sha(declaration) == checksum and
            read(declaration).get('plan_sha256') == sha(path), 'Registered study declaration or plan changed.')
    return {'declaration': str(declaration), 'sha256': checksum, 'part': part}


def validated_scope(spec):
    scope = spec.get('study_comparison')
    flag = spec.get('formal_experiment')
    design = spec.get('linked_acceptance', {})
    if not scope:
        require(flag is not True and design.get('counts_as_formal_experiment') is not True,
                'Formal study status requires a registered study provenance.')
        return False
    require(flag is True and design.get('counts_as_formal_experiment') is True and
            scope.get('version') == VERSION and scope.get('plan_sha256') == (spec.get('native_partition') or {}).get('plan_sha256') and
            all(re.fullmatch('[0-9a-f]{64}', scope.get(k, '')) for k in ('plan_sha256','registration_sha256', *REFS)) and
            scope.get('planned_assignments') == 2700 and scope.get('workflows_per_case') == 27 and
            spec.get('scenario_design') == 'emergency-v3' and design.get('factorial') is True and
            design.get('quick') is False and len(design.get('profiles', ())) == 27,
            'Formal flags and frozen study provenance disagree.')
    return True


def check_report_references(spec, reference, medication_reference, *, workflow_audit=False):
    if validated_scope(spec):
        if workflow_audit and reference is None and medication_reference is None:
            return
        scope = spec['study_comparison']
        require(all(raw is not None and hashlib.sha256(raw).hexdigest() == scope[key]
                    for key, raw in zip(REFS, (reference, medication_reference), strict=True)),
                'The study report requires both original registered evaluation references.')


def check_archived_study(spec, batch, plan=None):
    """Authenticate study status against the registered plan before scoring an archived batch."""
    if validated_scope(spec):
        from .native_partition import NativePartitionPlan
        tag = spec['study_comparison']['plan_tag']
        require(isinstance(tag, str) and re.fullmatch(r'[a-z0-9_]+', tag), 'Invalid registered plan tag.')
        path = Path(plan) if plan else Path(batch).resolve().parents[2] / 'chains' / tag / 'plan.json'
        NativePartitionPlan(path).comparison_view(spec)


def bind(spec, args, config):
    from .native_partition import NativePartitionPlan
    declaration = Path(args.study_comparison).resolve()
    path = declaration.with_name('plan.json')
    binding = pin(path, args.study_part)
    require(binding == {'declaration':str(declaration),'sha256':args.study_registration_sha256,'part':args.study_part},
            'Study command disagrees with its configuration and registration.')
    plan = read(path)
    native = NativePartitionPlan(path)
    evidence = read(declaration)
    require(evidence.get('version') == VERSION and evidence['plan_sha256'] == native.sha256 and
            all(evidence.get(k) == v for k,v in release_evidence(path.parent,plan,native.sha256).items()) and
            all(evidence.get(k) == sha(plan['environment'][var]) for k,var in REFS.items()),
            'Registered release, plan or evaluation reference changed.')
    env_plan, env_part = os.environ.get('TH_COMPARISON_PLAN'), os.environ.get('TH_COMPARISON_PART')
    require(not (env_plan or env_part) or (Path(env_plan or '').resolve()==path and env_part==args.study_part),
            'Another native partition is bound in the environment.')
    part = native.parts[args.study_part]
    spec['native_partition'] = native.binding(spec, args.study_part)
    design = spec['linked_acceptance']
    profiles = linked_profiles(config['tool_models'],factorial=True,scenario_design='emergency-v3')[0]
    require(args.reader_comparison and not args.reader_quick and not args.engineering_only and
            args.his_interface in {'fhir-r4','native'} and args.capture_native and args.close_prescription_loop and
            args.verify_document_facts and args.medication_names_only and args.prescribing_diagnosis == 'own_assessment' and
            args.his_url == f"http://127.0.0.1:{part['port']}/api/app" and
            Path(args.observation_deploy).resolve() == ROOT / 'simulator/deploy/openhis-experiment' and
            Path(shutil.which('docker') or '/').resolve() ==
                (ROOT / 'simulator/deploy/openhis-native/bin/docker').resolve() and
            os.environ.get('TH_OPENHIS_PROJECT') == 'twinhospital-exp-smoke-'+part['first_batch'].replace('_','-') and
            os.environ.get('TH_OPENHIS_PORT') == str(part['port']) and
            (spec.get('native_observation') or {}).get('formal_window_frozen') is True and
            design.get('factorial') is True and design.get('max_attempts_per_unit') == 1 and
            {p['label'] for p in design['profiles']} == set(profiles) and
            all(c['data_kind'] == 'mimic_derived' for c in spec['cases']),
            'Formal comparison requires a full 27-profile native ED crossing on its frozen instance.')
    recovery = batch_recovery.is_recovery(spec)
    require((recovery and spec['batch'] != part['first_batch']) or
            (not recovery and spec['batch'] == part['first_batch'] and design['version'] == READER_DESIGN_VERSION and
             design['planned_unique_encounters'] == len(spec['cases'])*27),
            'Formal study allows only the original crossing or its interrupted-assignment recovery.')
    route = part['route']
    require(sha(route['provider'])==route['provider_sha256'] and sha(route['data_policy'])==route['data_policy_sha256'] and
            {k:v for k,v in config.items() if k not in {'key_file','data_policy'}} == read(route['provider']) and
            config.get('data_policy')==read(route['data_policy']), 'Configured provider or data policy changed.')
    spec['study_comparison'] = {**evidence,'registration_sha256':binding['sha256']}
    spec['formal_experiment'] = design['counts_as_formal_experiment'] = True
    validated_scope(spec)
    args.formal_experiment = True
