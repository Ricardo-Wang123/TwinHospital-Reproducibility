"""Resume pharmacy work on completed assignments without opening an actor or replacing a run record."""

import json
import os
import sqlite3
from contextlib import ExitStack, closing
from pathlib import Path
from uuid import uuid4

from twinhospital.handoff.ed_readback import recorded_runs, verify_live_closure
from twinhospital.linked import fulfilment, v4_checks
from twinhospital.linked.clinical import _Execution
from twinhospital.linked.contracts import digest
from twinhospital.linked.emergency import DESIGN_V4, verified_closure
from twinhospital.linked.fhir_his import fhir_workflow
from twinhospital.linked.file_lock import acquire_exclusive
from twinhospital.linked.native_his import NativeOpenHISPort
from twinhospital.linked.native_observation import CaptureSession, IsolatedObservationDB, ObservedProtocolPort
from twinhospital.linked.protocol_his import PaperProtocolPort

FILENAME = "fulfilment.private.sqlite"


def stored_results(batch, *, run_id=None):
    path = Path(batch) / FILENAME
    if not path.is_file():
        return {}
    with closing(sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True)) as db:
        query = "SELECT run_id, result FROM fulfilment"
        rows = db.execute(query) if run_id is None else db.execute(query + " WHERE run_id = ?", (run_id,))
        return {key: json.loads(value) for key, value in rows}


def effective(run, stored):
    """Only a sidecar for the same signed closure can supersede the eligible in-run result."""
    result = run.get("fulfilment")
    extra = stored.get(run["run_id"])
    if extra and fulfilment.eligible(result):
        if extra["closure_hash"] != digest(run["artifacts"]["ed_closure"]):
            raise ValueError("Pharmacy result refers to another signed closure")
        return extra["fulfilment"], "after_the_fact"
    return result or {"status": "disabled"}, "in_run" if result is not None else "absent"


def open_capture(cfg, spec):
    """Recover our own unframed observation session after the backfill process exited."""
    from twinhospital.linked.batch_observation import deployment_metadata
    from twinhospital.linked.native_observation import PHARMACY_TABLES, TABLES

    db = IsolatedObservationDB(cfg.deploy)
    control = db.control()
    prior = control.get("session_id")
    session = prior or "capture_" + uuid4().hex
    if Path(session).name != session or not session.startswith("capture_"):
        raise ValueError("Invalid native observation session identifier")
    folder = cfg.batch / "pharmacy_observation" / session
    policy = {
        "batch": cfg.name,
        "purpose": "post_closure_fulfilment",
        "pharmacy_observation": "pharmacy_npc" in spec,
        "source_hashes": deployment_metadata(cfg.deploy)["source_hashes"],
    }
    if prior:
        meta_path = folder / "observation_session.json"
        if not meta_path.is_file():
            raise ValueError("Another observation session owns the batch's hospital instance")
        meta = json.loads(meta_path.read_bytes())
        if meta["session_id"] != prior or any(meta["policy"].get(k) != v for k, v in policy.items()):
            raise ValueError("Pharmacy observation belongs to another batch")
        if control["quarantined"] or control["request_id"]:
            raise ValueError("Reconcile the unresolved native pharmacy observation before resuming fulfilment")
        if policy["pharmacy_observation"]:
            db.tables = TABLES + PHARMACY_TABLES
        if db.coverage() != meta["coverage"]:
            raise ValueError("Native observation coverage changed during pharmacy recovery")
    capture = CaptureSession(folder, db=db, session_id=session)
    if not prior:
        capture.start(policy=policy)
    return capture


def fulfil_one(cfg, run, run_path, capture):
    events = []
    accounts = dict((run.get("fulfilment") or {}).get("write_accounts", {}))
    try:
        closure = verified_closure(run)
        if closure != run["artifacts"]["ed_closure"]:
            raise ValueError("Frozen clinical closure differs from its recorded readbacks")
        native_dir = run_path.parents[2] / "native"
        if not (native_dir / "native_state.json").is_file():
            raise ValueError("Original native assignment state is missing")
        native = NativeOpenHISPort(
            native_dir,
            credentials_path=cfg.credentials,
            base_url=cfg.his_url,
            audit_accounts=True,
            observation_deploy=cfg.deploy,
        )
        port = PaperProtocolPort(native)
        backend = ObservedProtocolPort(port, capture) if capture else port
        with ExitStack() as assignment:
            if cfg.his_interface == "fhir-r4":
                backend = assignment.enter_context(
                    fhir_workflow(backend, case_id=run["case_id"], run_id=run["run_id"], pharmacy_npc=True)
                )
            execution = _Execution.for_closed_pharmacy(run, backend)
            start = len(execution.events)
            signed = verify_live_closure(native, run)
            result = fulfilment.stage(execution, signed)
            events = execution.events[start:]
            accounts.update(fulfilment.account_evidence(execution))
    except Exception as exc:
        result = fulfilment.failure(exc)
    return {
        "closure_hash": digest(run["artifacts"].get("ed_closure")),
        "fulfilment": {**result, "write_accounts": accounts},
        "events": events,
    }


def fulfil_batch(cfg):
    spec = json.loads((cfg.batch / "specification.json").read_bytes())
    if (
        cfg.scenario_design != DESIGN_V4
        or spec.get("scenario_design") != DESIGN_V4
        or spec.get("batch", cfg.name) != cfg.name
        or spec.get("pharmacy_his_url", cfg.his_url) != cfg.his_url
        or (
            "pharmacy_his_project" in spec
            and spec["pharmacy_his_project"] != os.environ.get("TH_OPENHIS_PROJECT", "twinhospital-exp")
        )
    ):
        raise ValueError("fulfil requires the original emergency-v4 batch and its OpenHIS instance")
    cases = json.loads(cfg.path("manifest").read_bytes())["cases"]
    counts = {"completed": 0, "not_completed": 0, "skipped": 0}
    with ExitStack() as scope:
        lock = scope.enter_context((cfg.batch / "batch.lock").open("a"))
        acquire_exclusive(lock)
        if not (cfg.batch / "batch_summary.json").is_file():
            raise ValueError("Close the batch before running fulfil")
        path = cfg.batch / FILENAME
        os.close(os.open(path, os.O_CREAT | os.O_RDWR, 0o600))
        db = scope.enter_context(closing(sqlite3.connect(path)))
        db.execute("CREATE TABLE IF NOT EXISTS fulfilment (run_id TEXT PRIMARY KEY, result TEXT NOT NULL)")
        stored = stored_results(cfg.batch)
        capture = None
        for _, run, run_path, record in recorded_runs(cfg.batch, cases, include_prior=False):
            if run["status"] != "completed" or record.get("invalidated"):
                continue
            prior, _ = effective(run, stored)
            if not fulfilment.eligible(prior):
                counts["skipped"] += 1
                continue
            if capture is None and spec.get("native_observation"):
                from twinhospital.linked.batch_observation import _close_or_retain

                capture = open_capture(cfg, spec)
                scope.callback(_close_or_retain, capture)
            saved = fulfil_one(cfg, run, run_path, capture)
            with db:
                db.execute("INSERT OR REPLACE INTO fulfilment VALUES (?, ?)", (run["run_id"], json.dumps(saved)))
            counts[saved["fulfilment"]["status"]] += 1
    print(json.dumps(counts))
    return counts


def effective_trace(run, stored):
    """Use the same closure-bound pharmacy attempt in reports and ward replays."""
    result, source = effective(run, stored)
    if source == "after_the_fact":
        (closed,) = (i for i, e in enumerate(run["events"]) if e["event"] == "ed_encounter_closed")
        events = run["events"][: closed + 1] + stored[run["run_id"]]["events"]
        return {**run, "fulfilment": result, "events": events}, source
    return run, source


def report_result(run, spec, stored):
    trace, source = effective_trace(run, stored)
    result = trace.get("fulfilment") or {"status": "disabled"}
    checks = v4_checks.pharmacy_checks(trace)
    status, reason = result["status"], result.get("reason")
    if status == "completed" and checks.get("pharmacy_two_person_dispense") is not True:
        status, reason = "not_completed", "readback"
    try:
        details = v4_checks.write_account_details(trace)
    except (KeyError, ValueError, TypeError, IndexError, StopIteration, AttributeError):
        details = [{"verified": False, "source": "missing_account_evidence"}]
    return {
        "design": DESIGN_V4,
        "pharmacy_npc": spec.get(
            "pharmacy_npc", run.get("fulfilment") is not None and run["fulfilment"]["status"] != "disabled"
        ),
        "status": status,
        "reason": reason,
        "source": source,
        "checks": checks,
        "write_account_details": details,
    }
