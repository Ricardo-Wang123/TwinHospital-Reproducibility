"""Provision fresh, independent fictional projects without Docker, accounts or live services."""

import hashlib
import importlib.util
import json
import multiprocessing
import os
import sys
import time
from importlib.abc import Loader
from importlib.machinery import ModuleSpec
from typing import Any, cast

import pytest

from twinhospital.paths import DEPLOY_DIR

MANAGER = DEPLOY_DIR / "openhis-experiment/manage.py"
UPSTREAM = """
import hashlib, json, os, secrets, time
from pathlib import Path
def main():
    folder = ROOT / 'runtime/accounts'
    folder.mkdir(mode=0o700, parents=True, exist_ok=True)
    target = folder / 'credentials.json'
    events = Path(os.environ['ACCOUNT_TEST_EVENTS'])
    name = os.environ['ACCOUNT_TEST_PROJECT']
    action = os.environ['ACCOUNT_TEST_ACTION']
    db = events / (name + '.db')
    (events / (name + '.entered')).touch()
    if target.exists():
        value = json.loads(target.read_bytes())
    else:
        if db.exists():
            raise RuntimeError('Fictional identities already exist without a matching credential file')
        value = {'fictional_actor': secrets.token_hex(12)}
        with os.fdopen(os.open(target, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600), 'w') as out:
            if action == 'kill_during_initial_write':
                out.write('{'); out.flush()
                (events / 'partial').touch()
                while True: time.sleep(1)
            json.dump(value, out)
    account_fingerprint = hashlib.sha256(value['fictional_actor'].encode()).hexdigest()
    if db.exists() and db.read_text() != account_fingerprint:
        raise RuntimeError('Fictional account changed')
    db.write_text(account_fingerprint)
    candidate = folder / ('credentials-' + secrets.token_hex(12) + '.json')
    with os.fdopen(os.open(candidate, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600), 'w') as out:
        json.dump(value, out)
    candidate.replace(target)
"""


def setup(tmp_path):
    assets = tmp_path / "assets"
    for name in (
        "release/health-app.jar",
        "openhis-seed/openhis_300_seed.dump",
        "openhis-seed/run-upgrades.sh",
        "openhis-seed/20-restore-openhis-seed.sh",
        "openhis-seed/reader-schedule.sql",
        "tools/runtime/provision.py",
    ):
        dest = assets / name
        dest.parent.mkdir(parents=True, exist_ok=True)
        dest.write_text(UPSTREAM if name.endswith(".py") else "fixture")
    root = tmp_path / "release"
    root.mkdir()
    (root / "experiment-fixtures.sql").write_text("fixture")
    (root / "extra.sql").write_text("final_fixture")
    (tmp_path / "events").mkdir()
    return root


def worker(tmp, project, action="normal", gate=None, started=None):
    root, events = tmp / "release", tmp / "events"
    os.environ.update(
        TH_OPENHIS_ASSETS=str(tmp / "assets"),
        ACCOUNT_TEST_EVENTS=str(events),
        ACCOUNT_TEST_PROJECT=project,
        ACCOUNT_TEST_ACTION=action,
    )
    module = cast(ModuleSpec, importlib.util.spec_from_file_location("fixture_account_manager", MANAGER))
    manage: Any = importlib.util.module_from_spec(module)
    cast(Loader, module.loader).exec_module(manage)
    manage.HERE = root

    def fixture_sql(*, text):
        if text != "final_fixture":
            return
        if started:
            started.set()
        if action == "fixture_failure":
            raise RuntimeError("Simulated last fixture failure")
        if gate:
            result = gate.wait(12)
            assert result is not False  # Barrier.wait may also return integer zero.

    manage.sql = fixture_sql
    (events / (project + ".starting")).touch()
    manage.provision([root / "extra.sql"])


def until_file(path):
    deadline = time.monotonic() + 10
    while not path.exists() and time.monotonic() < deadline:
        time.sleep(0.02)
    assert path.is_file()


def finish(proc):
    proc.join(15)
    if proc.is_alive():
        proc.kill()
        proc.join(10)
        pytest.fail("Fictional provision did not release its gate")
    assert proc.exitcode == 0


def test_simultaneous_first_projects_wait_for_whole_provision_then_run_in_parallel(tmp_path):
    root = setup(tmp_path)
    ctx = multiprocessing.get_context("fork")
    first_fixture, finish_first, warm = ctx.Event(), ctx.Event(), ctx.Barrier(2)
    first = ctx.Process(target=worker, args=(tmp_path, "cold", "normal", finish_first, first_fixture))
    peers = [ctx.Process(target=worker, args=(tmp_path, name, "normal", warm)) for name in ("peer1", "peer2")]
    first.start()
    try:
        assert first_fixture.wait(10)
        for p in peers:
            p.start()
        for name in ("peer1", "peer2"):
            until_file(tmp_path / "events" / (name + ".starting"))
            assert not (tmp_path / "events" / (name + ".entered")).exists()
        assert not (root / "runtime/accounts/credentials.json").exists()
        assert not (root / "runtime/accounts/.provision-ready-v1").exists()
        finish_first.set()
        for p in [first, *peers]:
            finish(p)
    finally:
        for p in [first, *peers]:
            if p.pid and p.is_alive():
                p.kill()
                p.join(5)
    stored = root / "runtime/accounts/credentials.json"
    assert stored.stat().st_mode & 0o777 == 0o600
    account_hash = hashlib.sha256(json.loads(stored.read_bytes())["fictional_actor"].encode()).hexdigest()
    assert all(path.read_text() == account_hash for path in (tmp_path / "events").glob("*.db"))
    assert (root / "runtime/accounts/.provision-ready-v1").is_file()


def test_killed_first_publisher_can_retry_without_ever_exposing_partial_json(tmp_path):
    root = setup(tmp_path)
    ctx = multiprocessing.get_context("fork")
    first = ctx.Process(target=worker, args=(tmp_path, "cold", "kill_during_initial_write"))
    first.start()
    try:
        until_file(tmp_path / "events/partial")
        assert not (root / "runtime/accounts/credentials.json").exists()
    finally:
        first.kill()
        first.join(8)
    retry = ctx.Process(target=worker, args=(tmp_path, "cold"))
    retry.start()
    finish(retry)
    assert (root / "runtime/accounts/.provision-ready-v1").is_file()
    assert json.loads((root / "runtime/accounts/credentials.json").read_bytes())


def test_last_fixture_failure_preserves_staged_identity_and_retryability(tmp_path, monkeypatch):
    root = setup(tmp_path)
    accounts = root / "runtime/accounts"
    with monkeypatch.context() as patch:
        patch.setattr(sys, "path", sys.path.copy())
        patch.setattr(sys, "argv", sys.argv.copy())
        for key in ("TH_OPENHIS_ASSETS", "ACCOUNT_TEST_EVENTS", "ACCOUNT_TEST_PROJECT", "ACCOUNT_TEST_ACTION"):
            patch.setenv(key, "")
        with pytest.raises(RuntimeError, match="last fixture"):
            worker(tmp_path, "cold", "fixture_failure")
        initial = (tmp_path / "events/cold.db").read_bytes()
        assert not (accounts / ".provision-ready-v1").exists()
        assert not (accounts / "credentials.json").exists()
        worker(tmp_path, "cold")
        assert (tmp_path / "events/cold.db").read_bytes() == initial
        assert (accounts / ".provision-ready-v1").is_file()
        (accounts / "credentials.json").unlink()
        with pytest.raises(RuntimeError, match="original private"):
            worker(tmp_path, "peer")
        assert not (tmp_path / "events/peer.db").exists()


def test_existing_release_credentials_are_kept_and_missing_database_credentials_are_not_replaced(tmp_path):
    root = setup(tmp_path)
    accounts = root / "runtime/accounts"
    accounts.mkdir(parents=True, mode=0o700)
    db = tmp_path / "events/existing.db"
    sample = "invented-account-for-a-test"
    db.write_text(hashlib.sha256(sample.encode()).hexdigest())
    ctx = multiprocessing.get_context("fork")
    refused = ctx.Process(target=worker, args=(tmp_path, "existing"))
    refused.start()
    refused.join(10)
    assert refused.exitcode == 1
    assert not (accounts / "credentials.json").exists()
    assert not (accounts / ".provision-ready-v1").exists()
    with os.fdopen(os.open(accounts / "credentials.json", os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600), "w") as out:
        json.dump({"fictional_actor": sample}, out)
    recovered = ctx.Process(target=worker, args=(tmp_path, "existing"))
    recovered.start()
    finish(recovered)
    assert json.loads((accounts / "credentials.json").read_bytes())["fictional_actor"] == sample
