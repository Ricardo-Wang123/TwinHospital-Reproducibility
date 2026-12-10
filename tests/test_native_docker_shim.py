"""Native OpenHIS stand-in for hosts without Docker: commands, ports and the compose-derived backend."""
import importlib.util
import json
from pathlib import Path

import pytest

DEPLOY = Path(__file__).resolve().parents[1] / 'simulator' / 'deploy'
COMPOSE = DEPLOY / 'openhis-experiment' / 'compose.yaml'
IDS_FORMAT = '{{ index .Config.Labels "com.docker.compose.project.config_files" }}'


@pytest.fixture
def shim(tmp_path, monkeypatch):
    monkeypatch.setenv('TH_NATIVE_STATE', str(tmp_path / 'state'))
    spec = importlib.util.spec_from_file_location('native_docker_shim', DEPLOY / 'openhis-native' / 'docker_shim.py')
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


@pytest.fixture
def env_file(tmp_path):
    path = tmp_path / 'secrets.env'
    path.write_text('DB_PASSWORD=pw\nJWT_SECRET=jwt\n')
    return path


def exit_code(shim, argv):
    with pytest.raises(SystemExit) as stopped:
        shim.main(argv)
    return stopped.value.code


def test_service_ports_follow_the_gateway_port(shim):
    assert shim.ports(28150) == (41150, 42150)
    with pytest.raises(SystemExit):
        shim.ports(29000)


def test_backend_runs_the_compose_command_on_loopback(shim, tmp_path):
    jar = tmp_path / 'health-app.jar'
    args, env = shim.backend_spec(COMPOSE, jar, 42150, {'DB_PASSWORD': 'pw', 'JWT_SECRET': 'jwt'}, 41150)
    assert args[args.index('-jar') + 1] == str(jar)
    assert '--server.address=127.0.0.1' in args and '--server.port=42150' in args
    command = json.loads(COMPOSE.read_text())['services']['backend']['command']

    def options(values):
        return [value for value in values if not value.startswith(('--server.', '/'))]
    assert options(args) == options(command[1:])
    assert env['DB_HOST'] == '127.0.0.1' and env['DB_PORT'] == '41150'
    assert env['DB_PASSWORD'] == 'pw' and env['JWT_SECRET'] == 'jwt'
    assert not any('${' in value for value in env.values())


def test_gateway_listens_on_loopback_and_proxies_to_the_backend(shim):
    conf = shim.gateway_conf(COMPOSE, 28150, 42150)
    assert 'listen 127.0.0.1:28150;' in conf and 'http://127.0.0.1:42150' in conf
    assert 'backend:18081' not in conf


def test_other_projects_and_commands_are_refused(shim, env_file, capsys):
    other = ['compose', '-p', 'other-project', '--env-file', str(env_file), '-f', str(COMPOSE), 'ps']
    assert exit_code(shim, other) == 2
    assert 'only twinhospital-exp projects' in capsys.readouterr().err
    smoke = ['compose', '-p', 'twinhospital-exp-smoke-test', '--env-file', str(env_file), '-f', str(COMPOSE)]
    for argv in (smoke + ['run', 'postgres'], smoke + ['exec', 'backend', 'sh'], smoke + ['up', '-d'],
                 smoke + ['ps', 'backend'], ['compose', '-p'], ['run', 'image'], ['inspect', 'x']):
        assert exit_code(shim, argv) == 2


def test_a_project_exists_from_its_first_up_and_names_its_compose_file(shim, capsys):
    listing = ['ps', '-aq', '--filter', 'label=com.docker.compose.project=twinhospital-exp-smoke-test']
    shim.main(listing)
    assert capsys.readouterr().out == ''
    project = shim.Project('twinhospital-exp-smoke-test')
    project.meta['config_file'] = str(COMPOSE)
    project.save()
    shim.main(listing)
    ids = capsys.readouterr().out.split()
    assert ids == ['native-twinhospital-exp-smoke-test-' + s for s in ('postgres', 'backend', 'gateway')]
    shim.main(['inspect', '--format', IDS_FORMAT, *ids])
    assert capsys.readouterr().out.splitlines() == [str(COMPOSE)] * 3
    assert exit_code(shim, ['inspect', '--format', IDS_FORMAT, 'native-other-postgres']) == 1


def test_stopped_postgres_is_reported_and_not_executed(shim, env_file, capsys):
    smoke = ['compose', '-p', 'twinhospital-exp-smoke-test', '--env-file', str(env_file), '-f', str(COMPOSE)]
    shim.main(smoke + ['ps', '-q', 'postgres'])
    assert capsys.readouterr().out == ''
    assert exit_code(shim, smoke + ['exec', '-T', 'postgres', 'psql', '-c', 'select 1']) == 1
