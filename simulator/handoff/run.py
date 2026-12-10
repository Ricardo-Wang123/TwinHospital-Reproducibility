"""Check, start, audit and report a frozen TwinHospital experiment.

An existing batch is never resumed or overwritten. Outpatient batches can run an audited recovery plan.
An interrupted ED comparison is closed, its OpenHIS instance reconciled if the batch left it quarantined
(native_reconcile.py), then a new recovery batch reruns only its assignments that never produced a final
result (sandbox/experiments/linked/batch_recovery.py).
"""

import argparse
from collections import Counter
from datetime import datetime, timezone
import fcntl
from getpass import GetPassWarning, getpass
from hashlib import sha256
import json
import os
from pathlib import Path
import re
from shutil import disk_usage
import subprocess
import sys
import tempfile
import warnings
from urllib.parse import urlsplit
from urllib.request import ProxyHandler, build_opener

from sandbox.experiments.linked.native_his import isolated_port
from sandbox.experiments.linked.scenario_design import DESIGNS, EMERGENCY_DESIGNS as ED_DESIGNS

ROOT = Path(__file__).resolve().parents[1]
CHECKOUT = ROOT.parent


def read(path):
    return json.loads(path.read_bytes())


class RunConfig:
    def __init__(self, path):
        self.base = path.resolve().parent
        self.fields = read(path)
        self.mode = self.fields['mode']
        if self.mode not in {'linked', 'comparison', 'factorial', 'heldout', 'recover', 'repeat'}:
            raise ValueError('Unsupported run mode.')
        self.his_interface = self.fields.get('his_interface', 'native')
        if self.his_interface not in {'native', 'fhir-r4', 'wst-846', 'fhir-r4+wst-8468'}:
            raise ValueError('Unsupported HIS interface.')
        self.name = self.fields['batch']
        self.scenario_design = self.fields.get('scenario_design')
        if self.fields.get('frozen_runtime'):
            raise ValueError('Frozen-runtime configurations are no longer supported.')
        if self.scenario_design not in DESIGNS:
            raise ValueError('Unsupported scenario design.')
        if self.scenario_design in ED_DESIGNS and self.mode == 'recover':
            raise ValueError('A paid outpatient recovery plan cannot resume an ED encounter.')
        if not re.fullmatch('[A-Za-z0-9_-]{1,90}', self.name):
            raise ValueError('Invalid batch name.')
        port = isolated_port()
        self.his_url = self.fields.get('his_url', f'http://127.0.0.1:{port}/api/app')
        his = urlsplit(self.his_url)
        if (his.scheme != 'http' or his.hostname != '127.0.0.1' or his.path != '/api/app'
                or his.username or his.query or his.fragment or his.port != port):
            raise ValueError(f'The HIS URL must be http://127.0.0.1:{port}/api/app.')

    def path(self, key, default=None):
        value = self.fields.get(key, default)
        if value is None:
            raise ValueError(f'Missing private configuration field: {key}')
        return (self.base / Path(value).expanduser()).resolve()

    @property
    def batch(self):
        return self.path('batches') / self.name

    @property
    def deploy(self):
        return self.path('deploy', ROOT / 'deploy/openhis-experiment')

    @property
    def runtime(self):
        return ROOT

    @property
    def credentials(self):
        return self.path('his_credentials', self.deploy / 'runtime/accounts/credentials.json')

    def command(self, provider):
        command = [sys.executable, '-m', 'sandbox.experiments.linked.run_batch',
                   '--manifest', self.path('manifest'), '--provider-config', provider,
                   '--budget-ledger', self.path('ledger'), '--model-evidence', self.path('model_evidence'),
                   '--batch', self.name, '--output', self.path('batches'),
                   '--catalog', self.path('catalog', self.deploy / 'catalog_mapping.json'),
                   '--diagnosis-catalog', self.path('diagnosis_catalog', self.deploy / 'diagnosis_mapping.json'),
                   '--his-credentials', self.credentials, '--his-url', self.his_url,
                   '--workers', str(self.fields.get('workers', 1)), '--close-prescription-loop']
        command += ['--scenario-design', self.scenario_design, '--his-interface', self.his_interface]
        if self.fields.get('medication_names_only'):
            command += ['--medication-names-only']
        if self.fields.get('prescribing_diagnosis'):
            command += ['--prescribing-diagnosis', self.fields['prescribing_diagnosis']]
        if self.fields.get('verify_document_facts'):
            command += ['--verify-document-facts']
        if self.fields.get('historical_examples'):
            command += ['--historical-examples', self.path('historical_examples'),
                        '--history-library-sha256', self.fields['history_library_sha256']]
        if self.fields.get('uncapped') is True:
            command += ['--uncapped-budget']
        if self.mode in {'comparison', 'factorial', 'heldout', 'recover', 'repeat'}:
            command += ['--capture-native', '--observation-deploy', self.deploy,
                        '--workflow-policy', self.path('workflow_policy'),
                        '--acceptance-patients-per-disease', str(self.fields.get('patients_per_disease', 2)),
                        '--acceptance-factorial']
        if self.mode == 'repeat':
            command += ['--mode', 'linked-acceptance', '--engineering-only', '--acceptance-attempts', '1',
                        '--assignment-plan', self.path('assignment_plan')]
        elif self.mode in {'factorial', 'recover'}:
            command += ['--mode', 'linked-acceptance', '--engineering-only', '--acceptance-attempts',
                        str(self.fields.get('acceptance_attempts', 3))]
        elif self.mode == 'comparison':
            command += ['--mode', 'linked-acceptance', '--reader-comparison', '--acceptance-attempts', '1']
            if registration := self.fields.get('study_comparison'):
                command += ['--study-comparison', registration['declaration'],
                            '--study-registration-sha256', registration['sha256'], '--study-part', registration['part']]
            else:
                command += ['--engineering-only']
            if self.fields.get('assignment_plan'):
                command += ['--assignment-plan', self.path('assignment_plan')]
            if self.fields.get('quick'):
                command += ['--reader-quick']
        elif self.mode == 'heldout':
            command += ['--mode', 'linked-acceptance', '--engineering-only',
                        '--independent-crossed', '--acceptance-attempts', '1',
                        '--exclude-development-manifest', self.path('development_manifest')]
        else:
            command += ['--mode', 'linked', '--engineering-only']
        if self.mode == 'recover':
            command += ['--acceptance-recovery-plan', self.path('recovery_plan')]
        return [str(x) for x in command]


def require_private_location(path, message):
    """Accept a path outside the repository checkout, or inside it only where Git ignores it."""
    path = Path(path).resolve()
    if not path.is_relative_to(CHECKOUT):
        return
    try:
        ignored = subprocess.run(['git', '-C', CHECKOUT, 'check-ignore', '--quiet', '--', path]).returncode == 0
    except OSError:
        ignored = False
    if not ignored:
        raise ValueError(message)


def save_key(path):
    require_private_location(path, 'Store the API key outside the checkout or in a Git-ignored path.')
    with warnings.catch_warnings():
        warnings.simplefilter('error', GetPassWarning)
        try:
            key = getpass('API key（输入不会显示）: ').strip()
        except GetPassWarning:
            raise ValueError('Use an interactive terminal for hidden API key entry.') from None
    if not key or any(c.isspace() for c in key):
        raise ValueError('Enter a single nonempty API key.')
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    with tempfile.NamedTemporaryFile(dir=path.parent, prefix='.key-', suffix='.key', delete=False, mode='w') as stream:
        tmp = Path(stream.name)
        stream.write(key + '\n')
    os.replace(tmp, path)
    print('API key saved locally with mode 0600.')


def require_private_file(path):
    if not path.is_file() or path.stat().st_mode & 0o077:
        raise ValueError(f'A local file with mode 0600 is required: {path.name}')


def filesystem_free_gib(path):
    directory = next(parent for parent in (path, *path.parents) if parent.exists())
    return round(disk_usage(directory).free / 2**30, 2)


def heldout_evidence_capacity(config, assignments):
    profile_path = config.fields.get('storage_profile')
    if not profile_path:
        return {'storage_free_gib': {name: filesystem_free_gib(config.path(name))
                                     for name in ('batches', 'model_evidence')}}
    profile = read(config.path('storage_profile'))
    archived = profile['allocated_bytes']
    reference_count = profile['verified_paid']
    requirements = {'batches': archived['terminal_attempts'] + archived['native_observation'],
                    'model_evidence': archived['model_evidence']}
    volumes = {}
    free_by_destination = {}
    for name, observed_bytes in requirements.items():
        path = config.path(name)
        directory = next(parent for parent in (path, *path.parents) if parent.exists())
        device = directory.stat().st_dev
        if device not in volumes:
            volumes[device] = {'destinations': [], 'free': disk_usage(directory).free, 'required': 0}
        volume = volumes[device]
        destination = 'batch_files' if name == 'batches' else name
        volume['destinations'].append(destination)
        volume['required'] += (observed_bytes * assignments + reference_count - 1) // reference_count
        free_by_destination[destination] = round(volume['free'] / 2**30, 2)
    groups = [{'destinations': volume['destinations'],
               'free_gib': round(volume['free'] / 2**30, 2),
               'estimated_evidence_gib': round(volume['required'] / 2**30, 2),
               'shortfall_gib': round(max(0, volume['required'] - volume['free']) / 2**30, 2)}
              for volume in volumes.values()]
    return {'storage_free_gib': free_by_destination, 'storage_volumes': groups,
            'projected_evidence_fits': all(row['free'] >= row['required'] for row in volumes.values())}


def preflight(config, command, log_path, *, enforce_capacity=False):
    output = subprocess.run([*command, '--dry-run'], cwd=config.runtime, text=True, capture_output=True)
    if output.returncode:
        log_path.write_text(output.stderr, encoding='utf-8')
        raise ValueError(f'Runner preflight failed; see private log {log_path}.')
    receipt = json.loads(output.stdout)
    spec = receipt['specification']
    recovery = spec.get('engineering_recovery')
    result = {'batch': config.name, 'mode': config.mode, 'input_cases': len(spec['cases']),
              'role_model': spec['models']['role_model'], 'tool_models': spec['models']['tool_models'],
              'his_interface': config.his_interface,
              'new_model_calls': 0, 'new_his_writes': 0}
    if recovery:
        result['retained_paid'] = recovery['retained_verified_paid']
        result['unpaid_to_dispatch'] = recovery['new_assignment_count']
    if spec.get('linked_acceptance'):
        result['planned_encounters'] = spec['linked_acceptance']['planned_unique_encounters']
    if config.mode == 'heldout':
        result.update(heldout_evidence_capacity(config, result['planned_encounters']))
        log_path.with_name('preflight.json').write_text(output.stdout, encoding='utf-8')
    print(json.dumps(result, ensure_ascii=False), flush=True)
    if enforce_capacity and result.get('projected_evidence_fits') is False:
        raise ValueError('Insufficient free space for the estimated held-out evidence. '
                         'Place the outputs on a volume with enough capacity before launching.')
    return spec


def verify_his(config):
    require_private_file(config.credentials)
    origin = config.his_url.removesuffix('/api/app')
    for path in ('/api/health', '/actuator/health'):
        try:
            with build_opener(ProxyHandler({})).open(origin + path, timeout=10) as response:
                payload = json.load(response)
                status = payload.get('status') or (payload.get('data') or {}).get('status')
                if response.status == 200 and status == 'UP':
                    return
        except Exception:
            continue
    raise ValueError('The isolated OpenHIS health check did not return UP.')


def provision_his(config):
    manage = config.deploy / 'manage.py'
    fixtures = [config.base / path for path in config.fields.get('native_fixtures', [])]
    if any(not path.is_file() for path in fixtures):
        raise ValueError('A configured native fixture is missing.')
    subprocess.run([sys.executable, manage, 'up'], check=True)
    command = [sys.executable, manage, 'provision']
    for fixture in fixtures:
        command.extend(('--fixture', fixture))
    subprocess.run(command, check=True)
    if config.mode in {'comparison', 'factorial', 'heldout', 'repeat'}:
        from sandbox.experiments.linked.native_observation import IsolatedObservationDB

        database = IsolatedObservationDB(config.deploy)
        installed = database.sql("SELECT to_regclass('th_observation_v1.control') IS NOT NULL;") == 't'
        if not installed or database.sql("SELECT count(*) FROM th_observation_v1.control WHERE singleton;") != '1':
            database.install()
    verify_his(config)


def verify_routes(config, provider, provider_file, receipt, *, recover=True):
    from sandbox.experiments.linked.provider import BudgetLedger

    models = list(dict.fromkeys([provider['role_model'], *provider['tool_models'].values()]))
    ledger = BudgetLedger(config.path('ledger'), cap_cny=None if config.fields.get('uncapped') is True else 1000)
    if ledger.summary()['new_requests_stopped'] and not ledger.summary()['provider_unavailable']:
        raise ValueError('The cost ledger has a non-provider stop. Inspect it before launching.')
    command = [sys.executable, 'tools/probe_linked_provider_recovery.py', '--config', str(provider_file),
               '--ledger', str(config.path('ledger')), '--model-evidence', str(config.path('model_evidence')),
               '--output', str(receipt), '--run-id', config.name + '-health']
    if config.fields.get('uncapped') is True:
        command += ['--uncapped-budget']
    for model in models:
        command += ['--model', model]
    output = subprocess.run(command, cwd=config.runtime, capture_output=True, text=True)
    path = receipt / 'summary.json'
    if not path.is_file():
        (receipt.parent / 'probe-error.log').write_text(output.stderr, encoding='utf-8')
        raise ValueError('Provider probe did not finish. Inspect its private receipt folder.')
    report = read(path)
    rows = report['rows']
    print(json.dumps({'nonclinical_probes': [{k: row[k] for k in ('model','status','http_status') if k in row}
                                           for row in rows]}, ensure_ascii=False), flush=True)
    if output.returncode or len(rows) != len(models) or any(row['status'] != 'completed' for row in rows):
        if any(row.get('http_status') == 401 for row in rows):
            raise ValueError('The provider rejected the API credential (HTTP 401). Dispatch is blocked.')
        raise ValueError('At least one configured model route failed. No cases were dispatched.')
    if recover and ledger.summary()['provider_unavailable']:
        ledger.recover_provider(recovery_id=receipt.parent.name, config_sha256=sha256(provider_file.read_bytes()).hexdigest(),
                                probes_by_model={row['model']: row['request_id'] for row in rows},
                                evidence={'probe_receipt_sha256': sha256(path.read_bytes()).hexdigest()}, config=provider)


def audit_directory(config):
    return config.path('audit_output', config.path('batches') / (config.name + '_audit'))


def audit(config, observe):
    output = audit_directory(config)
    output.mkdir(mode=0o700, parents=True, exist_ok=False)
    command = [sys.executable, 'tools/audit_linked_workflows.py', '--batch-dir', str(config.batch),
               '--public-dir', str(output / 'content_minimized'), '--private-path', str(output / 'audit.private.json'),
               '--deployment-dir', str(config.deploy), '--catalog',
               str(config.path('catalog', config.deploy / 'catalog_mapping.json'))]
    if observe:
        verify_his(config)
        command += ['--observe-native']
    with (output/'audit.log').open('x') as log:
        subprocess.run(command, cwd=ROOT, stdout=log, stderr=subprocess.STDOUT, check=True)
    print(f'Audit stored locally: {output}')


def status(config):
    path = config.batch / 'batch_summary.json'
    if not path.is_file():
        print(json.dumps({'batch': config.name, 'status': 'no_closed_summary'}))
        return
    report = read(path)
    rows = [r for case in report['cases'] for r in case.get('attempts', {}).values()]
    endpoint = 'signed_ed_record_orders_and_disposition' if config.scenario_design in ED_DESIGNS else 'verified_payment'
    if config.fields.get('medication_names_only'):
        from sandbox.experiments.linked.medication_names import ENDPOINT

        endpoint = ENDPOINT
    print(json.dumps({'batch': config.name, 'assignment_statuses': dict(Counter(row['status'] for row in rows)),
                      'runtime_native_complete': sum(row.get('native_complete') is True for row in rows),
                      'stopped_provider': report.get('stopped_provider'),
                      'native_observation_status': (report.get('native_observation') or {}).get('status'),
                      'endpoint': endpoint}, ensure_ascii=False))


# Run-configuration paths that a recovery configuration reads from the source configuration.
# The budget ledger is shared, so the cost cap covers the source batch and all its recoveries.
SHARED_PATH_FIELDS = ('manifest', 'provider_config', 'key_file', 'openhis_assets', 'deploy', 'his_credentials',
                      'historical_examples', 'development_manifest', 'catalog', 'diagnosis_catalog',
                      'clinical_catalogue', 'ledger')
# Each recovery batch writes its own model evidence, batches and launcher state.
FRESH_FIELDS = {'batches': 'batches', 'model_evidence': 'model_calls', 'launcher_state': 'handoff_runs'}


def plan_recovery(config, batch_name, output, amendment=None):
    """Write a run configuration whose batch reruns the closed batch's unfinished assignments.

    With ``amendment``, the batch runs under that registered code change and also reruns the
    assignments the change could have altered.
    """
    from sandbox.experiments.linked.batch_recovery import build_plan
    from sandbox.experiments.linked.campaign import validate_window

    if (config.mode != 'comparison' or config.scenario_design not in ED_DESIGNS
            or not config.fields.get('medication_names_only')):
        raise ValueError('Recovery batches apply to ED medication-name comparisons.')
    if not re.fullmatch('[A-Za-z0-9_-]{1,90}', batch_name) or batch_name == config.name:
        raise ValueError('Give the recovery batch a new safe name.')
    plan = build_plan(config.batch, amendment=amendment)
    fields = {key: value for key, value in config.fields.items()
              if key not in {'launcher_state', 'audit_output', 'assignment_plan'}}
    for key in SHARED_PATH_FIELDS:
        if key in fields:
            fields[key] = str(config.path(key))
    fields['native_fixtures'] = [str((config.base / Path(path).expanduser()).resolve())
                                 for path in fields.get('native_fixtures', [])]
    fields.update(FRESH_FIELDS, batch=batch_name, workflow_policy='workflow.local.json',
                  assignment_plan='assignment_plan.json')
    window = read(config.path('workflow_policy'))
    submission = window['submission_window']
    length = (datetime.fromisoformat(submission['closes_at'].replace('Z', '+00:00'))
              - datetime.fromisoformat(submission['opens_at'].replace('Z', '+00:00')))
    now = datetime.now(timezone.utc)
    window['frozen_at'] = now.isoformat()
    submission.update(opens_at=now.isoformat(), closes_at=(now + length).isoformat())
    validate_window(window, workers=fields['workers'], now=now, scenario_design=config.scenario_design)
    target = output.resolve()
    require_private_location(target, 'Keep the recovery configuration, which receives traces of credentialed '
                             'cases, outside the checkout or in a Git-ignored path.')
    target.mkdir(parents=True, mode=0o700)
    for name, value in (('workflow.local.json', window), ('assignment_plan.json', plan), ('run.local.json', fields)):
        (target / name).write_text(json.dumps(value, ensure_ascii=False, indent=2) + '\n', encoding='utf-8')
    RunConfig(target / 'run.local.json')
    print(json.dumps({'recovery_config': str(target / 'run.local.json'), 'source_batch': config.name,
                      'batch': batch_name, 'rerun_assignments': plan['planned_assignments'],
                      'rerun_reasons': plan['rerun_reasons'], 'kept_final_statuses': plan['kept_final_statuses'],
                      'seeded_intake_reports': len(plan['shared_intake_reports']),
                      'code_amendment': (plan.get('code_amendment') or {}).get('id')}, ensure_ascii=False))


def main():
    os.umask(0o077)
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--config', type=Path, required=True)
    actions = parser.add_subparsers(dest='action', required=True)
    actions.add_parser('check', help='Validate inputs and recoverable assignments without case dispatch.')
    actions.add_parser('set-key', help='Save a key in the local configured 0600 file.')
    actions.add_parser('probe', help='Send nonclinical model health probes without provisioning or dispatch.')
    actions.add_parser('provision', help='Start isolated OpenHIS and apply this input bundle’s fixtures.')
    actions.add_parser('status', help='Show closed-batch counts without printing case data.')
    actions.add_parser('close', help='Write the summary of a batch whose runner exited without one '
                       '(power loss, crash or kill). Dispatches nothing.')
    actions.add_parser('reconcile', help='Release the OpenHIS instance a closed batch left quarantined, only when '
                       'no unresolved request left a native effect. Dispatches nothing.')
    recovery_parser = actions.add_parser('plan-recovery', help='Prepare a new ED run configuration whose batch '
                                         'reruns the closed batch’s assignments that have no final result.')
    recovery_parser.add_argument('--batch', required=True, help='Name of the new recovery batch.')
    recovery_parser.add_argument('--output', required=True, type=Path,
                                 help='New directory for the recovery run configuration.')
    from sandbox.experiments.linked.batch_recovery import AMENDMENTS
    recovery_parser.add_argument('--amendment', choices=sorted(AMENDMENTS),
                                 help='Run the recovery batch under this registered code change, and also rerun '
                                      'the assignments the change could have altered.')
    launch = actions.add_parser('run', help='Preflight by default; use --execute to launch.')
    launch.add_argument('--execute', action='store_true')
    audit_parser = actions.add_parser('audit', help='Check the closed batch; output stays local. An ED batch gets its '
                                      'report without a reference; an outpatient batch gets the workflow audit.')
    audit_parser.add_argument('--observe-native', action='store_true',
                              help='Also read the isolated OpenHIS instance and compare it with the recorded read-backs.')
    report_parser = actions.add_parser('report', help='Summarize the closed batch, scored against --reference if given.')
    report_parser.add_argument('--output', type=Path)
    report_parser.add_argument('--reference', type=Path, help='Private ED reference produced during case preparation.')
    report_parser.add_argument('--medication-reference', type=Path,
                               help='Clinician medication form (.xlsx or .json) used for medication-name scoring '
                                    'alongside --reference.')
    report_parser.add_argument('--partition-plan', type=Path,
                               help='Frozen native plan for a complete emergency-v3 cross-endpoint merge.')
    report_parser.add_argument('--merge', type=Path, action='append', metavar='CONFIG',
                               help='Run configuration of another part of the same ED medication-name comparison, '
                                    'each with its own cases; repeat for each part. Needs --output.')
    args = parser.parse_args()
    cfg = RunConfig(args.config)
    if 'openhis_assets' in cfg.fields:
        os.environ['TH_OPENHIS_ASSETS'] = str(cfg.path('openhis_assets'))
    if args.action == 'provision':
        return provision_his(cfg)
    if args.action == 'set-key':
        return save_key(cfg.path('key_file'))
    if args.action == 'plan-recovery':
        return plan_recovery(cfg, args.batch, args.output, amendment=args.amendment)
    if args.action == 'reconcile':
        from .native_reconcile import reconcile
        return reconcile(cfg)
    if getattr(args, 'partition_plan', None) and not getattr(args, 'merge', None):
        raise ValueError('--partition-plan requires a merged report.')
    if getattr(args, 'merge', None) and not (cfg.scenario_design in ED_DESIGNS
                                             and cfg.fields.get('medication_names_only')):
        raise ValueError('--merge applies only to ED medication-name comparisons.')
    if cfg.scenario_design in ED_DESIGNS and args.action in {'audit', 'report'}:
        from .emergency_results import write_report
        if args.action == 'audit' and args.observe_native:
            from .emergency_results import verify_live
            verify_live(cfg)
        manifest = read(cfg.path('manifest'))
        med_ref = getattr(args, 'medication_reference', None)
        if cfg.fields.get('medication_names_only'):
            from .medication_name_results import write_medication_name_report, write_merged_medication_name_report

            if getattr(args, 'merge', None):
                if args.output is None:
                    raise ValueError('Give --output for a merged report, apart from each part\'s own results.')
                parts = [cfg, *(RunConfig(path) for path in args.merge)]
                return write_merged_medication_name_report(
                    [(part.batch, read(part.path('manifest'))['cases']) for part in parts],
                    getattr(args, 'reference', None), args.output, medication_reference_path=med_ref,
                    partition_plan=args.partition_plan)
            return write_medication_name_report(cfg.batch, manifest['cases'], getattr(args, 'reference', None),
                getattr(args, 'output', None) or cfg.base / 'ed_results',
                medication_reference_path=med_ref, workflow_audit=args.action == 'audit')
        if med_ref is not None:
            raise ValueError('--medication-reference applies only to medication-name runs.')
        return write_report(cfg.batch, manifest['cases'], getattr(args, 'reference', None),
                            getattr(args, 'output', None) or cfg.base / 'ed_results')
    if args.action == 'audit':
        return audit(cfg, args.observe_native)
    if args.action == 'status':
        return status(cfg)
    if args.action == 'report':
        from .reader_report import write_report

        if cfg.mode not in {'comparison', 'heldout', 'repeat'}:
            raise ValueError('Use a reader comparison or held-out batch for this report.')
        results_name = 'heldout_results' if cfg.mode == 'heldout' else 'reader_results'
        return write_report(cfg.batch, audit_directory(cfg) / 'audit.private.json',
                            args.output or cfg.base / results_name)
    live = args.action == 'run' and args.execute
    state = cfg.path('launcher_state', cfg.path('ledger').parent / 'handoff_runs')
    stamp = datetime.now(timezone.utc).strftime('%Y%m%dT%H%M%S%fZ')
    session = state / f'{cfg.name}_{stamp}'
    session.mkdir(parents=True, exist_ok=False, mode=0o700)
    provider = read(cfg.path('provider_config'))
    provider['key_file'] = str(cfg.path('key_file'))
    provider_file = session / 'provider.local.json'
    provider_file.write_text(json.dumps(provider, ensure_ascii=False) + '\n', encoding='utf-8')
    command = cfg.command(provider_file)
    if not live and args.action not in {'probe', 'close'}:
        preflight(cfg, command, session/'preflight.log')
        return

    with (state / 'dispatch.lock').open('a') as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        if args.action == 'probe':
            require_private_file(cfg.path('key_file'))
            return verify_routes(cfg, provider, provider_file, session/'probe', recover=False)
        if args.action == 'close':
            if not cfg.batch.is_dir() or (cfg.batch / 'batch_summary.json').exists():
                raise ValueError('Only an existing batch without a closing summary can be closed.')
            with (session / 'close.log').open('x') as log:
                subprocess.run([*command, '--close-interrupted'], cwd=cfg.runtime, stdout=log,
                               stderr=subprocess.STDOUT, check=True)
            print(f'Batch closed. Private log: {session / "close.log"}', flush=True)
            return status(cfg)
        if cfg.batch.exists():
            raise ValueError('Destination batch exists. Use a new audited recovery batch; never overwrite existing runs.')
        preflight(cfg, command, session/'preflight.log', enforce_capacity=True)
        require_private_file(cfg.path('key_file'))
        verify_his(cfg)
        if cfg.mode in {'comparison','recover','factorial','heldout','repeat'}:
            from sandbox.experiments.linked.campaign import admission_status
            from sandbox.experiments.linked.native_observation import IsolatedObservationDB

            if admission_status(read(cfg.path('workflow_policy'))) != 'open':
                raise ValueError('The configured dispatch window is not open.')
            db = IsolatedObservationDB(cfg.deploy)
            if db.sql("SELECT to_regclass('th_observation_v1.control') IS NOT NULL;") == 't':
                control = db.control()
                if control.get('session_id') or control.get('quarantined'):
                    raise ValueError('Another observation session owns the instance, or it is quarantined.')
        verify_routes(cfg, provider, provider_file, session/'probe')
        print(f'Running the frozen batch. Private log: {session / "execution.log"}', flush=True)
        with (session / 'execution.log').open('x') as log:
            subprocess.run(command, cwd=cfg.runtime, stdout=log, stderr=subprocess.STDOUT, check=True)
        if not (cfg.batch/'batch_summary.json').is_file():
            raise ValueError('Batch closed without a summary; inspect its private log.')
        print(f'Batch summary: {cfg.batch / "batch_summary.json"}', flush=True)


if __name__ == '__main__':
    try:
        main()
    except (ValueError, OSError, subprocess.CalledProcessError) as error:
        print(f'{type(error).__name__}: {error}', file=sys.stderr)
        raise SystemExit(1)
