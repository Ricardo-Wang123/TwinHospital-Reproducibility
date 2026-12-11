"""ED journal durability and replay, using only fictional values."""

import base64
import fcntl
import json
import os
import random
import zlib
from collections.abc import Iterator
from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack, contextmanager
from copy import deepcopy
from pathlib import Path
from threading import Event
from types import SimpleNamespace

import pytest

from twinhospital.linked.continuation import EncounterDeferred
from twinhospital.linked.continuation import JournaledEncounterContinuation as Journal
from twinhospital.linked.provider import ModelCallError


def records(path):
    frames = [json.loads(line) for line in path.read_bytes().splitlines()]
    return [json.loads(zlib.decompress(base64.b64decode(row["data"]))) if "encoding" in row else row for row in frames]


def forbidden():
    pytest.fail("A recorded request was dispatched again")


def test_role_business_and_events_reconstruct_original_values_and_metadata(tmp_path):
    path = tmp_path / "encounter" / "continuation.jsonl"
    identity = {"run": "fictional"}
    c = Journal(path, identity)
    observed = {"action": "fictional-interview"}
    delegate = SimpleNamespace(last_request_id="req", model_name="fixture", last_usage={"completion": 3})

    def respond(observation):
        assert observation == observed
        return {"fact": "虚构"}

    delegate.respond = respond
    factory = SimpleNamespace(session=lambda *args: delegate)
    original = c.factory(factory).session("s", "doctor", "local")
    assert original.respond(observed) == {"fact": "虚构"}
    request = {"operation": "order.save"}

    def write():
        assert records(path)[-1]["inflight"]["kind"] == "business"
        return {"order": 12}

    assert c.invoke("business", request, write) == {"order": 12}
    event = {"event": "order_signed", "elapsed_seconds": 0, "details": "x" * 4096}
    assert c.observe_event(event) == (event, False)
    assert c.observe_event({"event": "run_failed"})[1] is False
    snapshot = deepcopy(c.data)
    c2 = Journal(path, identity)
    assert c2.resuming and c2.data == {**snapshot, "segments": 2}
    delegate.respond = lambda obs: forbidden()
    restored = c2.factory(factory).session("s", "doctor", "local")
    assert restored.respond(observed) == {"fact": "虚构"}
    assert restored.replayed and restored.last_request_id == "req" and restored.last_usage == {"completion": 3}
    assert restored.observed_seconds == original.observed_seconds and restored.origin_segment == 1
    assert c2.invoke("business", request, forbidden) == {"order": 12}
    assert c2.observe_event({**event, "details": "fresh"}) == (event, True)
    assert sum(saved == event for frame in records(path) for saved in frame.get("events", [])) == 1
    assert path.stat().st_mode & 0o077 == 0 and path.parent.stat().st_mode & 0o077 == 0


def test_public_save_keeps_older_edits_and_extra_fields(tmp_path):
    path = tmp_path / "checkpoint.jsonl"
    c = Journal(path, {})
    c.invoke("role", {"action": "fictional"}, lambda: 1)
    c.data["entries"][0]["value"] = 7
    c.data["custom"] = ["ok"]
    c.save()
    resumed = Journal(path, {})
    assert resumed.data["custom"] == ["ok"]
    assert resumed.invoke("role", {"action": "fictional"}, forbidden) == 7


def test_mixed_plain_old_compressed_and_high_entropy_frames_replay_exactly(tmp_path):
    path = tmp_path / "checkpoint.jsonl"
    first = Journal(path, {})
    entropy = base64.b64encode(random.Random(7).randbytes(16384)).decode("ascii")
    values = ["small", "虚构记录 " * 4096, entropy]
    for i, value in enumerate(values):
        first.invoke("role", {"action": i}, lambda value=value: value)
    lines = path.read_bytes().splitlines(keepends=True)
    assert "encoding" not in json.loads(lines[2])
    frame = json.loads(lines[4])
    assert frame["encoding"] == "zlib-base64-v1" and len(lines[4]) < frame["raw_bytes"] // 4
    assert "encoding" not in json.loads(lines[6])
    # Previous uncompressed JSONL stored this very same inner record, including sequence and Unicode.
    lines[4] = zlib.decompress(base64.b64decode(frame["data"], validate=True)) + b"\n"
    path.write_bytes(b"".join(lines))
    second = Journal(path, {})
    assert [second.invoke("role", {"action": i}, forbidden) for i in range(3)] == values
    second.observe_event({"event": "receipt", "elapsed_seconds": 0, "value": values[1]})
    third = Journal(path, {})
    assert third.data["entries"] == first.data["entries"]
    assert third.data["events"] == second.data["events"]


@pytest.mark.parametrize("corrupt", ["base64", "checksum", "short_stream", "trailing_stream", "length", "torn"])
def test_corrupt_or_unfinished_compressed_his_response_fails_closed(tmp_path, corrupt):
    path = tmp_path / "checkpoint.jsonl"
    journal = Journal(path, {})
    journal.invoke("business", {"operation": "order.save"}, lambda: "fictional receipt " * 1000)
    lines = path.read_bytes().splitlines(keepends=True)
    frame = json.loads(lines[-1])
    assert frame["encoding"] == "zlib-base64-v1"
    packed = base64.b64decode(frame["data"])
    if corrupt == "base64":
        frame["data"] = "!"
    elif corrupt == "length":
        frame["raw_bytes"] -= 1
    elif corrupt == "checksum":
        frame["data"] = base64.b64encode(packed[:-1] + bytes([packed[-1] ^ 1])).decode()
    elif corrupt == "short_stream":
        frame["data"] = base64.b64encode(packed[:-3]).decode()
    elif corrupt == "trailing_stream":
        frame["data"] = base64.b64encode(packed + zlib.compress(b"extra")).decode()
    lines[-1] = lines[-1][:17] if corrupt == "torn" else json.dumps(frame).encode() + b"\n"
    path.write_bytes(b"".join(lines))
    with pytest.raises(ValueError, match="reconciliation" if corrupt == "torn" else "compressed"):
        Journal(path, {})
    assert path.read_bytes() == b"".join(lines)


def test_incomplete_tail_is_repaired_only_after_resume_checks(tmp_path):
    path = tmp_path / "checkpoint.jsonl"
    c = Journal(path, {"id": 1})
    c.invoke("business", {"operation": "order.save"}, lambda: 4)
    with path.open("ab") as f:
        f.write(b'{"partial":')
    torn = path.read_bytes()
    with pytest.raises(ValueError, match="unchanged case"):
        Journal(path, {"id": 2})
    assert path.read_bytes() == torn
    resumed = Journal(path, {"id": 1})
    assert b'{"partial":' not in path.read_bytes()
    assert resumed.invoke("business", {"operation": "order.save"}, forbidden) == 4
    with path.open("ab") as f:
        f.write(b"{bad}\n")
    with pytest.raises(json.JSONDecodeError):
        Journal(path, {"id": 1})


def test_torn_outcome_retains_durable_intent_and_blocks_unsafe_replay(tmp_path):
    path = tmp_path / "checkpoint.jsonl"
    c = Journal(path, {})
    calls = []
    c.invoke("business", {"operation": "order.save"}, lambda: calls.append(1))
    lines = path.read_bytes().splitlines(keepends=True)
    path.write_bytes(b"".join(lines[:-1]) + lines[-1][:15])
    original = path.read_bytes()
    with pytest.raises(ValueError, match="reconciliation"):
        Journal(path, {})
    assert calls == [1] and path.read_bytes() == original


@pytest.mark.parametrize("stage,expected_calls", [("intent", 0), ("outcome", 1)])
def test_storage_failure_never_dispatches_twice(tmp_path, monkeypatch, stage, expected_calls):
    path = tmp_path / "checkpoint.jsonl"
    c = Journal(path, {})
    calls = []
    real_sync = os.fsync

    def fsync(fd):
        frame = records(path)[-1]
        if (frame["inflight"] is not None) == (stage == "intent"):
            raise OSError("fixture fsync failure")
        real_sync(fd)

    with monkeypatch.context() as m:
        m.setattr(os, "fsync", fsync)
        with pytest.raises(OSError, match="fsync"):
            c.invoke("business", {"operation": "order.save"}, lambda: calls.append(1))
    with pytest.raises(ValueError, match="storage failure"):
        c.invoke("business", {"operation": "order.save"}, lambda: calls.append(1))
    assert len(calls) == expected_calls


def test_short_writes_complete_one_frame_and_failed_partial_outcome_preserves_intent(tmp_path, monkeypatch):
    path = tmp_path / "checkpoint.jsonl"
    journal = Journal(path, {})
    original = os.write
    with monkeypatch.context() as m:
        m.setattr(os, "write", lambda fd, data: original(fd, data[:9]))
        journal.observe_event({"event": "fictional", "elapsed_seconds": 0})
    assert records(path)[-1]["events"][0]["event"] == "fictional"

    calls = []

    def partial_outcome(fd, data):
        if calls:
            original(fd, data[:13])
            raise OSError("fixture storage full")
        return original(fd, data)

    with monkeypatch.context() as m:
        m.setattr(os, "write", partial_outcome)
        with pytest.raises(OSError, match="storage full"):
            journal.invoke("business", {"operation": "order.save"}, lambda: calls.append("dispatched"))
    assert not path.read_bytes().endswith(b"\n")
    with pytest.raises(ValueError, match="storage failure"):
        journal.invoke("business", {"operation": "order.save"}, forbidden)
    with pytest.raises(ValueError, match="reconciliation"):
        Journal(path, {})
    assert calls == ["dispatched"]


def test_metadata_failure_after_dispatch_leaves_unsafe_intent(tmp_path):
    path = tmp_path / "checkpoint.jsonl"
    journal = Journal(path, {})
    calls = []

    def lost_metadata():
        raise OSError("fixture metadata unavailable")

    req = {"operation": "order.save"}
    with pytest.raises(OSError, match="metadata"):
        journal.invoke("business", req, lambda: calls.append(1), lost_metadata)
    with pytest.raises(ValueError, match="Unresolved"):
        journal.invoke("business", req, forbidden)
    with pytest.raises(ValueError, match="reconciliation"):
        Journal(path, {})
    assert calls == [1]


def test_open_writer_cannot_append_after_a_second_writer_resumed(tmp_path):
    path = tmp_path / "checkpoint.jsonl"
    stale = Journal(path, {"id": 1})
    current = Journal(path, {"id": 1})
    with pytest.raises(ValueError, match="another writer"):
        stale.invoke("business", {"operation": "order.save"}, forbidden)
    assert current.invoke("business", {"operation": "order.save"}, lambda: "new") == "new"


def test_an_active_registration_cannot_be_reopened_by_a_second_writer(tmp_path):
    path = tmp_path / "checkpoint.jsonl"
    first = Journal(path, {})
    registration = {"operation": "registration.create"}

    def register():
        first.observe_event({"event": "fixture_during_write", "elapsed_seconds": 0})
        with pytest.raises(ValueError, match="Another dispatcher"):
            Journal(path, {})
        return {"encounter": "fictional"}

    assert first.invoke("business", registration, register) == {"encounter": "fictional"}
    resumed = Journal(path, {})
    assert resumed.invoke("business", registration, forbidden) == {"encounter": "fictional"}


@contextmanager
def idle_fork():
    reading, writing = os.pipe()
    child = os.fork()
    if child == 0:
        # Emulate a helper between fork and exec. It does no journal or application work.
        os.close(writing)
        os.read(reading, 1)
        os._exit(0)
    try:
        yield child
    finally:
        os.close(writing)
        os.close(reading)
        os.waitpid(child, 0)


@pytest.mark.filterwarnings("ignore:This process .* is multi-threaded, use of fork.*:DeprecationWarning")
def test_idle_fork_does_not_hold_the_finished_dispatch_lock(tmp_path):
    path = tmp_path / "continuation.jsonl"
    journal = Journal(path, {})
    registration, order = {"operation": "registration.create"}, {"operation": "order.save"}
    requests = []
    in_callback, finish = Event(), Event()

    def register():
        requests.append("register")
        in_callback.set()
        assert finish.wait(10)
        return "fixture-registration"

    with ThreadPoolExecutor(max_workers=1) as worker:
        dispatch = worker.submit(journal.invoke, "business", registration, register)
        try:
            assert in_callback.wait(10)
            # A different thread forks the helper while the encounter worker owns the directory.
            with idle_fork() as child:
                finish.set()
                assert dispatch.result(timeout=10) == "fixture-registration"
                assert os.waitpid(child, os.WNOHANG) == (0, 0)
                journal.invoke("business", order, lambda: requests.append("order"))
                reopened = Journal(path, {})
                assert reopened.invoke("business", registration, forbidden) == "fixture-registration"
                assert reopened.invoke("business", order, forbidden) is None
                assert requests == ["register", "order"]
        finally:
            finish.set()


def test_idle_fork_during_fsync_does_not_hold_the_completed_frame_lock(tmp_path, monkeypatch):
    path = tmp_path / "continuation.jsonl"
    journal = Journal(path, {})
    fsync = os.fsync
    with ExitStack() as children:

        def fork_before_fsync(fd):
            children.enter_context(idle_fork())
            fsync(fd)

        with monkeypatch.context() as patch:
            patch.setattr(os, "fsync", fork_before_fsync)
            journal.save()
        # Probe nonblocking before the normal replay so a regression fails without waiting for the child.
        with path.open("rb") as probe:
            fcntl.flock(probe, fcntl.LOCK_EX | fcntl.LOCK_NB)
        assert Journal(path, {}).invoke("role", {"action": "fictional"}, lambda: 1) == 1


def test_inherited_callback_cannot_commit_or_unlock_the_parents_dispatch(tmp_path):
    path = tmp_path / "continuation.jsonl"
    journal = Journal(path, {})
    parent = os.getpid()
    registration = {"operation": "registration.create"}

    def register():
        child = os.fork()
        if child == 0:
            return "inherited callback"
        assert os.waitpid(child, 0) == (child, 0)
        with pytest.raises(ValueError, match="Another dispatcher"):
            Journal(path, {})
        return "parent receipt"

    try:
        result = journal.invoke("business", registration, register)
    except ValueError as error:
        if os.getpid() != parent:
            os._exit(0 if "after fork" in str(error) else 1)
        raise
    if os.getpid() != parent:
        os._exit(2)
    assert result == Journal(path, {}).invoke("business", registration, forbidden) == "parent receipt"


def test_separate_live_dispatcher_still_excludes_other_processes(tmp_path):
    path = tmp_path / "continuation.jsonl"
    entered, signal = os.pipe()
    release, done = os.pipe()
    registration = {"operation": "registration.create"}
    child = os.fork()
    if child == 0:
        os.close(entered)
        os.close(done)

        def register():
            os.write(signal, b"x")
            os.read(release, 1)
            return "fixture-registration"

        try:
            Journal(path, {}).invoke("business", registration, register)
        except BaseException:
            os._exit(1)
        os._exit(0)
    os.close(signal)
    os.close(release)
    try:
        assert os.read(entered, 1) == b"x"
        with pytest.raises(ValueError, match="Another dispatcher"):
            Journal(path, {})
    finally:
        os.close(done)
        os.close(entered)
        assert os.waitpid(child, 0) == (child, 0)
    assert Journal(path, {}).invoke("business", registration, forbidden) == "fixture-registration"


def test_interruption_resolution_and_recorded_parse_error_survive_resume(tmp_path):
    path = tmp_path / "checkpoint.jsonl"
    req = {"role": "doctor", "observation": {"action": "fictional"}}
    first = Journal(path, {})

    def unavailable():
        raise ModelCallError("fixture", retryable=True, reason_code="provider_unavailable", request_id="r1")

    with pytest.raises(EncounterDeferred):
        first.invoke("role", req, unavailable)
    second = Journal(path, {})
    assert second.data["interruptions"][0]["status"] == "waiting_retry"
    assert second.invoke("role", req, lambda: "ok") == "ok"
    with pytest.raises(json.JSONDecodeError):
        second.invoke("role", {"other": True}, lambda: json.loads("{"))
    third = Journal(path, {})
    assert third.data["interruptions"][0]["status"] == "response_recovered"
    assert third.invoke("role", req, forbidden) == "ok"
    with pytest.raises(json.JSONDecodeError):
        third.invoke("role", {"other": True}, forbidden)


def test_fictional_soap_encounter_replays_every_call_and_closure(tmp_path, monkeypatch):
    from test_medication_names import MODELS, catalogue
    from test_soap_visit import SoapActors, SoapHIS, SoapRole, diagonal, soap_case
    from twinhospital.linked.clinical import LinkedEncounterRunner
    from twinhospital.linked.formulary_search import FormularyDirectory
    from twinhospital.linked.linked_acceptance import linked_profiles

    directory = FormularyDirectory(catalogue())
    profiles, _ = linked_profiles(MODELS["tool_models"], factorial=True, scenario_design="emergency-v3")
    _, conditions = diagonal(profiles, 1)

    def execute():
        saved = Journal.open_for_ed(tmp_path / "continuation.json", {"run": "fictional-soap"})
        runner = LinkedEncounterRunner(
            saved.factory(SoapActors(False)),
            saved.backend(SoapHIS()),
            continuation=saved,
            medication_directory=directory,
            close_prescription_loop=True,
            medication_names_only=True,
            verify_document_facts=True,
            scenario_design="emergency-v3",
            shared_intake_directory=tmp_path / "intake",
            output_dir=tmp_path / "runs",
            limits={"max_note_revisions": 2},
        )
        result = runner.run_case(soap_case(directory), run_id="fixture:journal", **conditions)
        assert result["status"] == "completed", result.get("failure_reason")
        return result

    first = execute()
    monkeypatch.setattr(SoapRole, "respond", lambda *args: forbidden())
    monkeypatch.setattr(SoapHIS, "execute", lambda *args: forbidden())
    replay = execute()
    assert replay["events"] == first["events"]
    assert replay["artifacts"]["ed_closure"] == first["artifacts"]["ed_closure"]
    assert [c["observation_hash"] for c in replay["calls"]] == [c["observation_hash"] for c in first["calls"]]


@pytest.mark.parametrize("design,filename", [("emergency-v3", "continuation.jsonl")])
def test_execute_case_opens_the_v3_journal_before_creating_backend(tmp_path, monkeypatch, design, filename):
    from twinhospital.linked import run_batch

    class BackendReached(Exception):
        pass

    def backend(*args, **kwargs):
        raise BackendReached

    monkeypatch.setattr(run_batch, "_expected_run", lambda *args: {"scenario_design": design, "config_id": "fixture"})
    monkeypatch.setattr(run_batch, "admission_status", lambda *args: "open")
    monkeypatch.setattr(run_batch, "_batch_stopped", lambda *args: False)
    monkeypatch.setattr(run_batch, "BudgetedCamelFactory", lambda *args, **kwargs: object())
    monkeypatch.setattr(run_batch, "NativeOpenHISPort", backend)
    args = SimpleNamespace(
        batch="fixture",
        mode="linked-acceptance",
        close_prescription_loop=True,
        model_evidence=None,
        his_credentials=None,
        his_url="http://127.0.0.1:1",
    )
    with pytest.raises(BackendReached):
        run_batch.execute_case(
            {"case_id": "fictional", "data_kind": "synthetic"},
            args=args,
            config={"tool_models": {"tool_a": "fixture"}},
            acceptance_profile=run_batch.BASELINE_LABEL,
            mapping={},
            # The patched worker does not consult the ledger.
            ledger=None,  # pyright: ignore[reportArgumentType]
            batch_root=tmp_path,
        )
    assert [p.name for p in tmp_path.rglob("continuation.*")] == [filename]


@pytest.mark.filterwarnings("ignore:This process .* is multi-threaded, use of fork.*:DeprecationWarning")
@pytest.mark.parametrize("fork_helper", [False, True])
def test_failed_dispatch_holds_one_lock_through_index_publication(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, fork_helper: bool
) -> None:
    from twinhospital.linked import continuation, run_batch

    profile = {"label": run_batch.BASELINE_LABEL, "config_id": "fixture-config"}
    case = {"case_id": "fixture", "data_kind": "synthetic"}
    directory = tmp_path / case["case_id"] / profile["label"]
    acquisitions = []
    flock = continuation._journal_flock
    atomic = run_batch._atomic

    @contextmanager
    def counted(file, *, dispatch: bool = False) -> Iterator[None]:
        with flock(file, dispatch=dispatch):
            if dispatch:
                acquisitions.append(file)
            yield

    def assert_locked() -> None:
        fd = os.open(directory, os.O_RDONLY | os.O_DIRECTORY)
        try:
            with pytest.raises(BlockingIOError):
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        finally:
            os.close(fd)

    def publish(path: Path, value: dict) -> None:
        assert_locked()
        atomic(path, value)

    with ExitStack() as helpers:

        def fail() -> None:
            if fork_helper:
                helpers.enter_context(idle_fork())
            raise RuntimeError("fixture operation failed")

        def worker(ref: dict, **kwargs) -> None:
            journal = Journal.open_for_ed(directory / "continuation.json", {}, dispatch=kwargs["dispatch_scope"])
            try:
                journal.invoke("role", {}, fail)
            except RuntimeError:
                journal.observe_event({"event": "run_failed"})
                journal.save()
                raise

        monkeypatch.setattr(continuation, "_journal_flock", counted)
        monkeypatch.setattr(run_batch, "_atomic", publish)
        monkeypatch.setattr(run_batch, "execute_case_reference", worker)
        monkeypatch.setattr(run_batch, "_batch_stopped", lambda *args: False)
        indices, _ = run_batch.execute_continuation_schedule(
            [case],
            {"profiles": [profile]},
            args=SimpleNamespace(workers=1),
            config={},
            mapping={},
            # The patched worker does not consult the ledger.
            ledger=None,  # pyright: ignore[reportArgumentType]
            batch_root=tmp_path,
            stop_event=Event(),
            specification={"execution_policy": {}},
            session_log=tmp_path / "session.jsonl",
            session_id="fixture",
        )
        record = indices[0]["attempts"][profile["label"]]
        assert record["status"] == "driver_error"
        assert record["failure_reason"] == "fixture operation failed"
        assert len(acquisitions) == 1
        Journal(directory / "continuation.jsonl", {})
