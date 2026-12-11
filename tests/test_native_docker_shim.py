"""Native OpenHIS stand-in for hosts without Docker: commands, ports and the compose-derived backend."""

import importlib.util
import json
import os
import shutil
import subprocess
import sys
from importlib.abc import Loader
from importlib.machinery import ModuleSpec
from pathlib import Path
from typing import cast

import pytest

from twinhospital.paths import DEPLOY_DIR

DEPLOY = DEPLOY_DIR
COMPOSE = DEPLOY / "openhis-experiment" / "compose.yaml"
DOCKER = DEPLOY / "openhis-native" / "bin" / "docker"
IDS_FORMAT = '{{ index .Config.Labels "com.docker.compose.project.config_files" }}'
SMOKE = "twinhospital-exp-smoke-test"


@pytest.fixture
def shim(tmp_path, monkeypatch):
    monkeypatch.setenv("TH_NATIVE_STATE", str(tmp_path / "state"))
    spec = cast(
        ModuleSpec,
        importlib.util.spec_from_file_location("native_docker_shim", DEPLOY / "openhis-native" / "docker_shim.py"),
    )
    module = importlib.util.module_from_spec(spec)
    cast(Loader, spec.loader).exec_module(module)
    return module


@pytest.fixture
def env_file(tmp_path):
    path = tmp_path / "secrets.env"
    path.write_text("DB_PASSWORD=pw\nJWT_SECRET=jwt\n")
    return path


def exit_code(shim, argv):
    with pytest.raises(SystemExit) as stopped:
        shim.main(argv)
    return stopped.value.code


def test_service_ports_follow_the_gateway_port(shim):
    assert shim.ports(28150) == (26150, 27150)
    # Below the ephemeral range, where an outgoing connection cannot take a port before the service binds it.
    assert max(shim.ports(28999)) < 32768
    with pytest.raises(SystemExit):
        shim.ports(29000)


def test_backend_runs_the_compose_command_on_loopback(shim, tmp_path):
    jar = tmp_path / "health-app.jar"
    args, env = shim.backend_spec(COMPOSE, jar, 27150, {"DB_PASSWORD": "pw", "JWT_SECRET": "jwt"}, 26150)
    assert args[args.index("-jar") + 1] == str(jar)
    assert "--server.address=127.0.0.1" in args and "--server.port=27150" in args
    command = json.loads(COMPOSE.read_text())["services"]["backend"]["command"]

    def options(values):
        return [value for value in values if not value.startswith(("--server.", "/"))]

    assert options(args) == options(command[1:])
    assert env["DB_HOST"] == "127.0.0.1" and env["DB_PORT"] == "26150"
    assert env["DB_PASSWORD"] == "pw" and env["JWT_SECRET"] == "jwt"
    assert not any("${" in value for value in env.values())


def test_gateway_listens_on_loopback_and_proxies_to_the_backend(shim):
    conf = shim.gateway_conf(COMPOSE, 28150, 27150)
    assert "listen 127.0.0.1:28150;" in conf and "http://127.0.0.1:27150" in conf
    assert "backend:18081" not in conf


def test_other_projects_and_commands_are_refused(shim, env_file, capsys):
    other = ["compose", "-p", "other-project", "--env-file", str(env_file), "-f", str(COMPOSE), "ps"]
    assert exit_code(shim, other) == 2
    assert "only twinhospital-exp projects" in capsys.readouterr().err
    smoke = ["compose", "-p", "twinhospital-exp-smoke-test", "--env-file", str(env_file), "-f", str(COMPOSE)]
    for argv in (
        smoke + ["run", "postgres"],
        smoke + ["exec", "backend", "sh"],
        smoke + ["up", "-d"],
        smoke + ["ps", "backend"],
        ["compose", "-p"],
        ["run", "image"],
        ["inspect", "x"],
    ):
        assert exit_code(shim, argv) == 2


def test_a_project_exists_from_its_first_up_and_names_its_compose_file(shim, capsys):
    listing = ["ps", "-aq", "--filter", "label=com.docker.compose.project=twinhospital-exp-smoke-test"]
    shim.main(listing)
    assert capsys.readouterr().out == ""
    project = shim.Project("twinhospital-exp-smoke-test")
    project.meta["config_file"] = str(COMPOSE)
    project.save()
    shim.main(listing)
    ids = capsys.readouterr().out.split()
    assert ids == ["native-twinhospital-exp-smoke-test-" + s for s in ("postgres", "backend", "gateway")]
    shim.main(["inspect", "--format", IDS_FORMAT, *ids])
    assert capsys.readouterr().out.splitlines() == [str(COMPOSE)] * 3
    assert exit_code(shim, ["inspect", "--format", IDS_FORMAT, "native-other-postgres"]) == 1


def test_stopped_postgres_is_reported_and_not_executed(shim, env_file, capsys):
    smoke = ["compose", "-p", "twinhospital-exp-smoke-test", "--env-file", str(env_file), "-f", str(COMPOSE)]
    shim.main(smoke + ["ps", "-q", "postgres"])
    assert capsys.readouterr().out == ""
    assert exit_code(shim, smoke + ["exec", "-T", "postgres", "psql", "-c", "select 1"]) == 1


@pytest.mark.skipif(not Path("/proc/self/cmdline").exists(), reason="needs /proc")
def test_a_pid_file_counts_only_while_its_process_is_the_service(shim, tmp_path):
    project = shim.Project(SMOKE)
    (project.dir / "backend" / "tmp").mkdir(parents=True)
    # A stale pid file can name a recycled pid: here this test process, whose command line is not the backend.
    (project.dir / "backend.pid").write_text(str(os.getpid()))
    assert project.running("backend") is None
    backend = subprocess.Popen(
        [sys.executable, "-c", "import time; time.sleep(30)", f"-Djava.io.tmpdir={project.dir / 'backend' / 'tmp'}"]
    )
    try:
        (project.dir / "backend.pid").write_text(str(backend.pid))
        assert project.running("backend") == backend.pid
    finally:
        backend.kill()
        backend.wait()
    assert project.running("backend") is None


def test_gateway_workers_can_enter_their_temp_folders(shim, monkeypatch):
    # On a server the folders belong to root and the workers run as www-data. A folder the workers cannot enter
    # turns every body nginx buffers to disk, such as a note, into HTTP 500.
    import pwd

    me = pwd.getpwuid(os.getuid()).pw_name
    monkeypatch.setattr(shim, "GATEWAY_USER", me)  # handing a folder to oneself needs no root
    project = shim.Project(SMOKE)
    project.save()  # creates the project folder as `up` does
    (project.dir / "nginx").mkdir(mode=0o700)  # as an earlier version left it
    umask = os.umask(0o077)
    try:
        ngx = shim.gateway_folders(project.dir)
    finally:
        os.umask(umask)
    assert ngx == project.dir / "nginx"
    for folder in (project.dir, ngx):
        assert folder.stat().st_mode & 0o001, f"{folder} cannot be entered by other accounts"
    for sub in ("client_body", "proxy", "fastcgi", "uwsgi", "scgi"):
        assert (ngx / sub).stat().st_mode & 0o777 == 0o700
        assert (ngx / sub).owner() == me


def test_saving_a_project_writes_the_fields_the_shell_path_reads(shim):
    project = shim.Project(SMOKE)
    project.meta.update(config_file=str(COMPOSE), pg_port=26150)
    project.save()
    assert json.loads((project.dir / "project.json").read_text())["pg_port"] == 26150
    assert (project.dir / "config_file").read_text() == f"{COMPOSE}\n"
    assert (project.dir / "pg_port").read_text() == "26150\n"
    assert not list(project.dir.glob("*.tmp"))


@pytest.fixture
def shell(shim, tmp_path):
    """bin/docker as observation calls it, with a psql that reports its connection and arguments."""
    if shutil.which("sh") is None or not Path("/usr/bin/python3").exists() or not Path("/proc").exists():
        pytest.skip("needs sh, /usr/bin/python3 and /proc")
    pgbin = tmp_path / "pgbin"
    pgbin.mkdir()
    (pgbin / "psql").write_text('#!/bin/sh\necho "$PGHOST|$PGPORT|${PGPASSWORD-unset}|$*"\n')
    (pgbin / "psql").chmod(0o755)
    env = {
        "PATH": os.environ["PATH"],
        "TH_NATIVE_STATE": os.environ["TH_NATIVE_STATE"],
        "TH_NATIVE_PGBIN": str(pgbin),
        "PGPASSWORD": "not-for-the-socket",
    }

    def run(*argv):
        return subprocess.run([str(DOCKER), *argv], env=env, capture_output=True, text=True)

    return run


def test_the_shell_path_answers_like_the_stand_in(shim, shell, env_file):
    listing = ["ps", "-aq", "--filter", f"label=com.docker.compose.project={SMOKE}"]
    first = shell(*listing)  # no project files yet: docker_shim.py answers
    assert (first.returncode, first.stdout) == (0, "")
    project = shim.Project(SMOKE)
    project.meta.update(config_file=str(COMPOSE), pg_port=26150)
    project.save()
    ids = shell(*listing).stdout.split()
    assert ids == [project.cid(s) for s in ("postgres", "backend", "gateway")]
    assert shell("inspect", "--format", IDS_FORMAT, *ids).stdout.splitlines() == [str(COMPOSE)] * 3
    assert shell("inspect", "--format", IDS_FORMAT, ids[0], "native-other-postgres").returncode == 1
    assert (
        shell("compose", "-p", "other-project", "--env-file", str(env_file), "-f", str(COMPOSE), "ps").returncode == 2
    )

    smoke = ["compose", "-p", SMOKE, "--env-file", str(env_file), "-f", str(COMPOSE)]
    pgdata = project.dir / "pgdata"
    pgdata.mkdir()
    (pgdata / "postmaster.pid").write_text(f"{os.getpid()}\n{pgdata}\n")  # a recycled pid
    stopped = shell(*smoke, "exec", "-T", "postgres", "psql", "-X", "-c", "select 1")
    assert (stopped.returncode, stopped.stdout) == (1, "") and "not running" in stopped.stderr
    assert shell(*smoke, "ps", "-q", "postgres").stdout == ""
    postmaster = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(30)", "-D", str(pgdata)])
    try:
        (pgdata / "postmaster.pid").write_text(f"{postmaster.pid}\n{pgdata}\n")
        assert shell(*smoke, "ps", "-q", "postgres").stdout == f"{project.cid('postgres')}\n"
        psql = shell(*smoke, "exec", "-T", "postgres", "psql", "-X", "-c", "select 1")
        assert psql.returncode == 0
        assert psql.stdout == f"{pgdata}|26150|unset|-X -c select 1\n"
    finally:
        postmaster.kill()
        postmaster.wait()


@pytest.mark.skipif(sys.platform != "linux", reason="native batch launchers use Linux system programs")
@pytest.mark.parametrize("launcher", ["native_batch.sh", "native_concurrency_test.sh"])
@pytest.mark.parametrize("custom_path", [False, True])
def test_native_launchers_replace_the_inherited_path(tmp_path, launcher, custom_path):
    sim = tmp_path
    script = sim / "scripts" / launcher
    script.parent.mkdir(parents=True)
    shutil.copyfile(DEPLOY.parent / "scripts" / launcher, script)
    work = tmp_path / "work"
    (work / "bundle").mkdir(parents=True)
    manifest = work / "fixture.json"
    manifest.write_text(json.dumps({"cases": [{"group": "fictional", "path": "case.json"}]}))
    env = {
        "PATH": str(tmp_path / "empty"),
        "TH_WORK": str(work),
        "TH_MANIFEST": str(manifest),
        "TH_OPENHIS_ASSETS": str(work),
        "TH_PROVIDER": str(manifest),
        "TH_DATA_POLICY": str(manifest),
        "TH_API_KEY_FILE": str(manifest),
    }
    system = "/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin"
    standin = sim / "deploy" / "openhis-native" / "bin"
    if custom_path:
        system = env["TH_NATIVE_SYSTEM_PATH"] = "/usr/bin:/bin"
        standin = tmp_path / "custom-bin"
        env["TH_NATIVE_BIN"] = str(standin)
    expected = f"{standin}:{system}"

    standin.mkdir(parents=True)
    docker = standin / "docker"
    docker.write_text('#!/bin/sh\nprintf "%s\\n" "$PATH" > "$TH_WORK/docker.path"\n')
    docker.chmod(0o755)
    runner = sim / ".venv" / "bin" / "python"
    runner.parent.mkdir(parents=True)
    runner.write_text(
        '#!/bin/sh\nprintf "%s\\n" "$PATH" > "$TH_WORK/runner.path"\n'
        '[ "$3" = configure ] || exit 1\nmkdir "$TH_WORK/fixture"\n'
    )
    runner.chmod(0o755)

    def launch(*args):
        return subprocess.run(["/bin/bash", str(script), *args], env=env, capture_output=True, text=True)

    usage = launch()
    assert usage.returncode == 2 and "Usage:" in usage.stdout and usage.stderr == ""
    if launcher == "native_batch.sh":
        result = launch("fixture", "0", "bundle")
        assert result.returncode == 1 and "provision failed" in result.stdout
        assert (work / "docker.path").read_text().strip() == expected
        assert f"PATH={expected}" in (work / "fixture" / "openhis.env").read_text().splitlines()
    else:
        result = launch("fixture", "1", "0", "28150")
        assert result.returncode == 1 and "pack inputs-fixture-b1 failed" in result.stdout
    assert (work / "runner.path").read_text().strip() == expected
