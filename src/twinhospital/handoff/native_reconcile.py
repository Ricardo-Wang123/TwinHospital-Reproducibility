"""Release an OpenHIS instance that a closed batch left quarantined, when no unresolved request left a trace.

A write that fails or goes unanswered quarantines the instance, because its effect is unknown
(linked/native_observation.py). The request's window stays framed on the control
row, so anything the request commits, even late, is captured in that window. Reconciliation releases
the quarantine and closes the batch's observation session as usual only when, for every unresolved
request, the window holds no committed row, the rows in its scope equal the snapshot taken before it,
and enough time has passed for a late commit. Anything else stays quarantined for a person.
"""

import fcntl
import json
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, cast

from twinhospital.linked.batch_observation import capture_summary, deployment_metadata
from twinhospital.linked.native_his import digest, write_private
from twinhospital.linked.native_observation import PHARMACY_TABLES, TABLES, CaptureSession, q

POLICY = "native_quarantine_reconciliation_v1"
SETTLE_SECONDS = 600
OBSERVED = frozenset(
    {"response_and_readback_observed", "authorization_rejected_no_write_observed", "pharmacy_refused_no_write_observed"}
)
RELEASE = (
    "BEGIN; SELECT 1 FROM th_observation_v1.control WHERE singleton FOR UPDATE; "
    "DO $$ BEGIN IF NOT EXISTS(SELECT 1 FROM th_observation_v1.control WHERE singleton AND session_id={s} "
    "AND quarantined) THEN RAISE EXCEPTION 'Observation owner or quarantine mismatch'; END IF; END $$; "
    "UPDATE th_observation_v1.control SET request_id=NULL,quarantined=false,reason=NULL,"
    "updated_at=clock_timestamp() WHERE singleton AND session_id={s}; "
    "UPDATE th_observation_v1.session SET status='active' WHERE session_id={s}; COMMIT;"
)


def _when(value):
    return datetime.fromisoformat(str(value).replace("Z", "+00:00"))


def unresolved_requests(journal):
    """Each request with an intent but no observed outcome in the journal, with its outcome if any."""
    intents, outcomes = {}, {}
    with open(journal, encoding="utf-8") as stream:
        for line in stream:
            if not line.strip():
                continue
            row = json.loads(line)
            if row.get("event") == "business_request_intent":
                intents[row["request_id"]] = row
            elif row.get("event") == "business_request_outcome":
                outcomes[row["request_id"]] = row
    return [
        (intent, outcomes.get(request))
        for request, intent in intents.items()
        if (outcomes.get(request) or {}).get("status") not in OBSERVED
    ]


def no_native_effect(db, folder, session, intent, outcome, now):
    """The evidence that one unresolved request committed nothing; ValueError when it is not shown."""
    request = intent["request_id"]
    waited = (now - _when((outcome or intent)["at"])).total_seconds()
    if waited < SETTLE_SECONDS:
        raise ValueError(f"Request {request} ended {int(waited)} s ago; wait {SETTLE_SECONDS} s for a late commit.")
    window = db.request_events(session, request)
    if window:
        raise ValueError(f"Request {request} committed {len(window)} native rows; reconcile it by hand.")
    before_path = folder / f"{request}_before.json"
    if not before_path.is_file():
        raise ValueError(f"Request {request} has no snapshot of its scope.")
    before = json.loads(before_path.read_text(encoding="utf-8"))
    if db.snapshot(intent["scope"]) != before:
        raise ValueError(f"The rows in the scope of request {request} changed; reconcile it by hand.")
    after_path = folder / f"{request}_uncertain_after.json"
    if after_path.is_file() and json.loads(after_path.read_text(encoding="utf-8")) != before:
        raise ValueError(f"The rows in the scope of request {request} changed when it failed.")
    return {
        "request_id": request,
        "operation": intent.get("operation"),
        "outcome": (outcome or {}).get("status", "no_outcome_recorded"),
        "error_type": (outcome or {}).get("error_type"),
        "ended_at": (outcome or intent)["at"],
        "window_rows": 0,
        "scope_rows_unchanged": True,
        "scope_snapshot_sha256": digest(before),
        "waited_seconds": int(waited),
    }


def reconcile_batch(batch_root, specification, db, *, now=None, pharmacy_session=None):
    """Release the quarantine a closed batch left, when no unresolved request left a native effect."""
    root = Path(batch_root)
    folder = root / "native_observation"
    if pharmacy_session:
        if Path(pharmacy_session).name != pharmacy_session or not pharmacy_session.startswith("capture_"):
            raise ValueError("Invalid pharmacy observation session")
        folder = root / "pharmacy_observation" / pharmacy_session
    summary_path, meta_path = root / "batch_summary.json", folder / "observation_session.json"
    if not summary_path.is_file():
        raise ValueError("The batch has no summary. If its runner exited, close it first.")
    if not meta_path.is_file():
        raise ValueError("The batch has no observation session.")
    meta = json.loads(meta_path.read_text(encoding="utf-8"))
    previous = meta.get("status")
    policy = meta.get("policy", {})
    if pharmacy_session and (
        meta["session_id"] != pharmacy_session
        or policy.get("purpose") != "post_closure_fulfilment"
        or policy.get("batch") != root.name
    ):
        raise ValueError("Pharmacy observation belongs to another batch")
    if previous != "quarantined_unresolved" and not (pharmacy_session and previous == "active"):
        raise ValueError(f"The batch left no quarantined observation session (status {previous}).")
    expected = (policy if pharmacy_session else specification.get("native_observation") or {}).get("source_hashes")
    if not expected or deployment_metadata(db.deployment_dir)["source_hashes"] != expected:
        raise ValueError("The OpenHIS deployment differs from the one that ran the batch.")
    session = meta["session_id"]
    if policy.get("pharmacy_observation"):
        db.tables = TABLES + PHARMACY_TABLES
    now = now or datetime.now(UTC)
    with (root / "batch.lock").open("a") as lock:
        # Fails at once while a runner still holds the batch.
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        capture = CaptureSession(folder, db=db, session_id=session)
        with capture.lock():
            control = db.control()
            if control.get("session_id") != session:
                raise ValueError("The instance is not quarantined by this batch.")
            if pharmacy_session and control.get("request_id") and not control.get("quarantined"):
                db.quarantine(session, "pharmacy_process_exit")
            elif not control.get("quarantined"):
                raise ValueError("The instance is not quarantined by this batch.")
            pending = unresolved_requests(capture.journal)
            if not pending:
                raise ValueError("The journal shows no unresolved request.")
            framed = control.get("request_id")
            if framed is not None and framed not in {intent["request_id"] for intent, _ in pending}:
                raise ValueError("The instance is framed on a request the journal does not show as unresolved.")
            evidence = [no_native_effect(db, folder, session, intent, outcome, now) for intent, outcome in pending]
            for item in evidence:
                capture.log("business_request_reconciled", policy=POLICY, native_effect=False, **item)
            db.sql(RELEASE.format(s=q(session)))
        closed = capture.close(reason="reconciled_no_native_effect")
        record = {"policy": POLICY, "previous_status": previous, "reconciled_at": now.isoformat(), "requests": evidence}
        write_private(meta_path, {**closed, "reconciliation": record})
        if not pharmacy_session:
            summary = json.loads(summary_path.read_text(encoding="utf-8"))
            summary["native_observation"] = {
                **cast(dict[str, Any], capture_summary(root)),
                "reconciliation": {key: value for key, value in record.items() if key != "requests"}
                | {"requests": len(evidence)},
            }
            write_private(summary_path, summary)
    return {
        "status": closed["status"],
        "previous_status": previous,
        "reconciled_requests": len(evidence),
        "operations": sorted({item["operation"] for item in evidence if item["operation"]}),
    }


def reconcile(config):
    """``handoff.run reconcile``: reconcile the configured batch on its own OpenHIS instance."""
    from twinhospital.linked.native_observation import IsolatedObservationDB

    specification = json.loads((config.batch / "specification.json").read_bytes())
    db = IsolatedObservationDB(config.deploy)
    pharmacy_session = None
    if (config.batch / "pharmacy_observation").is_dir():
        session = db.control().get("session_id")
        if (
            isinstance(session, str)
            and session.startswith("capture_")
            and Path(session).name == session
            and (config.batch / "pharmacy_observation" / session / "observation_session.json").is_file()
        ):
            pharmacy_session = session
    result = reconcile_batch(config.batch, specification, db, pharmacy_session=pharmacy_session)
    print(json.dumps({"batch": config.name, **result}, ensure_ascii=False))
    return result
