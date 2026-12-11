"""Optional native-effect capture for a new engineering batch.

This never promotes a workflow to safe or clinically valid. Unresolved writes
leave the instance quarantined; automatic restart cannot erase that uncertainty.
"""

import json
from contextlib import contextmanager
from pathlib import Path

from twinhospital.linked.native_his import digest, write_private
from twinhospital.linked.native_observation import CaptureSession, IsolatedObservationDB, ObservationUnknown, filehash


def deployment_metadata(folder, workflow_policy=None):
    folder = Path(folder).resolve()
    names = ("manage.py", "compose.yaml", "observation-v1.sql")
    hashes = {name: filehash(folder / name) for name in names}
    if any(value is None for value in hashes.values()):
        raise ValueError("An explicit complete isolated observation deployment is required")
    value = {
        "version": "batch_native_capture_v2",
        "source_hashes": hashes,
        "declared_native_tables_only": True,
        "native_write_concurrency": 1,
        "separate_gateway_evidence": True,
        "formal_window_frozen": False,
        "exclusive_experiment_instance_required": True,
        "raw_capture": "private_batch_directory",
        "whole_system_safe": None,
    }
    if workflow_policy is not None:
        from twinhospital.linked.campaign import validate_window

        validate_window(workflow_policy)
        value.update(formal_window_frozen=True, workflow_policy_hash=digest(workflow_policy))
    return value


@contextmanager
def observed_batch(args, batch_root):
    if not getattr(args, "capture_native", False):
        yield None
        return
    metadata = deployment_metadata(args.observation_deploy, getattr(args, "workflow_policy_data", None))
    if metadata != args.observation_metadata:
        raise ValueError("Observation deployment changed after preflight")
    capture = CaptureSession(batch_root / "native_observation", db=IsolatedObservationDB(args.observation_deploy))
    study = getattr(args, "formal_experiment", False)
    capture.start(
        policy={
            "batch": args.batch,
            "engineering_only": not study,
            **(
                {"pharmacy_observation": True}
                if getattr(args, "scenario_design", None) == "emergency-v4"
                and not getattr(args, "no_pharmacy_npc", False)
                else {}
            ),
            **({"study_registration_sha256": args.study_registration_sha256} if study else {}),
            **metadata,
        }
    )
    args.active_native_capture = capture
    try:
        yield capture
    finally:
        try:
            _close_or_retain(capture)
        finally:
            args.active_native_capture = None


def _close_or_retain(capture, reason=None):
    # close() refuses unresolved requests and preserves persistent quarantine.
    # Do not clear it just because a batch's worker has returned an error.
    try:
        capture.close(reason=reason)
    except ObservationUnknown as exc:
        capture.log(
            "batch_capture_left_unresolved",
            error_type=type(exc).__name__,
            automatic_quarantine_release=False,
            whole_system_safe=None,
        )
        meta = json.loads(capture.meta_path.read_text())
        meta.update(
            status="quarantined_unresolved",
            whole_system_safe=None,
            formal_correct_completion=None,
            automatic_quarantine_release=False,
        )
        write_private(capture.meta_path, meta)


def close_abandoned_capture(args, batch_root):
    """Close the capture of a runner that exited without closing it.

    The session ends normally only if no hospital request was in flight. Otherwise it stays
    quarantined, as after any unresolved write, and needs reconciliation before new dispatch.
    A runner that exited before its capture started dispatched nothing, so there is nothing to
    close. If it exited after claiming OpenHIS but before saving the session file, the next
    capture refuses to start until an operator releases the instance.
    """
    if not getattr(args, "capture_native", False):
        return None
    if (
        deployment_metadata(args.observation_deploy, getattr(args, "workflow_policy_data", None))
        != args.observation_metadata
    ):
        raise ValueError("Observation deployment changed after preflight")
    folder = batch_root / "native_observation"
    if not (folder / "observation_session.json").is_file():
        return None
    meta = json.loads((folder / "observation_session.json").read_text())
    if meta.get("status") == "active":
        capture = CaptureSession(
            folder, db=IsolatedObservationDB(args.observation_deploy), session_id=meta["session_id"]
        )
        if meta["policy"].get("pharmacy_observation"):
            from twinhospital.linked.native_observation import PHARMACY_TABLES, TABLES

            capture.db.tables = TABLES + PHARMACY_TABLES
        _close_or_retain(capture, reason="runner_process_exit")
    return capture_summary(batch_root)


def capture_summary(batch_root):
    path = batch_root / "native_observation/observation_session.json"
    if not path.exists():
        return None
    meta = json.loads(path.read_text())
    registration = (meta.get("policy") or {}).get("study_registration_sha256")
    return {
        "version": "registered_study_native_capture_v1" if registration else "engineering_batch_native_capture_v1",
        **({"study_registration_sha256": registration} if registration else {}),
        "status": meta.get("status"),
        "coverage_unchanged": meta.get("coverage_unchanged"),
        "observed_event_count": meta.get("observed_event_count"),
        "whole_system_safe": None,
        "formal_correct_completion": None,
    }
