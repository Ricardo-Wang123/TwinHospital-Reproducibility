#!/usr/bin/env python3
"""Manage the isolated experiment project without touching another deployment."""
import argparse, fcntl, importlib.util, json, subprocess, sys, os, re, secrets
from contextlib import contextmanager
from functools import cache
from pathlib import Path
from tempfile import NamedTemporaryFile
HERE=Path(__file__).resolve().parent
PROJECT=os.environ.get('TH_OPENHIS_PROJECT','twinhospital-exp')
if not re.fullmatch(r'twinhospital-exp(?:-smoke-[a-z0-9-]+)?',PROJECT):
    raise ValueError('Only the isolated experiment or a dedicated smoke project is permitted')
COMPOSE=['docker','compose','-p',PROJECT,'--env-file',str(HERE/'runtime/secrets.env'),'-f',str(HERE/'compose.yaml')]

def assets():
    value=os.environ.get('TH_OPENHIS_ASSETS')
    if not value:
        raise ValueError('Set TH_OPENHIS_ASSETS to the authorized OpenHIS release directory')
    path=Path(value).expanduser().resolve()
    for name in ('openhis-seed/openhis_300_seed.dump','openhis-seed/run-upgrades.sh',
                 'openhis-seed/20-restore-openhis-seed.sh','release/health-app.jar','tools/runtime/provision.py'):
        if not (path/name).is_file():raise FileNotFoundError('Missing OpenHIS release asset: '+name)
    os.environ['TH_OPENHIS_ASSETS']=str(path)
    return path

@cache
def check_project_ownership():
    ids=subprocess.check_output(['docker','ps','-aq','--filter',f'label=com.docker.compose.project={PROJECT}'],text=True).split()
    if ids:
        current=subprocess.check_output(['docker','inspect','--format',
            '{{ index .Config.Labels "com.docker.compose.project.config_files" }}',*ids],text=True).splitlines()
        if any(Path(name).resolve()!=HERE/'compose.yaml' for name in current):
            raise RuntimeError('The experiment project name belongs to another deployment. Use its original directory.')

def ensure_secrets():
    runtime = HERE / 'runtime'
    runtime.mkdir(mode=0o700, parents=True, exist_ok=True)
    target = runtime / 'secrets.env'
    if not target.exists():
        with NamedTemporaryFile(mode='w', encoding='ascii', dir=runtime, prefix='.secrets-') as candidate:
            candidate.write(f'DB_PASSWORD={secrets.token_urlsafe(32)}\nJWT_SECRET={secrets.token_urlsafe(64)}\n')
            candidate.flush()
            os.fsync(candidate.fileno())
            try:
                # Publish a complete file exactly once, even when several projects start together.
                os.link(candidate.name, target)
            except FileExistsError:
                pass
    if target.stat().st_mode & 0o077:
        raise RuntimeError('Private secrets.env must have mode 0600')

def sql(args=None, text=None):
    check_project_ownership()
    return subprocess.run(COMPOSE+['exec','-T','postgres','psql','-X','-q','-U','postgres','-d','openhis_205_local','-v','ON_ERROR_STOP=1']+(args or []), input=text,text=True,capture_output=True,check=True)
def provision_project(account_root, fixtures):
    source=assets()
    sys.path.insert(0,str(source/'tools/runtime'))
    sp=importlib.util.spec_from_file_location('isolated_provision',source/'tools/runtime/provision.py'); mod=importlib.util.module_from_spec(sp); sp.loader.exec_module(mod)
    mod.ROOT=account_root
    mod.sql_command=lambda: COMPOSE+['exec','-T','postgres','psql','-X','-U','postgres','-d','openhis_205_local','-v','ON_ERROR_STOP=1']
    sys.argv=['provision','--daily']; mod.main()
    seed=source/'openhis-seed'
    reader_schedule=seed/'reader-schedule.sql'
    if reader_schedule.is_file():
        sql(text=reader_schedule.read_text())
    else:
        for name in ['90-live-demo.sql','94-realistic-organizations.sql','95-realistic-personas.sql','96-natural-logins.sql','97-record-display-details.sql','98-workbench-display-details.sql','99-catalog-display-details.sql','99-curated-business-scenarios.sql','99-data-integrity.sql','100-hospital-departments.sql']:
            sql(text=(seed/name).read_text())
    sql(text=(HERE/'experiment-fixtures.sql').read_text())
    for fixture in fixtures:
        sql(text=fixture.read_text())


@contextmanager
def provision_account_root():
    """Serialize the first complete provision; every isolated project still runs its own SQL."""
    accounts = HERE / 'runtime/accounts'
    accounts.mkdir(mode=0o700, parents=True, exist_ok=True)
    credentials = accounts / 'credentials.json'
    ready = accounts / '.provision-ready-v1'
    lock = accounts / '.provision.lock'
    if not ready.exists():
        fd = os.open(lock, os.O_CREAT | os.O_RDWR, 0o600)
        with os.fdopen(fd, 'rb') as guard:
            fcntl.flock(guard, fcntl.LOCK_EX)
            if not ready.exists():
                # Upstream first writes directly to credentials.json before touching the DB.
                # Its subsequent updates after committing each project's account transaction are atomic.
                pending = None
                account_root = HERE
                if not credentials.exists():
                    stage = accounts / '.bootstrap'
                    pending = stage / 'runtime/accounts/credentials.json'
                    pending.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
                    if pending.exists():
                        try:
                            json.loads(pending.read_bytes())
                        except (ValueError, UnicodeError):
                            # Only a file in our private staging area can be left half-written by
                            # the first generator. Keep it private and let upstream check its DB
                            # contains no existing identities before generating any replacements.
                            pending.rename(pending.with_name(f'.incomplete-{secrets.token_hex(12)}.json'))
                    account_root = stage
                yield account_root
                if pending is not None:
                    with pending.open('rb') as result:
                        if os.fstat(result.fileno()).st_mode & 0o077:
                            raise RuntimeError('Private credentials.json must have mode 0600')
                        os.fsync(result.fileno())
                    os.link(pending, credentials)
                    pending.unlink()
                ready.touch(mode=0o600, exist_ok=False)
                return
    if not credentials.is_file():
        raise RuntimeError('Previously provisioned accounts require their original private credentials.json')
    yield HERE


def provision(fixtures=()):
    with provision_account_root() as account_root:
        provision_project(account_root, fixtures)
    print('Isolated role identities and daily synthetic schedule ready; existing desktop runtime untouched.')
def main():
    p=argparse.ArgumentParser()
    p.add_argument('action',choices=['up','status','provision','catalog-v2','stop'])
    p.add_argument('--fixture',action='append',type=Path,default=[])
    a=p.parse_args()
    if a.fixture and (a.action!='provision' or any(not path.is_file() for path in a.fixture)):
        p.error('--fixture requires provision and an existing SQL file')
    assets(); check_project_ownership(); ensure_secrets()
    if a.action=='up':subprocess.run(COMPOSE+['up','-d','--wait','postgres','backend','gateway'],check=True)
    elif a.action=='status':subprocess.run(COMPOSE+['ps'],check=True)
    elif a.action=='provision':provision(a.fixture)
    elif a.action=='catalog-v2':
        sql(text=(HERE/'outpatient_catalogue'/'base_products.sql').read_text())
        print('Versioned SIM catalogue v2 added only to twinhospital-exp; v1 rows unchanged.')
    elif a.action=='stop':subprocess.run(COMPOSE+['stop'],check=True)
if __name__=='__main__':main()
