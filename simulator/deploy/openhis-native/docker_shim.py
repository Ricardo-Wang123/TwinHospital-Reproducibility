#!/usr/bin/python3
"""Docker-free stand-in for the Docker calls that the OpenHIS experiment deployment makes.

Some hosts (for example a GPU server that is itself a container) have no Docker. This script
answers exactly the commands that `simulator/deploy/openhis-experiment/manage.py` and
`native_observation.py` issue, and runs the same three services natively: PostgreSQL 16, the
OpenHIS backend jar on Java 17 and an nginx gateway built from `proxy.conf`. The backend command
and environment come from `compose.yaml`. Every service listens on 127.0.0.1 only. Any other
command fails with exit status 2.

Supported:
  docker compose -p P --env-file F -f compose.yaml up -d --wait postgres backend gateway
  docker compose ... ps [-q postgres]
  docker compose ... stop
  docker compose ... exec -T postgres psql ARGS...
  docker ps -aq --filter label=com.docker.compose.project=P
  docker inspect --format '{{ index .Config.Labels "com.docker.compose.project.config_files" }}' ID...

`bin/docker` answers the docker ps, docker inspect and compose exec psql calls that native observation
makes around every SQL statement itself, and runs this file for everything else; put that folder first
on PATH. See README.md beside this file.
"""
import json
import os
import re
import sys
from pathlib import Path

# PostgreSQL refuses to run as root, so the state lives where its account can traverse:
# project folders 0711 owned by root, pgdata and pglog 0700 owned by that account.
STATE = Path(os.environ.get('TH_NATIVE_STATE', '/srv/twinhospital-native/projects'))
PGBIN = Path(os.environ.get('TH_NATIVE_PGBIN', '/usr/lib/postgresql/16/bin'))
PG_USER = os.environ.get('TH_NATIVE_PG_USER', 'thpg')
# nginx workers drop root; they need only the loopback ports and their temp folders.
GATEWAY_USER = os.environ.get('TH_NATIVE_GATEWAY_USER', 'www-data')
DB = 'openhis_205_local'
SERVICES = ('postgres', 'backend', 'gateway')
PROJECT_NAME = r'twinhospital-exp(?:-smoke-[a-z0-9-]+)?'
CONTAINER_JAR = '/app/health-app.jar'


def fail(message, code=2):
    print(f'docker (native stand-in): {message}', file=sys.stderr)
    sys.exit(code)


def port_free(port):
    import socket
    with socket.socket() as s:
        # The services set SO_REUSEADDR, so a port whose old connections are in TIME_WAIT is free for them.
        s.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        try:
            s.bind(('127.0.0.1', port))
        except OSError:
            return False
    return True


def alive(pid_file, marker):
    """The pid in pid_file while that process is still the service: its command line names marker.

    A pid file left behind by a crash or a container restart can name a pid that now belongs to
    another user's process; that pid is never reported, so it is never signalled.
    """
    try:
        pid = int(Path(pid_file).read_text().split()[0])
        cmdline = Path(f'/proc/{pid}/cmdline').read_bytes().replace(b'\0', b' ').decode(errors='replace')
    except (OSError, ValueError, IndexError):
        return None
    return pid if marker in cmdline else None


class Project:
    def __init__(self, name):
        if not re.fullmatch(PROJECT_NAME, name):
            fail('only twinhospital-exp projects are managed here')
        self.name, self.dir = name, STATE / name
        self.meta_file = self.dir / 'project.json'
        self.meta = json.loads(self.meta_file.read_text()) if self.meta_file.exists() else {}

    def save(self):
        self.dir.mkdir(mode=0o711, parents=True, exist_ok=True)
        os.chmod(self.dir, 0o711)
        # project.json, plus one-line copies of the two fields that the shell path in bin/docker reads.
        files = {'project.json': json.dumps(self.meta, indent=1),
                 'config_file': f"{self.meta.get('config_file', '')}\n",
                 'pg_port': f"{self.meta.get('pg_port', '')}\n"}
        for name, text in files.items():
            tmp = self.dir / (name + '.tmp')
            tmp.write_text(text)
            tmp.replace(self.dir / name)

    # Ids are stable strings, so manage.py can pass them back to inspect.
    def cid(self, service):
        return f'native-{self.name}-{service}'

    def running(self, service):
        # Each service's command line names its own folder in this project: pgdata, backend/tmp, nginx.
        if service == 'postgres':
            return alive(self.dir / 'pgdata' / 'postmaster.pid', str(self.dir / 'pgdata'))
        folder = {'backend': 'backend/tmp', 'gateway': 'nginx'}[service]
        return alive(self.dir / f'{service}.pid', str(self.dir / folder))

    def pg_env(self, secrets=None):
        """With secrets, over TCP with the password, as the compose services connect. Without, over the
        Unix socket in pgdata, where local connections are trusted, as psql in the container connects."""
        env = {**os.environ, 'PGPORT': str(self.meta['pg_port']), 'PGUSER': 'postgres', 'PGDATABASE': DB,
               'TZ': 'Asia/Shanghai'}
        if secrets is None:
            env.pop('PGPASSWORD', None)
            env['PGHOST'] = str(self.dir / 'pgdata')
        else:
            env.update(PGHOST='127.0.0.1', PGPASSWORD=secrets['DB_PASSWORD'])
        return env


def read_env_file(path):
    values = {}
    for line in Path(path).read_text().splitlines():
        if '=' in line and not line.lstrip().startswith('#'):
            key, value = line.split('=', 1)
            values[key.strip()] = value.strip()
    for key in ('DB_PASSWORD', 'JWT_SECRET'):
        if not values.get(key):
            fail(f'{key} missing from the env file')
    return values


def assets():
    path = Path(os.environ.get('TH_OPENHIS_ASSETS', '')).expanduser()
    if not (path / 'release/health-app.jar').is_file():
        fail('TH_OPENHIS_ASSETS does not hold release/health-app.jar')
    return path.resolve()


def ports(gateway_port):
    """Gateway port 28000+n uses PostgreSQL 26000+n and backend 27000+n.

    All three stay below 32768, outside Linux's default ephemeral range (32768-60999). An outgoing connection can
    take a port inside that range after the free-port check and before the service binds it. On a host with a few
    thousand open sockets, that broke 6 of 30 setups when the services used 41000+n and 42000+n.
    """
    offset = gateway_port - 28000
    if not 0 < offset < 1000:
        fail('TH_OPENHIS_PORT must be in 28001-28999')
    return 26000 + offset, 27000 + offset


def backend_spec(compose_file, jar, port, secrets, pg_port):
    """The compose backend command and environment, bound to loopback and the native services."""
    try:
        spec = json.loads(Path(compose_file).read_text())['services']['backend']
        command, environment = list(spec['command']), dict(spec['environment'])
    except (ValueError, KeyError, TypeError):
        fail('compose.yaml no longer has the JSON backend command and environment this stand-in reads')
    if command[:1] != ['java'] or CONTAINER_JAR not in command:
        fail('the compose backend command no longer runs java -jar ' + CONTAINER_JAR)
    args = []
    for arg in command[1:]:
        if arg == CONTAINER_JAR:
            arg = str(jar)
        elif arg.startswith('--server.address='):
            arg = '--server.address=127.0.0.1'
        elif arg.startswith('--server.port='):
            arg = f'--server.port={port}'
        args.append(arg)
    if '--server.address=127.0.0.1' not in args or f'--server.port={port}' not in args:
        fail('the compose backend command must set --server.address and --server.port')
    env = {}
    for key, value in environment.items():
        value = str(value)
        for name in ('DB_PASSWORD', 'JWT_SECRET'):
            value = value.replace('${' + name + '}', secrets[name])
        if '${' in value:
            fail(f'unsupported variable in the compose backend environment: {key}')
        env[key] = value
    env.update(DB_HOST='127.0.0.1', DB_PORT=str(pg_port))
    return args, env


def gateway_conf(compose_file, gateway_port, backend_port):
    server = (Path(compose_file).resolve().parent / 'proxy.conf').read_text()
    server = server.replace('listen 18081;', f'listen 127.0.0.1:{gateway_port};')
    server = server.replace('http://backend:18081', f'http://127.0.0.1:{backend_port}')
    if f'127.0.0.1:{backend_port}' not in server or f'listen 127.0.0.1:{gateway_port};' not in server:
        fail('proxy.conf no longer has the expected listen and proxy_pass lines')
    return server


def gateway_folders(d):
    """Create the gateway's folder and the temp folders its workers write."""
    import shutil
    ngx = d / 'nginx'
    # Workers run as GATEWAY_USER and must pass through this root-owned folder: 0711 whatever the umask.
    # Without it every body nginx buffers to disk, such as a note, fails with HTTP 500.
    ngx.mkdir(mode=0o711, exist_ok=True)
    os.chmod(ngx, 0o711)
    for sub in ('client_body', 'proxy', 'fastcgi', 'uwsgi', 'scgi'):
        (ngx / sub).mkdir(mode=0o700, exist_ok=True)
        # Workers buffer large request and response bodies here, such as a note or the history import.
        shutil.chown(ngx / sub, GATEWAY_USER)
    return ngx


def run_as_pg(args, **kw):
    import subprocess
    return subprocess.run(['runuser', '-u', PG_USER, '--', *map(str, args)], check=True, **kw)


def wait_for(check, what, timeout):
    import time
    deadline = time.time() + timeout
    while time.time() < deadline:
        if check():
            return
        time.sleep(1)
    fail(f'{what} did not become ready within {timeout} s', 1)


def up(project, compose_file, env_file):
    import shutil
    import subprocess
    import urllib.request
    secrets = read_env_file(env_file)
    gateway_port = int(os.environ.get('TH_OPENHIS_PORT', '28081'))
    if project.meta.get('gateway_port') not in (None, gateway_port):
        fail(f'project already serves port {project.meta["gateway_port"]}')
    pg_port, backend_port = ports(gateway_port)
    project.meta.setdefault('pg_port', pg_port)
    project.meta.setdefault('backend_port', backend_port)
    project.meta['gateway_port'] = gateway_port
    project.meta['config_file'] = str(Path(compose_file).resolve())
    project.save()
    meta, d = project.meta, project.dir
    (d / 'logs').mkdir(mode=0o700, exist_ok=True)
    source = assets()
    # PostgreSQL: initialise once (initdb, password, seed restore), then start.
    pgdata = d / 'pgdata'
    if not (pgdata / 'PG_VERSION').exists():
        if not port_free(meta['pg_port']):
            fail(f'PostgreSQL port {meta["pg_port"]} is busy')
        shutil.rmtree(pgdata, ignore_errors=True)
        pgdata.mkdir(mode=0o700)
        shutil.chown(pgdata, PG_USER, PG_USER)
        pwfile = d / 'pw.tmp'
        pwfile.unlink(missing_ok=True)
        with os.fdopen(os.open(pwfile, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600), 'w') as f:
            f.write(secrets['DB_PASSWORD'] + '\n')
        shutil.chown(pwfile, PG_USER, PG_USER)
        try:
            run_as_pg([PGBIN / 'initdb', '-D', pgdata, '-U', 'postgres', '--pwfile', pwfile, '-E', 'UTF8',
                       '--locale=en_US.UTF-8', '--auth-local=trust', '--auth-host=scram-sha-256'],
                      stdout=subprocess.DEVNULL)
        finally:
            pwfile.unlink(missing_ok=True)
        with open(pgdata / 'postgresql.auto.conf', 'a') as f:
            f.write(f"listen_addresses = '127.0.0.1'\nport = {meta['pg_port']}\n"
                    f"unix_socket_directories = '{pgdata}'\ntimezone = 'Asia/Shanghai'\n"
                    "log_timezone = 'Asia/Shanghai'\nmax_connections = 100\nshared_buffers = '128MB'\n")
        meta['seed_restored'] = False
        project.save()
    if not project.running('postgres'):
        if not port_free(meta['pg_port']):
            fail(f'PostgreSQL port {meta["pg_port"]} is busy')
        pglog = d / 'pglog'
        pglog.mkdir(mode=0o700, exist_ok=True)
        shutil.chown(pglog, PG_USER, PG_USER)
        run_as_pg([PGBIN / 'pg_ctl', '-D', pgdata, '-l', pglog / 'postgres.log', '-w', '-t', '120', 'start'],
                  stdout=subprocess.DEVNULL)
    env = project.pg_env(secrets)
    wait_for(lambda: subprocess.run([PGBIN / 'pg_isready', '-q'], env=env).returncode == 0, 'PostgreSQL', 120)
    if not meta.get('seed_restored'):
        # A restore that stopped part-way leaves its database behind; that step starts again from empty.
        subprocess.run([PGBIN / 'dropdb', '--if-exists', '-U', 'postgres', DB], env={**env, 'PGDATABASE': 'postgres'},
                       check=True)
        subprocess.run([PGBIN / 'createdb', '-U', 'postgres', DB], env={**env, 'PGDATABASE': 'postgres'}, check=True)
        subprocess.run([PGBIN / 'pg_restore', '--exit-on-error', '--no-owner', '--no-privileges', '-U', 'postgres',
                        '-d', DB, source / 'openhis-seed/openhis_300_seed.dump'], env=env, check=True)
        meta['seed_restored'] = True
        project.save()
    # The compose "upgrade" service runs on every up.
    subprocess.run(['sh', source / 'openhis-seed/run-upgrades.sh'], env=env, check=True,
                   cwd=source / 'openhis-seed')
    # Backend: the compose command and environment, on loopback.
    if not project.running('backend'):
        if not port_free(meta['backend_port']):
            fail(f'backend port {meta["backend_port"]} is busy')
        work = d / 'backend'
        (work / 'tmp').mkdir(mode=0o700, parents=True, exist_ok=True)
        args, backend_env = backend_spec(compose_file, source / 'release/health-app.jar', meta['backend_port'],
                                         secrets, meta['pg_port'])
        benv = {key: value for key, value in os.environ.items()
                if key.lower() not in ('http_proxy', 'https_proxy', 'all_proxy')}
        benv.update(backend_env)
        with open(d / 'logs' / 'backend.log', 'ab') as log:
            proc = subprocess.Popen(['java', f'-Djava.io.tmpdir={work / "tmp"}', *args], cwd=work, env=benv,
                                    stdout=log, stderr=subprocess.STDOUT, stdin=subprocess.DEVNULL,
                                    start_new_session=True)
        (d / 'backend.pid').write_text(str(proc.pid))
    # Gateway: proxy.conf with the backend address and the published port; nothing else is exposed.
    server = gateway_conf(compose_file, meta['gateway_port'], meta['backend_port'])
    ngx = gateway_folders(d)
    (ngx / 'nginx.conf').write_text(
        f"user {GATEWAY_USER};\nworker_processes 2;\npid {d / 'gateway.pid'};\n"
        f"error_log {d / 'logs' / 'gateway.log'} warn;\n"
        "events { worker_connections 1024; }\nhttp {\n"
        f"  client_body_temp_path {ngx / 'client_body'}; proxy_temp_path {ngx / 'proxy'};\n"
        f"  fastcgi_temp_path {ngx / 'fastcgi'}; uwsgi_temp_path {ngx / 'uwsgi'}; scgi_temp_path {ngx / 'scgi'};\n"
        f"  {server}\n}}\n")
    nginx = ['nginx', '-p', ngx, '-c', ngx / 'nginx.conf', '-e', d / 'logs' / 'gateway.log']
    if not project.running('gateway'):
        if not port_free(meta['gateway_port']):
            fail(f'gateway port {meta["gateway_port"]} is busy')
        subprocess.run(nginx, check=True)
    else:
        subprocess.run(nginx + ['-s', 'reload'], check=True)

    def healthy():
        try:
            opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
            with opener.open(f'http://127.0.0.1:{meta["gateway_port"]}/actuator/health', timeout=5) as r:
                return r.status == 200 and json.load(r).get('status') == 'UP'
        except Exception:
            for service in ('backend', 'gateway'):
                if not project.running(service):
                    fail(f'the {service} exited; see ' + str(d / 'logs' / f'{service}.log'), 1)
            return False
    wait_for(healthy, 'OpenHIS backend', 600)
    print(f'{project.name}: postgres 127.0.0.1:{meta["pg_port"]}, backend 127.0.0.1:{meta["backend_port"]}, '
          f'gateway 127.0.0.1:{meta["gateway_port"]} healthy')


def stop(project):
    import signal
    import subprocess
    import time
    d = project.dir
    if project.running('gateway'):
        subprocess.run(['nginx', '-p', d / 'nginx', '-c', d / 'nginx' / 'nginx.conf', '-s', 'quit'], check=False)
    # running() names only a pid whose command line is this project's service, so no other process is signalled.
    pid = project.running('backend')
    for sig, seconds in ((signal.SIGTERM, 60), (signal.SIGKILL, 10)):
        if not pid:
            break
        try:
            os.killpg(pid, sig)
        except ProcessLookupError:
            break
        for _ in range(seconds):
            pid = project.running('backend')
            if not pid:
                break
            time.sleep(1)
    if not project.running('backend'):
        (d / 'backend.pid').unlink(missing_ok=True)
    if project.running('postgres'):
        run_as_pg([PGBIN / 'pg_ctl', '-D', d / 'pgdata', '-m', 'fast', '-w', 'stop'], stdout=subprocess.DEVNULL)


def compose(argv):
    project = env_file = compose_file = None
    i = 0
    while i < len(argv) and argv[i].startswith('-'):
        flag = argv[i]
        if i + 1 >= len(argv):
            fail(f'compose option {flag} needs a value')
        if flag == '-p':
            project = argv[i + 1]
        elif flag == '--env-file':
            env_file = argv[i + 1]
        elif flag == '-f':
            compose_file = argv[i + 1]
        else:
            fail(f'unsupported compose option {flag}')
        i += 2
    if not (project and env_file and compose_file) or i >= len(argv):
        fail('compose needs -p, --env-file, -f and a command')
    p = Project(project)
    cmd, rest = argv[i], argv[i + 1:]
    if cmd == 'up':
        if rest[:2] != ['-d', '--wait'] or set(rest[2:]) - set(SERVICES):
            fail('only "up -d --wait postgres backend gateway" is supported')
        up(p, compose_file, env_file)
    elif cmd == 'ps':
        if rest == ['-q', 'postgres']:
            if p.running('postgres'):
                print(p.cid('postgres'))
        elif not rest:
            for s in SERVICES:
                print(f'{p.cid(s):60} {"running" if p.running(s) else "stopped"}')
        else:
            fail('unsupported ps form')
    elif cmd == 'stop':
        stop(p)
    elif cmd == 'exec':
        if rest[:2] != ['-T', 'postgres'] or rest[2:3] != ['psql']:
            fail('only "exec -T postgres psql ..." is supported')
        if not p.running('postgres'):
            fail('service "postgres" is not running', 1)
        os.execve(str(PGBIN / 'psql'), ['psql', *rest[3:]], p.pg_env())
    else:
        fail(f'unsupported compose command {cmd}')


def main(argv):
    if not argv:
        fail('no command')
    if argv[0] == 'compose':
        return compose(argv[1:])
    if argv[0] == 'ps':
        m = None
        if argv[1:3] == ['-aq', '--filter'] and len(argv) == 4:
            m = re.fullmatch(r'label=com\.docker\.compose\.project=(.+)', argv[3])
        if not m:
            fail('only "ps -aq --filter label=com.docker.compose.project=P" is supported')
        p = Project(m.group(1))
        if p.meta.get('config_file'):
            for s in SERVICES:
                print(p.cid(s))
        return
    if argv[0] == 'inspect' and argv[1:2] == ['--format'] and len(argv) > 2 \
            and 'com.docker.compose.project.config_files' in argv[2]:
        for cid in argv[3:]:
            m = re.fullmatch(rf'native-({PROJECT_NAME})-(postgres|backend|gateway)', cid)
            if not m:
                fail(f'unknown id {cid}', 1)
            print(Project(m.group(1)).meta.get('config_file', ''))
        return
    fail('unsupported command: ' + ' '.join(argv[:3]))


if __name__ == '__main__':
    main(sys.argv[1:])
