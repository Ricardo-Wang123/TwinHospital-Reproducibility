"""First-use secrets for concurrent native and Compose projects. All inputs are fictional."""

import importlib.util
import stat
from concurrent.futures import ThreadPoolExecutor
from hashlib import sha256
from importlib.abc import Loader
from importlib.machinery import ModuleSpec
from threading import Event
from typing import Any, cast

import pytest

from twinhospital.paths import DEPLOY_DIR


@pytest.fixture
def manage(tmp_path, monkeypatch):
    file = DEPLOY_DIR / "openhis-experiment/manage.py"
    monkeypatch.setenv("TH_OPENHIS_PROJECT", "twinhospital-exp-smoke-fixture")
    spec = cast(ModuleSpec, importlib.util.spec_from_file_location("fixture_manage", file))
    module: Any = importlib.util.module_from_spec(spec)
    cast(Loader, spec.loader).exec_module(module)
    module.HERE = tmp_path
    return module


def test_parallel_first_users_observe_one_complete_private_file(manage, tmp_path, monkeypatch, capsys):
    target = tmp_path / "runtime/secrets.env"
    first_writing = Event()
    resume = Event()

    def fictional_token(size):
        if size == 64 and not first_writing.is_set():
            first_writing.set()
            assert resume.wait(10)
            return "fixture-first-signing-value"
        return f"fixture-{size}"

    monkeypatch.setattr(manage.secrets, "token_urlsafe", fictional_token)
    with ThreadPoolExecutor(max_workers=1) as pool:
        first = pool.submit(manage.ensure_secrets)
        try:
            assert first_writing.wait(10)
            assert not target.exists()
            manage.ensure_secrets()
            assert target.read_bytes() == b"DB_PASSWORD=fixture-32\nJWT_SECRET=fixture-64\n"
            first_digest = sha256(target.read_bytes()).digest()
        finally:
            resume.set()
        first.result()
    assert sha256(target.read_bytes()).digest() == first_digest
    assert stat.S_IMODE(target.stat().st_mode) == 0o600
    assert stat.S_IMODE(target.parent.stat().st_mode) == 0o700
    assert list(target.parent.iterdir()) == [target]
    assert capsys.readouterr() == ("", "")


def test_existing_credentials_are_preserved_and_unsafe_permissions_refused(manage, tmp_path, monkeypatch):
    target = tmp_path / "runtime/secrets.env"
    target.parent.mkdir(mode=0o700)
    contents = b"# operator configuration\nJWT_SECRET=fixture-sign\nDB_PASSWORD=fixture-db\nEXTRA=kept\n"
    target.write_bytes(contents)
    target.chmod(0o600)
    monkeypatch.setattr(manage.secrets, "token_urlsafe", lambda _: pytest.fail("unexpected key generation"))
    inode = target.stat().st_ino
    manage.ensure_secrets()
    assert target.stat().st_ino == inode
    assert target.read_bytes() == contents
    target.chmod(0o644)
    with pytest.raises(RuntimeError, match="mode 0600"):
        manage.ensure_secrets()
    assert target.read_bytes() == contents


def test_failed_generation_leaves_initialization_retryable(manage, tmp_path, monkeypatch):
    target = tmp_path / "runtime/secrets.env"

    def interrupted(size):
        if size == 64:
            raise OSError("fictional interrupted initialization")
        return "fixture-db"

    with monkeypatch.context() as patch:
        patch.setattr(manage.secrets, "token_urlsafe", interrupted)
        with pytest.raises(OSError, match="fictional interrupted initialization"):
            manage.ensure_secrets()
    assert list(target.parent.iterdir()) == []
    manage.ensure_secrets()
    assert target.is_file()
