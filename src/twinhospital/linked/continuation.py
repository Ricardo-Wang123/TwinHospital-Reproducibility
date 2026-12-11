"""Durable continuation of one encounter after a provider interruption."""

import base64
import fcntl
import json
import os
import time
import zlib
from collections import deque
from collections.abc import Callable, Iterator
from concurrent.futures import FIRST_COMPLETED, ThreadPoolExecutor, wait
from contextlib import ExitStack, contextmanager
from copy import deepcopy
from datetime import UTC, datetime
from pathlib import Path
from threading import RLock
from typing import TYPE_CHECKING, Any, Never, Self, cast

from twinhospital.linked.contracts import digest
from twinhospital.linked.file_lock import acquire_exclusive
from twinhospital.linked.json_boundary import DuplicateJSONKeyError
from twinhospital.linked.native_his import NativeBlocked, NativeError, NativeRejected, NativeTransportError
from twinhospital.linked.native_pharmacy import OPERATORS
from twinhospital.linked.provider import ModelCallError
from twinhospital.linked.response_contracts import ResponseBoundaryError

POLICY = {
    "version": "encounter_continuation_v2",
    "retry_unit": "same_run_same_encounter_same_condition",
    "dispatch": "retryable_provider_and_registration_interruptions_go_to_queue_tail",
    "completed_effects": "reconstruct_from_recorded_responses_without_repeating_requests",
    "uncertain_business_effects": "require_reconciliation_before_replay",
    "completion": "verified_payment_not_queue_removal",
}

RESUMABLE_BUSINESS = {"registration.create", *OPERATORS}


class EncounterDeferred(RuntimeError):
    def __init__(self, issue: dict[str, Any]) -> None:
        super().__init__("Encounter is waiting for retry")
        self.issue = deepcopy(issue)


class _EncounterReplay:
    if TYPE_CHECKING:

        def _load(self) -> dict[str, Any]: ...
        def _save_step(self) -> None: ...

    def __init__(self, path: Path | str, identity: dict[str, Any], *, retry_output_limit: bool = False) -> None:
        self.path = Path(path)
        self.resuming = self.path.exists()
        self.data: dict[str, Any] = (
            self._load()
            if self.resuming
            else {
                "policy": POLICY,
                "identity": deepcopy(identity),
                "entries": [],
                "events": [],
                "interruptions": [],
                "segments": 0,
                "started_at": datetime.now(UTC).isoformat(),
                "monotonic_origin": time.monotonic(),
            }
        )
        if self.data["identity"] != identity or self.data["policy"] != POLICY:
            raise ValueError("Continuation requires the unchanged case, condition, models and implementation")
        if self.resuming and self.data.get("retry_output_limit", False) != retry_output_limit:
            raise ValueError("Continuation requires the original output-limit retry policy")
        if retry_output_limit:
            self.data["retry_output_limit"] = True
        if self.data.get("inflight") and self.data["inflight"].get("operation") not in RESUMABLE_BUSINESS:
            raise ValueError("Unresolved external request requires reconciliation before continuation")
        self.clock_origin = self.data.get("monotonic_origin")
        if self.clock_origin is None:
            age = datetime.now(UTC) - datetime.fromisoformat(self.data["started_at"])
            self.clock_origin = time.monotonic() - age.total_seconds()
        previous_elapsed = self.data["events"][-1]["elapsed_seconds"] if self.data["events"] else 0
        if time.monotonic() - self.clock_origin < previous_elapsed:
            raise ValueError("The saved encounter clock cannot continue from its last recorded event")
        self.position = 0
        self.event_position = 0
        self.last_entry = None
        self.data["segments"] += 1
        self._save_step()

    def invoke(self, kind: str, request: Any, function: Callable[..., Any], metadata: Any = None) -> Any:
        self.last_entry = None
        request_hash = digest(request)
        if self.position < len(self.data["entries"]):
            entry = self.data["entries"][self.position]
            if (entry["kind"], entry["request_hash"]) != (kind, request_hash):
                raise ValueError("Continuation diverged from recorded inputs; no new request dispatched")
            self.position += 1
            self.last_entry = {**deepcopy(entry), "replayed": True}
            if "error" in entry:
                self.raise_recorded(entry["error"])
            return deepcopy(entry["value"])
        for issue in self.data["interruptions"]:
            if (
                issue["entry_position"] == self.position
                and issue["status"] == "waiting_retry"
                and issue["request_hash"] != request_hash
            ):
                raise ValueError("The resumed request differs from the interrupted request")
        registration = kind == "business" and request.get("operation") == "registration.create"
        inflight = {"kind": kind, "request_hash": request_hash}
        if kind == "business" and request["operation"] in RESUMABLE_BUSINESS:
            inflight["operation"] = request["operation"]
        if self.data.get("inflight") and self.data["inflight"] != inflight:
            raise ValueError("The resumed request differs from the registered in-flight operation")
        self.data["inflight"] = inflight
        self._save_step()
        started = time.monotonic()
        entry = {
            "kind": kind,
            "request_hash": request_hash,
            "execution_segment": self.data["segments"],
            "started_at": datetime.now(UTC).isoformat(),
        }
        try:
            value = function()
            entry["value"] = deepcopy(value)
        except (json.JSONDecodeError, DuplicateJSONKeyError, ResponseBoundaryError) as exc:
            entry["error"] = self.record_error(exc)
            raise
        except ModelCallError as exc:
            self.data.pop("inflight", None)
            truncated = (
                self.data.get("retry_output_limit")
                and exc.reason_code == "completion_length_limit"
                and bool(exc.request_id)
            )
            if kind != "role" or not (exc.retryable or truncated):
                self._save_step()
                raise
            issue = {
                "number": len(self.data["interruptions"]) + 1,
                "occurred_at": datetime.now(UTC).isoformat(),
                "request_id": exc.request_id,
                "reason_code": exc.reason_code,
                "entry_position": self.position,
                "request_hash": request_hash,
                "status": "waiting_retry",
                "event_class": "model_execution",
                "owner": "dispatcher",
                "resolved_at": None,
            }
            issue["operation"] = {
                "role": request["role"],
                "name": request["observation"]["action"],
                "execution_segment": self.data["segments"],
                "elapsed_start_seconds": started - cast(float, self.clock_origin),
                "elapsed_end_seconds": time.monotonic() - cast(float, self.clock_origin),
            }
            self.data["interruptions"].append(issue)
            self._save_step()
            raise EncounterDeferred(issue) from None
        except NativeError as exc:
            if kind == "business" and request["operation"] in OPERATORS:
                entry["error"] = {
                    "type": "pharmacy",
                    "error": "NativeRejected" if isinstance(exc, NativeRejected) else type(exc).__name__,
                    "message": str(exc),
                    "path": getattr(exc, "path", ""),
                }
                raise
            if not isinstance(exc, NativeTransportError):
                raise
            if not registration:
                raise
            issue = {
                "number": len(self.data["interruptions"]) + 1,
                "occurred_at": datetime.now(UTC).isoformat(),
                "request_id": request["context"]["action_request_id"],
                "reason_code": "registration_readback_pending",
                "entry_position": self.position,
                "request_hash": request_hash,
                "status": "waiting_retry",
                "event_class": "model_execution",
                "owner": "dispatcher",
                "resolved_at": None,
            }
            issue["operation"] = {
                "role": request["context"]["role"],
                "name": request["operation"],
                "execution_segment": self.data["segments"],
                "elapsed_start_seconds": started - cast(float, self.clock_origin),
                "elapsed_end_seconds": time.monotonic() - cast(float, self.clock_origin),
            }
            self.data["interruptions"].append(issue)
            self._save_step()
            raise EncounterDeferred(issue) from None
        except BaseException:
            if kind != "business":
                self.data.pop("inflight", None)
                self._save_step()
            raise
        finally:
            if "value" in entry or "error" in entry:
                entry["elapsed_seconds"] = time.monotonic() - started
                entry["metadata"] = deepcopy(metadata() if metadata else {})
                self.data.pop("inflight", None)
                self.data["entries"].append(entry)
                self.position += 1
                self.last_entry = {**deepcopy(entry), "replayed": False}
                for issue in self.data["interruptions"]:
                    if issue["entry_position"] == self.position - 1 and issue["resolved_at"] is None:
                        issue.update(
                            status="response_recovered",
                            resolved_at=datetime.now(UTC).isoformat(),
                            recovery_request_id=entry["metadata"].get("last_request_id"),
                            recovery_segment=entry["execution_segment"],
                        )
                self._save_step()
        return deepcopy(value)

    def observe_event(self, row: dict[str, Any]) -> tuple[dict[str, Any], bool]:
        transient = row["event"] in {"provider_retry_queued", "native_registration_retry_queued", "run_failed"} or (
            row["event"] == "role_call" and row.get("status") == "waiting_retry"
        )
        if transient:
            return row, False
        if self.event_position < len(self.data["events"]):
            old = self.data["events"][self.event_position]
            if old["event"] != row["event"]:
                raise ValueError("Continuation event order changed; unchanged implementation required")
            self.event_position += 1
            return deepcopy(old), True
        self.data["events"].append(deepcopy(row))
        self.event_position += 1
        self._save_step()
        return row, False

    @staticmethod
    def record_error(exc: Any) -> dict[str, Any]:
        row = {"type": type(exc).__name__, "parse_metadata": deepcopy(getattr(exc, "parse_metadata", None))}
        if isinstance(exc, json.JSONDecodeError):
            row.update(msg=exc.msg, doc=exc.doc, pos=exc.pos)
        elif isinstance(exc, DuplicateJSONKeyError):
            row["doc"] = exc.doc
        else:
            row.update(response=deepcopy(exc.response), reason=exc.boundary_reason)
        return row

    @staticmethod
    def raise_recorded(row: dict[str, Any]) -> Never:
        if row["type"] == "pharmacy":
            from twinhospital.linked.native_observation import ObservationUnknown

            if row["error"] == "NativeRejected":
                raise NativeRejected(row["path"], row["message"])
            error = {
                "NativeTransportError": NativeTransportError,
                "NativeBlocked": NativeBlocked,
                "ObservationUnknown": ObservationUnknown,
            }.get(row["error"], NativeError)
            raise error(row["message"])
        if row["type"] == "JSONDecodeError":
            exc = json.JSONDecodeError(row["msg"], row["doc"], row["pos"])
        elif row["type"] == "DuplicateJSONKeyError":
            exc = DuplicateJSONKeyError(row["doc"])
        else:
            exc = ResponseBoundaryError(row["response"], row["reason"])
        # Replay restores the parse metadata attached by the transport.
        exc.parse_metadata = deepcopy(row.get("parse_metadata"))  # pyright: ignore[reportAttributeAccessIssue]
        raise exc

    def factory(self, original: Any) -> Any:
        continuation = self

        class Factory:
            def session(self, scope, role, model_family=None):
                delegate = original.session(scope, role, model_family)

                class Session:
                    def __getattr__(self, name):
                        return getattr(delegate, name)

                    def respond(self, observation):
                        def metadata():
                            return {
                                key: deepcopy(getattr(delegate, key, None))
                                for key in (
                                    "last_request_id",
                                    "last_usage",
                                    "last_parse_metadata",
                                    "model_name",
                                    "memory_policy",
                                )
                            }

                        for key, value in metadata().items():
                            setattr(self, key, deepcopy(value))
                        self.replayed = False
                        self.observed_seconds = None
                        try:
                            return continuation.invoke(
                                "role",
                                {
                                    "scope": scope,
                                    "role": role,
                                    "model_family": model_family,
                                    "observation": observation,
                                },
                                lambda: delegate.respond(observation),
                                metadata,
                            )
                        finally:
                            entry = continuation.last_entry
                            if entry and entry["kind"] == "role":
                                for key, value in entry.get("metadata", {}).items():
                                    setattr(self, key, deepcopy(value))
                                self.replayed = entry["replayed"]
                                self.observed_seconds = entry["elapsed_seconds"]
                                self.observed_started_at = entry["started_at"]
                                self.origin_segment = entry["execution_segment"]
                            else:
                                for key, value in metadata().items():
                                    setattr(self, key, deepcopy(value))

                return Session()

        return Factory()

    def backend(self, original: Any) -> Any:
        continuation = self

        class Backend:
            def __getattr__(self, name):
                return getattr(original, name)

            def execute(self, operation, payload, context):
                return continuation.invoke(
                    "business",
                    {"operation": operation, "payload": payload, "context": context},
                    lambda: original.execute(operation, payload, context),
                    lambda: {"last_request_id": context.get("action_request_id")},
                )

        return Backend()

    def timestamp(self, key: str) -> str:
        return self.invoke("timestamp", key, lambda: datetime.now(UTC).isoformat())


@contextmanager
def _journal_flock(file, *, dispatch=False):
    owner = os.getpid()
    if dispatch:
        try:
            fcntl.flock(file, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise ValueError("Another dispatcher is using this encounter continuation") from None
    else:
        acquire_exclusive(file)
    try:
        yield
    finally:
        # fork duplicates the open file description. Release our completed critical section
        # even while a pre-exec helper still holds a descriptor; only its owner may unlock it.
        if os.getpid() == owner:
            fcntl.flock(file, fcntl.LOCK_UN)


class JournaledEncounterContinuation(_EncounterReplay):
    """ED JSONL. Each complete line is a v1 record or an independent zlib-base64-v1 envelope.

    The compressed bytes contain the same UTF-8 record, including its sequence. A missing newline denotes
    an uncommitted tail. A malformed complete frame, sequence gap or corrupt compressed stream stops replay.
    """

    MIN_COMPRESS_BYTES = 4096
    ENCODING = "zlib-base64-v1"

    @classmethod
    def _encode(cls, record):
        raw = json.dumps(record, ensure_ascii=False, allow_nan=False, separators=(",", ":")).encode("utf-8")
        if len(raw) >= cls.MIN_COMPRESS_BYTES:
            packed = zlib.compress(raw, level=1)
            # A base64 payload costs four bytes per three compressed bytes, before the envelope.
            if 4 * ((len(packed) + 2) // 3) < len(raw) * 0.9:
                envelope = {
                    "encoding": cls.ENCODING,
                    "raw_bytes": len(raw),
                    "data": base64.b64encode(packed).decode("ascii"),
                }
                encoded = json.dumps(envelope, separators=(",", ":")).encode("ascii")
                if len(encoded) <= len(raw) * 0.9:
                    return encoded + b"\n"
        return raw + b"\n"

    @classmethod
    def _decode(cls, raw):
        row = json.loads(raw)
        if "encoding" not in row:
            return row
        if row.get("encoding") != cls.ENCODING or type(row.get("raw_bytes")) is not int or row["raw_bytes"] <= 0:
            raise ValueError("Invalid continuation journal frame encoding or length")
        try:
            packed = base64.b64decode(row["data"], validate=True)
            decoder = zlib.decompressobj()
            body = decoder.decompress(packed, row["raw_bytes"] + 1)
            if len(body) != row["raw_bytes"] or not decoder.eof or decoder.unused_data or decoder.unconsumed_tail:
                raise ValueError("Invalid compressed frame length or stream boundary")
            return json.loads(body)
        except (KeyError, TypeError, ValueError, OverflowError, zlib.error):
            raise ValueError("Invalid compressed continuation journal frame") from None

    @classmethod
    def open_for_ed(
        cls,
        snapshot: Path,
        identity: dict[str, Any],
        *,
        retry_output_limit: bool = False,
        dispatch: ExitStack | None = None,
    ) -> Self:
        snapshot = Path(snapshot)
        journal = snapshot.with_suffix(".jsonl")
        if snapshot.exists():
            raise ValueError("Recover a snapshot encounter with the release that created it")
        return cls(journal, identity, retry_output_limit=retry_output_limit, dispatch=dispatch)

    def __init__(
        self,
        path: Path,
        identity: dict[str, Any],
        *,
        retry_output_limit: bool = False,
        dispatch: ExitStack | None = None,
    ) -> None:
        self._sequence = 0
        self._size = self._valid_end = 0
        self._entries = self._events = 0
        self._failed = False
        self._process_id = os.getpid()
        self._thread_lock = RLock()
        self._owns_directory = False
        directory = Path(path).parent
        directory.mkdir(mode=0o700, parents=True, exist_ok=True)
        # The dispatcher owns this scope through failure handling and index publication.
        # Standalone replay callers keep the original per-operation lock lifetime.
        with ExitStack() as local:
            owner = dispatch if dispatch is not None else local
            owner.enter_context(self._exclusive_dispatch(directory))
            super().__init__(path, identity, retry_output_limit=retry_output_limit)

    def _require_process_owner(self):
        if os.getpid() != self._process_id:
            raise ValueError("Reopen the encounter continuation after fork before dispatch")

    @contextmanager
    def _exclusive_dispatch(self, directory: Path) -> Iterator[None]:
        # A registration may be reconciled on restart, but never while the original dispatcher is in flight.
        # The bound callback may synchronously record an event on this same instance.
        self._require_process_owner()
        with self._thread_lock:
            if self._owns_directory:
                yield
                return
            fd = os.open(directory, os.O_RDONLY | os.O_DIRECTORY)
            try:
                with _journal_flock(fd, dispatch=True):
                    self._owns_directory = True
                    try:
                        yield
                    finally:
                        self._owns_directory = False
            finally:
                os.close(fd)

    def _load(self):
        state = None
        with self.path.open("rb") as stream, _journal_flock(stream):
            for raw in stream:
                if not raw.endswith(b"\n"):
                    # Only an unterminated final frame may be discarded. The next append repairs it after
                    # the base class checks identity, clock and inflight state; a refused replay leaves it intact.
                    break
                row = self._decode(raw)
                if row.get("sequence") != self._sequence or row.get("version") != 1:
                    raise ValueError("Invalid continuation journal sequence or version")
                if "snapshot" in row:
                    state = row["snapshot"]
                else:
                    if state is None:
                        raise ValueError("Continuation journal has no initial snapshot")
                    state["entries"].extend(row["entries"])
                    state["events"].extend(row["events"])
                    state["interruptions"] = row["interruptions"]
                    state["segments"] = row["segments"]
                    if row["inflight"] is None:
                        state.pop("inflight", None)
                    else:
                        state["inflight"] = row["inflight"]
                self._sequence += 1
                self._valid_end += len(raw)
            self._size = os.fstat(stream.fileno()).st_size
        if state is None:
            raise ValueError("Continuation journal has no committed initial snapshot")
        self._entries, self._events = len(state["entries"]), len(state["events"])
        return state

    def invoke(self, kind: str, request: Any, function: Callable[..., Any], metadata: Any = None) -> Any:
        with self._exclusive_dispatch(self.path.parent):
            inflight = self.data.get("inflight")
            if self._failed or (inflight and inflight.get("operation") not in RESUMABLE_BUSINESS):
                raise ValueError("Unresolved external request or storage failure; reopen for recovery before dispatch")
            return super().invoke(kind, request, function, metadata)

    def observe_event(self, row: dict[str, Any]) -> tuple[dict[str, Any], bool]:
        with self._exclusive_dispatch(self.path.parent):
            return super().observe_event(row)

    def _save_step(self):
        if self._sequence == 0:
            return self._append({"snapshot": self.data})
        self._append(
            {
                "entries": self.data["entries"][self._entries :],
                "events": self.data["events"][self._events :],
                "interruptions": self.data["interruptions"],
                "segments": self.data["segments"],
                "inflight": self.data.get("inflight"),
            }
        )

    def save(self) -> None:
        # An explicit save may include an edit to an older entry or a caller-defined field.
        with self._exclusive_dispatch(self.path.parent):
            self._append({"snapshot": self.data})

    def _append(self, fields):
        self._require_process_owner()
        if self._failed:
            raise ValueError("Reopen the continuation after a storage failure")
        try:
            data = self._encode({"version": 1, "sequence": self._sequence, **fields})
            fresh = self._sequence == 0
            flags = os.O_WRONLY | os.O_APPEND | (os.O_CREAT | os.O_EXCL if fresh else 0)
            with os.fdopen(os.open(self.path, flags, 0o600), "ab", buffering=0) as stream, _journal_flock(stream):
                fd = stream.fileno()
                if os.fstat(fd).st_size != self._size:
                    raise ValueError("Continuation journal changed in another writer; reopen before dispatch")
                if self._valid_end < self._size:
                    os.ftruncate(fd, self._valid_end)
                remaining = memoryview(data)
                while remaining:
                    written = os.write(fd, remaining)
                    if written == 0:
                        raise OSError("Continuation journal append did not advance")
                    remaining = remaining[written:]
                os.fsync(fd)
                if fresh:
                    parent_fd = os.open(self.path.parent, os.O_RDONLY | os.O_DIRECTORY)
                    try:
                        os.fsync(parent_fd)
                    finally:
                        os.close(parent_fd)
        except BaseException:
            self._failed = True
            raise
        self._sequence += 1
        self._size = self._valid_end = self._valid_end + len(data)
        self._entries, self._events = len(self.data["entries"]), len(self.data["events"])


def run_retry_queue(
    units: Any,
    execute: Callable[..., Any],
    *,
    workers: int = 1,
    stopped: Callable[..., Any] = lambda: False,
    on_requeue: Callable[..., Any] = lambda unit, dispatch, delay: None,
    retry_seconds: float = 30,
    retry_target: Callable[..., Any] | None = None,
) -> tuple[list[Any], list[Any]]:
    """Release a worker on interruption; dispatch other units before retrying."""
    ready = deque((unit, 0, 1) for unit in units)
    active = {}
    completed = []
    with ThreadPoolExecutor(max_workers=workers) as pool:
        while ready or active:
            stopping = stopped()
            now = time.monotonic()
            if not stopping:
                for _ in range(len(ready)):
                    if len(active) >= workers:
                        break
                    unit, due, dispatch = ready.popleft()
                    if due > now:
                        ready.append((unit, due, dispatch))
                        continue
                    active[pool.submit(execute, unit, dispatch)] = (unit, dispatch)
            if not active:
                if stopping:
                    break
                delay = max(0, min(item[1] for item in ready) - time.monotonic())
                time.sleep(min(delay, 1))
                continue
            done, _ = wait(active, timeout=1, return_when=FIRST_COMPLETED)
            for future in done:
                unit, dispatch = active.pop(future)
                result = future.result()
                if retry_target is None:
                    target = (unit, dispatch + 1) if result.get("status") == "waiting_retry" else None
                else:
                    target = retry_target(unit, dispatch, result)
                if target is not None:
                    delay = min(retry_seconds * 2 ** min(dispatch - 1, 3), 300)
                    on_requeue(unit, dispatch, delay)
                    next_unit, next_dispatch = target
                    ready.append((next_unit, time.monotonic() + delay, next_dispatch))
                else:
                    completed.append((unit, result))
    return completed, [unit for unit, _, _ in ready]
