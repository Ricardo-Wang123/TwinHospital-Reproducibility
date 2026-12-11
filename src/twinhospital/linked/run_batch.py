"""Resume-safe execution of the paper's existing conditions on native OpenHIS.

Engineering batches are not clinical validation. Every result, failure and
unavailable paired input is retained; resuming never reruns a completed attempt.
Use a new batch name after implementation changes and record the old batch.
"""

from __future__ import annotations

import argparse
import fcntl
import hashlib
import json
import os
import re
import sys
import time
from collections import Counter
from contextlib import ExitStack, nullcontext
from copy import deepcopy
from datetime import UTC, datetime
from pathlib import Path
from threading import Event, Lock
from types import SimpleNamespace
from typing import TYPE_CHECKING, Any, Protocol, cast

from twinhospital.linked import batch_recovery, emergency, technical_attempts
from twinhospital.linked import scenario_design as scenarios
from twinhospital.linked.camel_provider import MEMORY_POLICY, BudgetedCamelFactory
from twinhospital.linked.campaign import admission_status, unadmitted_record, validate_window
from twinhospital.linked.cases import load_case
from twinhospital.linked.chart import INITIAL_BYTE_LIMIT, PAGE_BYTE_LIMIT
from twinhospital.linked.chart import POLICY as CHART_POLICY
from twinhospital.linked.chart_projection import PROJECTION_POLICY
from twinhospital.linked.clinical import (
    CLINICAL_DISPOSITION_POLICY,
    CONSULTATION_DIALOGUE_POLICY,
    CONTINUATION_POLICY,
    CURRENT_MEASUREMENT_POLICY,
    DEFAULT_LIMITS,
    DEFAULT_TIMING,
    HISTORY_CONTEXT_BYTE_LIMIT,
    PRESCRIPTION_FOLLOWTHROUGH_POLICY,
    LinkedEncounterRunner,
)
from twinhospital.linked.continuation import JournaledEncounterContinuation
from twinhospital.linked.contracts import digest, linked_config_id, runtime_case
from twinhospital.linked.diagnosis_codes import POLICY as DIAGNOSIS_CODE_POLICY
from twinhospital.linked.document_fact_verification import POLICY as DOCUMENT_FACT_POLICY
from twinhospital.linked.linked_acceptance import (
    ASSIGNMENT_SCHEDULE_POLICY,
    PATIENTS_PER_GROUP,
    SUPPORTED_PATIENTS_PER_GROUP,
    attempt_label,
    execution_checks,
    freeze_design,
    linked_profiles,
    ordered_units,
)
from twinhospital.linked.linked_acceptance import BASELINE_LABEL as BASELINE_LABEL
from twinhospital.linked.native_his import NativeOpenHISPort
from twinhospital.linked.outcomes import STATUS_RULES, UNKNOWN, AttemptStatus, classify
from twinhospital.linked.protocol_his import PROTOCOL_VERSION, PaperProtocolPort
from twinhospital.linked.provider import (
    PROXY_AUTH_RETRY_POLICY,
    STREAM_RETRY_POLICY,
    BudgetLedger,
    check_data_policy,
    configured_prices,
    private_json,
    validate_generation_policy,
)
from twinhospital.linked.provider_profile import is_loopback
from twinhospital.linked.records import AttemptRecord, RuntimeCase
from twinhospital.linked.response_contracts import POLICY as RESPONSE_CONTRACT_POLICY
from twinhospital.linked.soap_visit import DEFAULT_PRESCRIBING_DIAGNOSIS, PRESCRIBING_DIAGNOSES
from twinhospital.paths import PACKAGE_DIR

SHARED_ACCOUNT_WORKERS = 5
SHARED_ACCOUNT_INTERVAL_SECONDS = 1.0


def _read(path):
    return json.loads(Path(path).read_text())


def shared_api_pacing(workers: int, endpoint: str) -> float:
    """Seconds required between request starts for this worker count and endpoint.

    A remote endpoint may be a shared, rate-limited account, so more than five workers
    must pace their requests. A loopback endpoint, such as local Ollama or an SSH tunnel
    to the lab's vLLM server, has its capacity set by the operator and needs no pacing.
    """
    if workers > SHARED_ACCOUNT_WORKERS and not is_loopback(endpoint):
        return SHARED_ACCOUNT_INTERVAL_SECONDS
    return 0.0


def validate_diagnosis_mapping(mapping: dict[str, Any]) -> dict[str, Any]:
    if not isinstance(mapping, dict) or not mapping:
        raise ValueError("diagnosis catalogue must be a nonempty mapping")
    identities = set()
    for code, row in mapping.items():
        if (
            not isinstance(row, dict)
            or row.get("code") != code
            or not all(
                isinstance(row.get(key), str) and row[key].strip()
                for key in ("code", "display", "system", "conditionDefinitionId")
            )
        ):
            raise ValueError("diagnosis catalogue requires explicit code/system/display/native identity")
        if row["conditionDefinitionId"] in identities:
            raise ValueError("diagnosis catalogue cannot bind distinct codes to one native definition")
        identities.add(row["conditionDefinitionId"])
    return mapping


def _atomic(path, value):
    path = Path(path)
    tmp = path.with_suffix(path.suffix + ".tmp")
    fd = os.open(tmp, os.O_CREAT | os.O_WRONLY | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w") as stream:
        json.dump(value, stream, ensure_ascii=False, indent=2, allow_nan=False)
        stream.flush()
        os.fsync(stream.fileno())
    os.replace(tmp, path)


def record_batch_event(path: Path | str, event: Any, **fields: Any) -> None:
    """Persist dispatcher timing without claiming a formal observation window."""
    fd = os.open(path, os.O_CREAT | os.O_WRONLY | os.O_APPEND, 0o600)
    os.fchmod(fd, 0o600)
    with os.fdopen(fd, "a") as stream:
        value = {"event": event, "observed_at": datetime.now(UTC).isoformat(), **fields}
        stream.write(json.dumps(value, ensure_ascii=False, allow_nan=False) + "\n")
        stream.flush()
        os.fsync(stream.fileno())


def code_fingerprint(release_root: Path | None = None) -> dict[str, str]:
    package = PACKAGE_DIR if release_root is None else release_root.resolve() / "src/twinhospital"
    linked = package / "linked"
    if not (linked / "run_batch.py").is_file():
        raise ValueError("Expected a release containing the linked runner.")
    hashes = {}
    for source in sorted(package.rglob("*.py")):
        if source.is_relative_to(linked):
            key = source.relative_to(linked).as_posix()
        elif source.is_relative_to(package / "agents"):
            key = source.relative_to(package).as_posix()
        else:
            key = "src/twinhospital/" + source.relative_to(package).as_posix()
        hashes[key] = hashlib.sha256(source.read_bytes()).hexdigest()
    return hashes


def select_cases(manifest: dict[str, Any], limit: int | None = None) -> list[dict[str, Any]]:
    """Preflight one complete file at a time; retain only immutable references."""
    rows = manifest["cases"] if limit is None else manifest["cases"][:limit]
    if not rows or len({row["case_id"] for row in rows}) != len(rows):
        raise ValueError("manifest must contain distinct case IDs")
    references = []
    for row_index, row in enumerate(rows, 1):
        path = Path(row["path"]).resolve()
        raw_hash = file_sha256(path)
        case = load_case(path)
        if not re.fullmatch(r"[A-Za-z0-9_-]{1,160}", case["case_id"]):
            raise ValueError("case_id must be a safe directory name")
        for field in ("case_id", "patient_key", "data_kind", "group", "split"):
            if row.get(field) != case.get(field):
                raise ValueError("case does not match manifest: " + field)
        reference = {key: case.get(key) for key in ("case_id", "patient_key", "data_kind", "group", "split")}
        if "formulary_directory" in case:
            reference["formulary_directory"] = case["formulary_directory"]
        reference.update(
            encounter_setting=case.get("encounter_setting", "outpatient"),
            path=str(path),
            file_sha256=raw_hash,
            case_hash=digest(case),
            runtime_input_hash=digest(runtime_case(case)),
        )
        for field in ("file_sha256", "case_hash", "runtime_input_hash"):
            if row.get(field) is not None and row[field] != reference[field]:
                raise ValueError("case does not match manifest hash: " + field)
        if file_sha256(path) != raw_hash:
            raise ValueError("case file changed during preflight")
        references.append(reference)
        # Do not keep the previous file alive while loading the next large chart.
        del case
        if len(rows) >= 100 and (row_index % 100 == 0 or row_index == len(rows)):
            print(
                json.dumps(
                    {"phase": "case_preflight", "validated": row_index, "planned": len(rows), "retained_full_cases": 0}
                ),
                file=sys.stderr,
                flush=True,
            )
    return references


def file_sha256(path: Path | str) -> str:
    hasher = hashlib.sha256()
    with Path(path).open("rb") as stream:
        for chunk in iter(lambda: stream.read(1024 * 1024), b""):
            hasher.update(chunk)
    return hasher.hexdigest()


def load_verified_reference(reference: dict[str, Any]) -> RuntimeCase:
    """Validate the frozen file again inside the worker before any side effect."""
    path = Path(reference["path"])
    if file_sha256(path) != reference["file_sha256"]:
        raise ValueError("case file changed after preflight")
    case = load_case(path)
    for field in ("case_id", "patient_key", "data_kind", "group", "split"):
        if case.get(field) != reference[field]:
            raise ValueError("loaded case identity changed: " + field)
    if digest(case) != reference["case_hash"] or digest(runtime_case(case)) != reference["runtime_input_hash"]:
        raise ValueError("case content changed after preflight")
    if file_sha256(path) != reference["file_sha256"]:
        raise ValueError("case file changed during worker load")
    return case


def execute_case_reference(reference: dict[str, Any], **kwargs: Any) -> dict[str, Any]:
    from twinhospital.linked.formulary_search import directory_for_case

    case = load_verified_reference(reference)
    directory = directory_for_case(case, reference["path"])
    return execute_case(cast(dict[str, Any], case), medication_directory=directory, **kwargs)


def _expected_run(case, run_id, linked_conditions, design=None):
    return {
        "schema_version": "twinhospital.linked.run/1",
        "scenario_design": scenarios.design_for(case, design),
        "case_id": case["case_id"],
        "run_id": run_id,
        "config_id": linked_config_id(linked_conditions),
        "input_hash": digest(runtime_case(case)),
        "evaluation_unit": "complete_encounter",
        "conditions": {task: condition.to_dict() for task, condition in linked_conditions.items()},
    }


def validate_saved_result(result: dict[str, Any], expected: dict[str, Any]) -> None:
    for field, value in expected.items():
        if result.get(field) != value:
            raise ValueError("saved run identity/input mismatch: " + field)
    if not STATUS_RULES.get(result.get("status"), UNKNOWN).saved_run:
        raise ValueError("saved result has no final disposition")


def _budget_stopped(ledger, stop_event):
    budget = ledger.summary()
    if (
        budget.get("new_requests_stopped")
        or budget.get("halted_for_reconciliation")
        or (budget["remaining_cny"] is not None and budget["remaining_cny"] <= 0)
    ):
        stop_event.set()
    return stop_event.is_set()


def operator_stop_request(batch_root: Path) -> dict[str, Any] | None:
    """A separate operator reason never masquerades as provider/budget failure."""
    path = Path(batch_root) / "operator_stop.json"
    if not path.exists():
        return None
    if path.stat().st_size > 16384:
        raise ValueError("Operator stop request exceeds its metadata limit")
    value = _read(path)
    if value.get("version") != "operator_stop_v1" or value.get("reason_code") not in {
        "implementation_repair",
        "user_stop",
        "resource_interruption",
    }:
        raise ValueError("Operator stop request needs a declared reason code")
    requested = datetime.fromisoformat(value["requested_at"].replace("Z", "+00:00"))
    if requested.tzinfo is None:
        raise ValueError("Operator stop timestamp needs a timezone")
    return {key: value[key] for key in ("version", "reason_code", "requested_at")} | {
        "request_sha256": file_sha256(path),
        "boundary": "finish_inflight_attempt_then_stop_new_attempts",
        "native_effects_repeated": False,
    }


def _batch_stopped(ledger, stop_event, batch_root):
    return operator_stop_request(batch_root) is not None or _budget_stopped(ledger, stop_event)


if TYPE_CHECKING:

    class _BudgetSummary(Protocol):
        def summary(self) -> dict[str, Any]: ...


def unstarted_stop_record(ledger: _BudgetSummary, config_id: str, batch_root: Path | None = None) -> AttemptRecord:
    requested = operator_stop_request(batch_root) if batch_root is not None else None
    if requested:
        return {
            "status": AttemptStatus.NOT_RUN_OPERATOR_INTERRUPTION.value,
            "config_id": config_id,
            "stop_reason": requested["reason_code"],
            "operator_request": requested,
            "native_effects_started": False,
            "model_requests_sent": False,
        }
    state = ledger.summary()
    status = (
        AttemptStatus.NOT_RUN_PROVIDER_UNAVAILABLE
        if state.get("provider_unavailable")
        else AttemptStatus.NOT_RUN_BUDGET_LIMIT
    )
    return {
        "status": status.value,
        "config_id": config_id,
        "stop_reason": state.get("halt_reason"),
        "native_effects_started": False,
        "model_requests_sent": False,
    }


def _result_record(result, result_path):
    """The attempt record of a saved encounter result."""
    record = {
        key: result.get(key)
        for key in ("status", "native_complete", "call_count", "config_id", "error_type", "evaluation_unit")
    }
    if "native_interruption" in result:
        record["retry_reason"] = result["native_interruption"]["reason_code"]
    record["result_path"] = str(result_path)
    return record


def _settle_attempt(record, ref, profile, specification, recovery_policy, on_anomaly):
    """Add the fields that come from reading a finished attempt's saved result.

    Shared by dispatch and by closing after a runner exit, so both record a saved result alike.
    """
    from twinhospital.linked.workflow_events import HaltPolicy, terminal_anomaly

    model_call_failures = HaltPolicy(specification["execution_policy"]).model_call_failures
    try:
        run = None
        if recovery_policy and record.get("result_path"):
            run = _read(record["result_path"])
            record["execution_signals"] = run.get("workflow_event_summary", {}).get("model_execution_signals", 0)
            if run.get("failure_reason"):
                record["failure_reason"] = run["failure_reason"]
            if reason := technical_attempts.fresh_retry_reason(run):
                record["technical_failure_code"] = reason
            on_anomaly(terminal_anomaly(run, model_call_failures))
        if record["status"] == "completed":
            record["progression_checks"] = _acceptance_progression_checks(ref, record, profile, specification, run=run)
            if specification.get("scenario_design") == emergency.DESIGN_V4:
                from twinhospital.linked.v4_checks import PHARMACY_CHECKS

                clinical = record["progression_checks"]
                record["pharmacy_checks"] = {name: clinical.pop(name) for name in PHARMACY_CHECKS if name in clinical}
            if recovery_policy and not all(record["progression_checks"].values()):
                record["invalidated"] = True
    except Exception as exc:
        record.update(invalidated=True, verification_error_type=type(exc).__name__, failure_reason=str(exc)[:1000])
    return record


def execute_case(
    case: dict,
    *,
    args: argparse.Namespace | SimpleNamespace,
    config: dict,
    mapping: dict,
    ledger: BudgetLedger,
    batch_root: Path,
    stop_event: Event | None = None,
    acceptance_profile: str | None = None,
    acceptance_attempt: int = 1,
    isolated_acceptance_index: bool = False,
    medication_directory: Any = None,
    dispatch_scope: ExitStack | None = None,
) -> dict:
    stop_event = stop_event or Event()
    root = batch_root / case["case_id"]
    root.mkdir(mode=0o700, exist_ok=True)
    index_path = root / "attempts.json"
    index = {"case_id": case["case_id"], "attempts": {}}
    if isolated_acceptance_index and args.mode != "linked-acceptance":
        raise ValueError("isolated indices are only for parallel acceptance assignments")
    if not isolated_acceptance_index and index_path.exists():
        index = _read(index_path)

    def save_attempt(label, record):
        index["attempts"][label] = record
        if not isolated_acceptance_index:
            _atomic(index_path, index)

    def execute(label: str, linked_conditions: dict, scope: ExitStack) -> dict | None:
        run_id = args.batch + ":" + case["case_id"] + ":" + label
        expected = _expected_run(case, run_id, linked_conditions, getattr(args, "scenario_design", None))
        if getattr(args, "medication_names_only", False):
            expected["medication_names_only"] = True
        if getattr(args, "prescribing_diagnosis", None):
            expected["prescribing_diagnosis"] = args.prescribing_diagnosis
        if getattr(args, "verify_document_facts", False):
            expected["document_fact_verification_policy"] = DOCUMENT_FACT_POLICY
        if label in index["attempts"]:
            record = index["attempts"][label]
            if not record.get("result_path"):
                return None
            result = _read(record["result_path"])
            validate_saved_result(result, expected)
            if STATUS_RULES[result["status"]].service_stop:
                stop_event.set()
            if result["status"] != "waiting_retry":
                return result
        attempt_root = root / label
        # A directory without an indexed final result is an interrupted attempt.
        # Recover a saved result only; never repeat uncertain native effects.
        existing = list(attempt_root.glob("runs/*/run.json"))
        if attempt_root.exists() and not existing:
            record = {"status": AttemptStatus.INTERRUPTED_REQUIRES_AUDIT.value, "attempt_dir": str(attempt_root)}
            save_attempt(label, record)
            return None
        if existing:
            if len(existing) != 1:
                raise ValueError("ambiguous attempt directory")
            result = _read(existing[0])
            validate_saved_result(result, expected)
            result_path = existing[0]
        # A resumed or newly executed attempt supplies the result and its path.
        if not existing or result["status"] == "waiting_retry":  # pyright: ignore[reportPossiblyUnboundVariable]
            admission = admission_status(getattr(args, "workflow_policy_data", None))
            if admission != "open":
                save_attempt(label, unadmitted_record(expected["config_id"], admission))
                return None
            if _batch_stopped(ledger, stop_event, batch_root):
                save_attempt(label, unstarted_stop_record(ledger, expected["config_id"], batch_root))
                return None
            attempt_root.mkdir(mode=0o700, exist_ok=True)
            factory = BudgetedCamelFactory(
                config,
                ledger,
                args.model_evidence,
                case_id=case["case_id"],
                data_kind=case["data_kind"],
                run_id=run_id,
                config_id=expected["config_id"],
                scenario_design=expected["scenario_design"],
            )
            continuation = None
            if getattr(args, "close_prescription_loop", False):
                continuation = JournaledEncounterContinuation.open_for_ed(
                    attempt_root / "continuation.json",
                    {
                        "run": expected,
                        "implementation": code_fingerprint(),
                        "history_library_sha256": getattr(args, "history_library_sha256", None),
                        "generation": {
                            k: config.get(k)
                            for k in ("endpoint", "role_model", "tool_models", "generation_policy", "provider_profile")
                        },
                    },
                    dispatch=scope,
                )
                factory = continuation.factory(factory)
            backend = PaperProtocolPort(
                NativeOpenHISPort(
                    attempt_root / "native",
                    catalog_mapping=mapping,
                    diagnosis_mapping=getattr(args, "diagnosis_mapping", None),
                    credentials_path=args.his_credentials,
                    base_url=args.his_url,
                    audit_accounts=expected["scenario_design"] == emergency.DESIGN_V4,
                    observation_deploy=getattr(args, "observation_deploy", None),
                )
            )
            if getattr(args, "active_native_capture", None) is not None:
                from twinhospital.linked.native_observation import ObservedProtocolPort

                backend = ObservedProtocolPort(backend, args.active_native_capture)
            interface = nullcontext(backend)
            if getattr(args, "his_interface", "native") == "fhir-r4":
                from twinhospital.linked.fhir_his import fhir_workflow

                interface = fhir_workflow(
                    backend,
                    case_id=case["case_id"],
                    run_id=run_id,
                    pharmacy_npc=expected["scenario_design"] == emergency.DESIGN_V4
                    and not getattr(args, "no_pharmacy_npc", False),
                )
            with interface as his:
                runner = LinkedEncounterRunner(
                    factory,
                    continuation.backend(his) if continuation else his,
                    output_dir=attempt_root / "runs",
                    close_prescription_loop=getattr(args, "close_prescription_loop", False),
                    workflow_policy=getattr(args, "workflow_policy_data", None),
                    continuation=continuation,
                    require_final_signed_medication=getattr(args, "require_final_signed_medication", False),
                    medication_names_only=getattr(args, "medication_names_only", False),
                    verify_document_facts=getattr(args, "verify_document_facts", False),
                    scenario_design=getattr(args, "scenario_design", None),
                    pharmacy_npc=not getattr(args, "no_pharmacy_npc", False),
                    prescribing_diagnosis=getattr(args, "prescribing_diagnosis", None),
                    medication_directory=medication_directory,
                    historical_examples=getattr(args, "historical_examples", None),
                    shared_intake_directory=(
                        batch_root / "intake_reports" if getattr(args, "paired_intake_report", None) else None
                    ),
                )
                result = runner.run_case(case, run_id=run_id, **linked_conditions)
            validate_saved_result(result, expected)
            saved = list((attempt_root / "runs").glob("*/run.json"))
            if len(saved) != 1:
                raise RuntimeError("run did not create exactly one result")
            result_path = saved[0]
        # A resumed or newly executed attempt supplies the result and its path.
        if classify(result).service_stop:  # pyright: ignore[reportPossiblyUnboundVariable]
            stop_event.set()
        # A resumed or newly executed attempt supplies the result and its path.
        record = _result_record(result, result_path)  # pyright: ignore[reportPossiblyUnboundVariable]
        save_attempt(label, record)
        print(
            json.dumps(
                {
                    "case_id": case["case_id"],
                    "group": case.get("group"),
                    "attempt": label,
                    **{k: v for k, v in record.items() if k != "result_path"},
                    "budget": ledger.summary(),
                },
                ensure_ascii=False,
            ),
            flush=True,
        )
        # A resumed or newly executed attempt supplies the result and its path.
        return result  # pyright: ignore[reportPossiblyUnboundVariable]

    profiles, _ = linked_profiles(
        config["tool_models"], factorial=True, scenario_design=getattr(args, "scenario_design", scenarios.EMERGENCY_V3)
    )
    if acceptance_profile not in profiles:
        raise ValueError("linked acceptance dispatch must select one frozen profile")
    with ExitStack() as local:
        scope = dispatch_scope if dispatch_scope is not None else local
        execute(attempt_label(acceptance_profile, acceptance_attempt), profiles[acceptance_profile], scope)
    return index


def _acceptance_progression_checks(ref, record, profile, specification, *, run=None):
    """Use observed native readbacks before admitting another expensive run."""
    if record.get("status") != "completed" or not record.get("result_path"):
        return {"runtime_reported_complete": False}
    path = Path(record["result_path"])
    if run is None:
        run = _read(path)
    if scenarios.is_emergency(run["scenario_design"]):
        from twinhospital.linked.emergency import verified_closure

        return {
            **execution_checks(run, profile, specification["models"]),
            "scoped_native_readbacks_verified": verified_closure(run) == run["artifacts"].get("ed_closure"),
        }
    raise ValueError("Expected an emergency-v3 encounter")


def _scheduled_units(cases, acceptance, profiles, specification):
    """The frozen (case reference, profile) units of a continuation schedule, in dispatch order."""
    if acceptance.get("version") == "linked_fixed_assignment_repeat_v1":
        from twinhospital.linked.assignment_repeat import units as repeated_units

        return list(repeated_units(cases, acceptance))
    return list(ordered_units(cases, profiles, rotate=acceptance.get("factorial", False)))


def execute_continuation_schedule(
    cases: list[dict[str, Any]],
    acceptance: dict[str, Any],
    *,
    args: argparse.Namespace | SimpleNamespace,
    config: dict[str, Any],
    mapping: dict[str, Any],
    ledger: BudgetLedger,
    batch_root: Path,
    stop_event: Any,
    specification: dict[str, Any],
    session_log: Path,
    session_id: str,
) -> tuple[list[dict[str, Any]], dict[str, Any] | None]:
    from twinhospital.linked.continuation import run_retry_queue
    from twinhospital.linked.workflow_events import HALT_CODES, HaltPolicy

    profiles = {p["label"]: p for p in acceptance["profiles"]}
    recovery_policy = specification["execution_policy"].get("technical_attempt_recovery")
    policy = HaltPolicy(specification["execution_policy"])
    # Under the per-assignment policy a technical retry within the batch also counts the technical
    # failures that the recovery plan records for earlier batches of the lineage.
    earlier = batch_recovery.technical_attempts_before(specification) if policy.per_assignment else {}
    workflow_stop = None
    halt_lock = Lock()
    capture = getattr(args, "active_native_capture", None)
    indices = {ref["case_id"]: {"case_id": ref["case_id"], "attempts": {}} for ref in cases}
    locks = {ref["case_id"]: Lock() for ref in cases}
    units = _scheduled_units(cases, acceptance, profiles, specification)

    def save(ref, label, record):
        with locks[ref["case_id"]]:
            index = indices[ref["case_id"]]
            previous = index["attempts"].get(label)
            if previous and record.get("attempt_number", 1) > previous.get("attempt_number", 1):
                index.setdefault("prior_attempts", {}).setdefault(label, []).append(previous)
            index["attempts"][label] = deepcopy(record)
            directory = batch_root / ref["case_id"]
            directory.mkdir(exist_ok=True, mode=0o700)
            _atomic(directory / "attempts.json", index)

    def assignment(ref, label, number, dispatch):
        return {
            "case_id": ref["case_id"],
            "config_id": profiles[label]["config_id"],
            "profile": label,
            "attempt_number": number,
            "dispatch_number": dispatch,
        }

    def halt(ref, label, number, dispatch, trigger):
        """Apply the batch's halt policy to an attempt's terminal anomaly or a halt trigger."""
        nonlocal workflow_stop
        with halt_lock:
            anomaly, trigger = policy.observe(trigger)
            if anomaly is not None:
                record_batch_event(
                    session_log,
                    "workflow_anomaly_recorded",
                    session_id=session_id,
                    **anomaly,
                    **assignment(ref, label, number, dispatch),
                )
            if trigger is not None and workflow_stop is None:
                workflow_stop = {**trigger, **assignment(ref, label, number, dispatch)}
                record_batch_event(session_log, "workflow_halt_triggered", session_id=session_id, **workflow_stop)

    def stop_dispatch():
        return (
            workflow_stop is not None
            or bool(capture and capture.dispatch_blocked.is_set())
            or _batch_stopped(ledger, stop_event, batch_root)
        )

    def unstarted(profile):
        if workflow_stop is not None:
            return {
                "status": AttemptStatus.NOT_RUN_WORKFLOW_HALT.value,
                "config_id": profile["config_id"],
                "stop_reason": workflow_stop["reason_code"],
                "native_effects_started": False,
                "model_requests_sent": False,
            }
        if capture and capture.dispatch_blocked.is_set():
            return {
                "status": AttemptStatus.NOT_RUN_NATIVE_RECONCILIATION.value,
                "config_id": profile["config_id"],
                "stop_reason": "unresolved_native_write",
                "native_effects_started": False,
                "model_requests_sent": False,
            }
        return unstarted_stop_record(ledger, profile["config_id"], batch_root)

    def execute(unit: tuple[dict, str, int], dispatch: int) -> dict:
        with ExitStack() as scope:
            return execute_and_record(unit, dispatch, scope)

    def execute_and_record(unit: tuple[dict, str, int], dispatch: int, scope: ExitStack) -> dict:
        ref, label, number = unit
        if workflow_stop is not None or (capture and capture.dispatch_blocked.is_set()):
            record = {**unstarted(profiles[label]), "attempt_number": number}
            save(ref, label, record)
            return record
        record_batch_event(
            session_log,
            "case_dispatched",
            session_id=session_id,
            case_id=ref["case_id"],
            acceptance_profile=label,
            dispatch_number=dispatch,
            attempt_number=number,
            same_encounter_continuation=dispatch > 1,
        )
        try:
            returned = execute_case_reference(
                ref,
                args=args,
                config=config,
                mapping=mapping,
                ledger=ledger,
                batch_root=batch_root,
                stop_event=stop_event,
                acceptance_profile=label,
                acceptance_attempt=number,
                isolated_acceptance_index=True,
                dispatch_scope=scope,
            )
            record = returned["attempts"][attempt_label(label, number)]
        except Exception as exc:
            record = {
                "status": AttemptStatus.DRIVER_ERROR.value,
                "config_id": profiles[label]["config_id"],
                "error_type": type(exc).__name__,
                "failure_reason": str(exc)[:1000],
            }
        record["dispatch_number"] = dispatch
        record["attempt_number"] = number
        with halt_lock:
            policy.settle(record["status"])
        _settle_attempt(
            record,
            ref,
            profiles[label],
            specification,
            recovery_policy,
            lambda trigger: halt(ref, label, number, dispatch, trigger),
        )
        save(ref, label, record)
        record_batch_event(
            session_log,
            "case_worker_returned",
            session_id=session_id,
            case_id=ref["case_id"],
            acceptance_profile=label,
            dispatch_number=dispatch,
            attempt_number=number,
            status=record["status"],
        )
        return record

    def requeue(unit, dispatch, delay):
        ref, label, number = unit
        record = indices[ref["case_id"]]["attempts"][label]
        reason = record.get("retry_reason")
        if record.get("fresh_retry_queued"):
            event = "technical_assignment_retry_queued"
            reason = record["technical_failure_code"]
        else:
            event = (
                "native_registration_retry_queued"
                if reason == "registration_readback_pending"
                else "provider_retry_queued"
            )
        record_batch_event(
            session_log,
            event,
            session_id=session_id,
            case_id=ref["case_id"],
            acceptance_profile=label,
            dispatch_number=dispatch,
            attempt_number=number,
            reason_code=reason,
            queue_position="tail",
            retry_after_seconds=delay,
            verified_complete=False,
        )

    def retry_target(unit, dispatch, record):
        ref, label, number = unit
        if stop_dispatch():
            return None
        if record["status"] == "waiting_retry":
            if recovery_policy and dispatch > recovery_policy["maximum_same_encounter_resumes_per_attempt"]:
                code = (
                    "registration_readback_pending"
                    if record.get("retry_reason") == "registration_readback_pending"
                    else "model_service_interruption"
                )
                halt(ref, label, number, dispatch, {"category": HALT_CODES[code], "reason_code": code})
                save(ref, label, {**record, "same_encounter_retry_limit_reached": True})
                return None
            return unit, dispatch + 1
        # Live dispatch retries only codes established by settling the saved run.
        # Recovery also recognizes a recorded HTTP refusal when interpreting a closed batch.
        if (
            recovery_policy
            and record.get("technical_failure_code")
            and classify(
                record, recovery_policy["maximum_fresh_retries_per_assignment"], earlier.get((ref["case_id"], label), 0)
            ).recovery_reason
            == "retry_not_finished"
            and admission_status(args.workflow_policy_data) == "open"
        ):
            save(ref, label, {**record, "fresh_retry_queued": True})
            return (ref, label, number + 1), 1
        return None

    pending_units = [(ref, label, 1) for ref, label in units]
    _, pending = run_retry_queue(
        pending_units,
        execute,
        workers=getattr(args, "workers", 1),
        stopped=stop_dispatch,
        on_requeue=requeue,
        retry_target=retry_target,
    )
    for ref, label, number in pending:
        record = indices[ref["case_id"]]["attempts"].get(label)
        if not record:
            save(ref, label, unstarted(profiles[label]))
        elif number > record.get("attempt_number", 1):
            save(ref, label, {**record, "queued_retry_not_started": unstarted(profiles[label])})
    return [indices[ref["case_id"]] for ref in cases], workflow_stop


def _halts_after_exit(execution_policy, events, found, session_log, session_id):
    """The session's halts after applying its halt policy to the attempts that closing indexed.

    ``events`` are the session's journal events. ``found`` holds (mtime, status, terminal anomaly,
    assignment) for each attempt that saved its result before the runner exited. Under the first-anomaly
    policy the earliest anomaly halts a session that has not halted. Under the per-assignment policy
    these attempts count after the ones the session settled before the exit, in the order they saved
    their results: each encounter anomaly is recorded, and a halt only where the policy halts.
    """
    from twinhospital.linked.workflow_events import HaltPolicy, settled_status

    policy = HaltPolicy(execution_policy)
    halts = [
        {k: v for k, v in event.items() if k not in {"event", "observed_at", "session_id"}}
        for event in events
        if event["event"] == "workflow_halt_triggered"
    ]

    def record_halt(halt):
        record_batch_event(
            session_log, "workflow_halt_triggered", session_id=session_id, recorded_after_runner_exit=True, **halt
        )
        halts.append({**halt, "recorded_after_runner_exit": True})

    if not policy.per_assignment:
        anomalies = [
            (mtime, {**trigger, **assignment}) for mtime, _, trigger, assignment in found if trigger is not None
        ]
        if not halts and anomalies and policy.label:
            # A result indexed here would have halted dispatch, as it does during a run.
            record_halt(min(anomalies, key=lambda item: item[0])[1])
        return halts
    counted = {
        (event["case_id"], event.get("acceptance_profile"), event.get("attempt_number"))
        for event in events
        if event["event"] == "case_worker_returned" and settled_status(event.get("status"))
    }
    recorded = {
        (event["case_id"], event["profile"], event["attempt_number"]): event["reason_code"]
        for event in events
        if event["event"] == "workflow_anomaly_recorded"
    }
    seen = counted | set(recorded)
    policy.restore(len(seen), recorded.values())
    for _, status, trigger, assignment in sorted(found, key=lambda item: item[0]):
        if (assignment["case_id"], assignment["profile"], assignment["attempt_number"]) in seen:
            continue  # Counted, and any anomaly recorded, before the runner exited.
        policy.settle(status)
        anomaly, trigger = policy.observe(trigger)
        if anomaly is not None:
            record_batch_event(
                session_log,
                "workflow_anomaly_recorded",
                session_id=session_id,
                recorded_after_runner_exit=True,
                **anomaly,
                **assignment,
            )
        if trigger is not None and not halts:
            record_halt({**trigger, **assignment})
    return halts


def close_interrupted_batch(
    args: argparse.Namespace,
    specification: dict[str, Any],
    acceptance: dict[str, Any] | None,
    cases: list[dict[str, Any]],
    ledger: _BudgetSummary,
) -> None:
    """Write the summary of a batch whose runner exited (power loss, crash or kill).

    Nothing is dispatched. Saved records stay as they are. An assignment that was in flight is
    retained as interrupted with unknown hospital effects and is never continued; a recovery
    batch reruns it as a new encounter (batch_recovery.py).
    """
    from twinhospital.linked.batch_observation import close_abandoned_capture

    if acceptance is None or not args.close_prescription_loop:
        raise ValueError("Closing after a runner exit applies to linked comparisons with the repair loop.")
    batch_root = args.output / args.batch
    spec_path = batch_root / "specification.json"
    if not spec_path.is_file() or (batch_root / "batch_summary.json").exists():
        raise ValueError("Only an existing batch without a closing summary can be closed.")
    with (batch_root / "batch.lock").open("a") as lock:
        # Fails at once while a runner still holds the batch.
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        if _read(spec_path) != specification:
            raise ValueError("Close the batch with the exact inputs, code and configuration that ran it")
        session_log = batch_root / "batch_sessions.jsonl"
        session_id = batch_recovery.unfinished_session(session_log)
        if session_id is None:
            raise ValueError("The batch has no unfinished dispatcher session to close.")
        native = close_abandoned_capture(args, batch_root)
        profiles = {p["label"]: p for p in acceptance["profiles"]}
        scheduled = _scheduled_units(cases, acceptance, profiles, specification)
        refs = {ref["case_id"]: ref for ref, _ in scheduled}
        recovery_policy = specification["execution_policy"].get("technical_attempt_recovery")
        found = []

        def settle(case_id, label, number, run_path):
            # The runner saved this result but exited before indexing it.
            config_id = profiles[label]["config_id"]
            result = _read(run_path)
            validate_saved_result(
                result,
                {
                    "case_id": case_id,
                    "config_id": config_id,
                    "run_id": f"{args.batch}:{case_id}:{attempt_label(label, number)}",
                },
            )
            record = {
                **_result_record(result, run_path),
                "attempt_number": number,
                "indexed_by": batch_recovery.CLOSE_POLICY,
            }
            triggers = []
            _settle_attempt(record, refs[case_id], profiles[label], specification, recovery_policy, triggers.append)
            found.append(
                (
                    Path(run_path).stat().st_mtime,
                    record["status"],
                    triggers[0] if triggers else None,
                    {
                        "case_id": case_id,
                        "config_id": config_id,
                        "profile": label,
                        "attempt_number": number,
                        "dispatch_number": None,
                    },
                )
            )
            return record

        indices = batch_recovery.close_records(
            batch_root,
            [(ref["case_id"], label) for ref, label in scheduled],
            {label: profile["config_id"] for label, profile in profiles.items()},
            attempt_label,
            settle,
        )
        for case_id, index in indices.items():
            (batch_root / case_id).mkdir(mode=0o700, exist_ok=True)
            _atomic(batch_root / case_id / "attempts.json", index)
        results = [indices.get(ref["case_id"], {"case_id": ref["case_id"], "attempts": {}}) for ref in cases]
        with session_log.open() as stream:
            events = [event for event in map(json.loads, stream) if event.get("session_id") == session_id]
        halts = _halts_after_exit(specification["execution_policy"], events, found, session_log, session_id)
        statuses = dict(
            Counter(record["status"] for index in indices.values() for record in index["attempts"].values())
        )
        closed_at = datetime.now(UTC).isoformat()
        final_ledger = ledger.summary()
        summary = {
            "batch": args.batch,
            "elapsed_seconds": None,
            "cases": results,
            "session_started_at": session_id,
            "session_finished_at": closed_at,
            "execution_policy": specification["execution_policy"],
            "budget": final_ledger,
            "stopped_budget": False,
            "stopped_provider": final_ledger.get("provider_unavailable", False),
            "stopped_operator": operator_stop_request(batch_root),
            "acceptance_progression_stop": halts[0] if halts else None,
            "runner_process_exit": {
                "close_policy": batch_recovery.CLOSE_POLICY,
                "closed_at": closed_at,
                "assignment_statuses": statuses,
            },
            "native_observation": native,
            "evaluation_protocol": specification["evaluation_protocol"],
            "external_human_review_required": False,
            "clinical_evaluation": specification["clinical_evaluation"],
        }
        if args.medication_names_only:
            name = "technical_attempts.private.json"
            _atomic(batch_root / name, technical_attempts.archive(results, native, batch=batch_root))
            summary["private_technical_attempts"] = name
        _atomic(batch_root / "batch_summary.json", summary)
        record_batch_event(
            session_log,
            "batch_session_finished",
            session_id=session_id,
            closed_after_runner_exit=True,
            cases_returned=len(results),
            stopped_budget=False,
            stopped_provider=summary["stopped_provider"],
            stopped_operator=summary["stopped_operator"] is not None,
            elapsed_seconds=None,
        )
        print(
            json.dumps(
                {
                    "batch": args.batch,
                    "closed_after_runner_exit": True,
                    "assignment_statuses": statuses,
                    "native_observation_status": (native or {}).get("status"),
                }
            ),
            flush=True,
        )


def main() -> Any:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--manifest", required=True, type=Path)
    parser.add_argument("--provider-config", required=True, type=Path)
    parser.add_argument("--budget-ledger", required=True, type=Path)
    parser.add_argument(
        "--uncapped-budget",
        action="store_true",
        help="Use a ledger explicitly changed to uncapped by recorded user authorization",
    )
    parser.add_argument("--model-evidence", required=True, type=Path)
    parser.add_argument("--output", required=True, type=Path)
    parser.add_argument("--batch", required=True)
    parser.add_argument("--catalog", type=Path, default=Path("deploy/openhis-experiment/catalog_mapping.json"))
    parser.add_argument("--historical-examples", type=Path)
    parser.add_argument("--history-library-sha256")
    parser.add_argument(
        "--diagnosis-catalog",
        type=Path,
        default=Path("deploy/openhis-experiment/diagnosis_mapping.json"),
        help="Explicit versioned native diagnosis mapping; code systems are not inferred",
    )
    parser.add_argument("--his-credentials", type=Path)
    parser.add_argument("--his-url", default="http://127.0.0.1:28081/api/app")
    parser.add_argument(
        "--his-interface",
        choices=("native", "fhir-r4"),
        default="fhir-r4",
        help="Select the native path or the FHIR R4 workflow bridge for a fresh batch.",
    )
    parser.add_argument("--mode", choices=("linked-acceptance",), default="linked-acceptance")
    parser.add_argument("--scenario-design", choices=scenarios.DESIGNS, default=scenarios.EMERGENCY_V3)
    parser.add_argument("--no-pharmacy-npc", action="store_true")
    parser.add_argument(
        "--assignment-plan", type=Path, help="Repeat a frozen subset of prior whole-encounter assignments once each."
    )
    parser.add_argument(
        "--close-prescription-loop",
        action="store_true",
        default=True,
        help="Retain original review endpoint, continue repair and actual disposition/note/payment",
    )
    parser.add_argument(
        "--medication-names-only",
        action="store_true",
        default=True,
        help="Approve exact catalogue names and attest the ED note for the medication-list pilot.",
    )
    parser.add_argument(
        "--prescribing-diagnosis",
        choices=PRESCRIBING_DIAGNOSES,
        help="Prescribe for the physician's recorded diagnoses (own_assessment, the "
        "default) or for the assigned ED diagnosis (assigned, the control setting).",
    )
    parser.add_argument(
        "--verify-document-facts",
        action="store_true",
        help="Audit intake facts and the ED SOAP draft and locked note. Adds source-fact citation "
        "instructions to the note prompts; the physician sees the resulting draft when deciding "
        "the disposition. Requires --medication-names-only.",
    )
    parser.add_argument(
        "--engineering-only", action="store_true", help="Declare engineering execution outside the formal study"
    )
    parser.add_argument(
        "--study-comparison", type=Path, help="Prospectively registered local ED server study declaration"
    )
    parser.add_argument("--study-registration-sha256")
    parser.add_argument("--study-part")
    parser.add_argument(
        "--acceptance-patients-per-disease",
        type=int,
        default=PATIENTS_PER_GROUP,
        help="Declared engineering target per disease and workflow",
    )
    parser.add_argument(
        "--reader-comparison",
        action="store_true",
        default=True,
        help="Cross the paper workflows on the supplied independent dataset.",
    )
    parser.add_argument(
        "--reader-quick", action="store_true", help="Select the three predefined whole-visit reader configurations."
    )
    parser.add_argument(
        "--acceptance-attempts",
        type=int,
        choices=(1,),
        default=1,
        help="Maximum independent attempts per engineering assignment",
    )
    parser.add_argument(
        "--acceptance-factorial",
        action="store_true",
        default=True,
        help="Require the full crossing of preconsultation, prescription and documentation",
    )
    parser.add_argument(
        "--workflow-policy",
        type=Path,
        help="Prospectively frozen observation/dispatch policy, also usable in engineering validation",
    )
    parser.add_argument("--limit", type=int)
    parser.add_argument("--workers", type=int, default=1)
    parser.add_argument("--dry-run", action="store_true")
    parser.add_argument(
        "--capture-native",
        action="store_true",
        help="Opt-in committed native effect measurement; new engineering batch, exclusive isolated instance",
    )
    parser.add_argument(
        "--observation-deploy",
        type=Path,
        help="Existing isolated deployment directory; never copy credentials into frozen code",
    )
    parser.add_argument(
        "--close-interrupted",
        action="store_true",
        help="Write the summary of a batch whose runner exited without one. Dispatches nothing.",
    )
    args = parser.parse_args()
    if args.no_pharmacy_npc and args.scenario_design != emergency.DESIGN_V4:
        parser.error("--no-pharmacy-npc requires emergency-v4")
    args.prescribing_diagnosis = args.prescribing_diagnosis or DEFAULT_PRESCRIBING_DIAGNOSIS
    args.workflow_policy_data = (
        validate_window(_read(args.workflow_policy), workers=args.workers, scenario_design=args.scenario_design)
        if args.workflow_policy
        else None
    )
    if not args.workflow_policy:
        parser.error("Reader comparisons require a frozen dispatch window.")
    if args.acceptance_patients_per_disease not in SUPPORTED_PATIENTS_PER_GROUP:
        parser.error("Unsupported linked acceptance patient target")
    if not re.fullmatch(r"[A-Za-z0-9_-]{1,90}", args.batch):
        parser.error("batch must be a safe directory name")
    if not 1 <= args.workers <= 32 or (args.limit is not None and args.limit <= 0):
        parser.error("workers must be 1..32 and limit positive")
    if args.capture_native != bool(args.observation_deploy):
        parser.error("--capture-native and --observation-deploy must be specified together")
    if any((args.study_comparison, args.study_registration_sha256, args.study_part)) and not (
        args.study_comparison
        and args.study_registration_sha256
        and args.study_part
        and args.reader_comparison
        and not args.reader_quick
        and not args.engineering_only
        and args.scenario_design in scenarios.SOAP_DESIGNS
    ):
        parser.error(f"A registered study requires the complete native {args.scenario_design} reader comparison.")
    if args.mode == "linked-acceptance" and (
        not ((args.engineering_only or args.study_comparison) and args.close_prescription_loop and args.capture_native)
        or args.limit is not None
    ):
        parser.error("Linked acceptance requires an explicitly scoped full cohort, repair loop and native capture.")
    from twinhospital.linked.batch_observation import capture_summary, deployment_metadata, observed_batch

    args.observation_metadata = (
        deployment_metadata(args.observation_deploy, args.workflow_policy_data) if args.capture_native else None
    )
    manifest_bytes = args.manifest.read_bytes()
    cases = select_cases(json.loads(manifest_bytes), args.limit)
    if any(scenarios.design_for(c, args.scenario_design) != args.scenario_design for c in cases):
        parser.error("Case setting and selected workflow endpoint differ.")
    if bool(args.historical_examples) != bool(args.history_library_sha256):
        parser.error("The historical example index and its checksum must be supplied together.")
    if args.historical_examples is not None:
        from twinhospital.linked.history_examples import HistoricalExamples

        if file_sha256(args.historical_examples) != args.history_library_sha256:
            raise ValueError("The historical example index differs from the frozen input bundle.")
        args.historical_examples = HistoricalExamples(args.historical_examples)
    elif scenarios.is_emergency(args.scenario_design):
        from twinhospital.linked.ed_protocol import SINGLE_PRESCRIPTION

        if any(
            load_case(ref["path"])["his_initial"].get("time_basis", {}).get("ed_prescribing_schedule")
            == SINGLE_PRESCRIPTION
            for ref in cases
            if ref["data_kind"] == "mimic_derived"
        ):
            parser.error("The prepared MIMIC cohort requires its frozen historical example index.")
    config, mapping = _read(args.provider_config), _read(args.catalog)
    if any("formulary_directory" in case for case in cases):
        from twinhospital.linked.formulary_search import directory_for_case

        native_hash = digest(mapping)
        for case in cases:
            directory = directory_for_case(case, case["path"])
            if directory is None or directory.mapping_hash != native_hash:
                raise ValueError("All assigned encounters must use the matching shared OpenHIS product map")
    scenarios.conditions(config["tool_models"])
    acceptance = freeze_design(
        cases,
        config["tool_models"],
        patients_per_group=args.acceptance_patients_per_disease,
        workers=args.workers,
        max_attempts=args.acceptance_attempts,
        factorial=args.acceptance_factorial,
        reader=args.reader_comparison,
        quick=args.reader_quick,
        scenario_design=args.scenario_design,
    )
    if args.assignment_plan:
        if acceptance is None or not args.acceptance_factorial or args.acceptance_attempts != 1:
            raise ValueError("An assignment repetition requires a one-attempt linked factorial design")
        from twinhospital.linked.assignment_repeat import from_file

        profiles, _ = linked_profiles(config["tool_models"], factorial=True, scenario_design=args.scenario_design)
        acceptance = from_file(acceptance, args.assignment_plan, cases, profiles)
    if config.get("minimum_request_interval_seconds", 0) < shared_api_pacing(args.workers, config["endpoint"]):
        parser.error(
            "more than five workers on a remote endpoint require explicit shared API pacing of at least one second"
        )
    args.diagnosis_mapping = validate_diagnosis_mapping(_read(args.diagnosis_catalog))
    rule_metadata = {"engine": None, "prescription_review": "common_pharmacist_review_outpatient_v2"}
    generation_policy = validate_generation_policy(config)
    policy_provenance = [
        check_data_policy(
            kind, config.get("data_policy", {}), config["endpoint"].rstrip("/"), formal=bool(args.study_comparison)
        )
        for kind in sorted({case["data_kind"] for case in cases})
    ]
    specification = {
        "batch": args.batch,
        "mode": args.mode,
        "scenario_design": args.scenario_design,
        "prescription_followthrough_policy": PRESCRIPTION_FOLLOWTHROUGH_POLICY
        if args.close_prescription_loop
        else None,
        "execution_policy": {
            "workers": args.workers,
            "operator_interruption_policy": "operator_stop_v1_finish_inflight_attempt_then_record_all_unstarted",
            "dispatch_unit": (
                "one_isolated_encounter_per_assignment"
                if acceptance and acceptance["schedule_policy"] == ASSIGNMENT_SCHEDULE_POLICY
                else "one_case_with_sequential_conditions"
            ),
            "dispatch_order": (
                "interleaved_frozen_assignments"
                if acceptance and acceptance["schedule_policy"] == ASSIGNMENT_SCHEDULE_POLICY
                else "frozen_manifest_order"
            ),
            "admission_policy": "closed_loop_worker_availability",
            "formal_submission_window": (args.workflow_policy_data or {}).get("submission_window"),
            "formal_observation_window_seconds": (args.workflow_policy_data or {}).get("window_seconds"),
            "formal_timeout_assessment": "prospectively_frozen"
            if args.workflow_policy_data
            else "not_prespecified_for_engineering",
        },
        "workflow_observation_policy": args.workflow_policy_data,
        "cases": [
            {
                k: case.get(k)
                for k in ("case_id", "group", "data_kind", "split", "file_sha256", "case_hash", "runtime_input_hash")
            }
            for case in cases
        ],
        "case_loading": "streamed_preflight_then_one_verified_case_per_worker",
        "business_protocol_version": PROTOCOL_VERSION,
        "models": {k: config[k] for k in ("role_model", "tool_models", "endpoint")},
        "transport_policy": {
            "network_route": config.get("network_route", {"mode": "system_default"}),
            "read_timeout_seconds": config.get("timeout_seconds", 120),
            "connect_timeout_seconds": config.get("connect_timeout_seconds"),
            "response_transport": config.get("response_transport", "nonstream"),
            "stream_max_duration_seconds": config.get("stream_max_duration_seconds")
            if config.get("response_transport") == "sse"
            else None,
            "incomplete_stream_retry": STREAM_RETRY_POLICY if config.get("response_transport") == "sse" else None,
            "proxy_auth_retry": PROXY_AUTH_RETRY_POLICY,
            "minimum_request_interval_seconds": config.get("minimum_request_interval_seconds", 0),
            "tls_verification": True,
            "follow_redirects": False,
        },
        "budget_limit_mode": "uncapped_user_authorized" if args.uncapped_budget else "capped_1000_cny",
        "pricing_cny_per_million_tokens": {k: list(v) for k, v in configured_prices(config).items()},
        "memory_policy": MEMORY_POLICY,
        "generation_policy": generation_policy,
        **({"document_fact_verification_policy": DOCUMENT_FACT_POLICY} if args.verify_document_facts else {}),
        "response_contract_policy": RESPONSE_CONTRACT_POLICY,
        "diagnosis_code_policy": DIAGNOSIS_CODE_POLICY,
        "native_observation": args.observation_metadata,
        "workflow_limits": DEFAULT_LIMITS,
        "modeled_activity_seconds": DEFAULT_TIMING,
        "continuation_policy": CONTINUATION_POLICY if args.close_prescription_loop else None,
        "consultation_dialogue_policy": CONSULTATION_DIALOGUE_POLICY,
        "documentation_source_version": scenarios.DOCUMENTATION_SOURCE_VERSION,
        "current_measurement_policy": CURRENT_MEASUREMENT_POLICY,
        "clinical_disposition_policy": CLINICAL_DISPOSITION_POLICY,
        "history_access_policy": {
            "chart_policy": CHART_POLICY,
            "initial_byte_limit": INITIAL_BYTE_LIMIT,
            "page_byte_limit": PAGE_BYTE_LIMIT,
            "visible_history_byte_limit": HISTORY_CONTEXT_BYTE_LIMIT,
            "clinical_projection": PROJECTION_POLICY,
            "queries_per_physician_phase": DEFAULT_LIMITS["history_queries_per_phase"],
            "extra_reviewer_queries": False,
            "separate_reconciliation_service_queries": DEFAULT_LIMITS["history_queries_per_phase"],
            "separate_reconciliation_service_questions": DEFAULT_LIMITS["reconciliation_turns"],
            "service_budget_scope": "Each actual in-hospital reconciliation service, separately logged; prescription review itself does not query",  # noqa: E501
        },
        "data_policy_hash": digest(config.get("data_policy", {})),
        "data_policy_provenance": policy_provenance,
        "generation": {
            k: config.get(k) for k in ("temperature", "max_completion_tokens", "max_attempts", "max_calls_per_run")
        },
        "catalog_hash": digest(mapping),
        "diagnosis_catalog_hash": digest(args.diagnosis_mapping),
        "history_library_sha256": args.history_library_sha256,
        "diagnosis_code_systems": sorted({row["system"] for row in args.diagnosis_mapping.values()}),
        "code_hashes": code_fingerprint(),
        "rules": rule_metadata,
        "evaluation_protocol": "fully_virtual_workflow_v1",
        "external_human_review_required": False,
        "clinical_evaluation": "programmatic_checks_with_declared_coverage",
        "evaluation_scope": {
            "prescription_review": "common_pharmacist_review",
            "complete_encounter": (
                "signed_ED_note_signed_drugs_documented_disposition"
                if scenarios.is_emergency(args.scenario_design)
                else "all_required_tasks_signed_order_attested_note_verified_medication_payment"
            ),
            "unrestricted_clinical_appropriateness": "not_assessed",
            "literature_comparison": "after_observed_results_not_case_labels",
        },
        "formal_experiment": False,
        "conditions": [item.to_dict() for item in scenarios.conditions(config["tool_models"])],
    }
    if args.his_interface == "fhir-r4":
        from twinhospital.linked.fhir_his import interface_contract

        specification["his_interface"] = interface_contract(
            pharmacy_npc=args.scenario_design == emergency.DESIGN_V4 and not args.no_pharmacy_npc
        )
    if args.scenario_design == emergency.DESIGN_V4:
        specification.update(
            pharmacy_npc=not args.no_pharmacy_npc,
            pharmacy_his_url=args.his_url,
            pharmacy_his_project=os.environ.get("TH_OPENHIS_PROJECT", "twinhospital-exp"),
        )
    if scenarios.is_emergency(args.scenario_design):
        endpoint = emergency.ENDPOINT
        if args.medication_names_only:
            from twinhospital.linked.medication_names import ENDPOINT
            from twinhospital.linked.workflow_events import halt_policy

            endpoint = ENDPOINT
            specification["medication_names_only"] = True
            if args.prescribing_diagnosis:
                specification["prescribing_diagnosis"] = args.prescribing_diagnosis
            specification["execution_policy"]["technical_attempt_recovery"] = technical_attempts.POLICY
            specification["execution_policy"].update(halt_policy())
        specification["evaluation_scope"]["complete_encounter"] = endpoint
        specification["continuation_policy"] = dict(emergency.WORK_POLICY)
        specification["native_registration_class"] = "AMB"
        specification["rules"] = {**rule_metadata, "prescription_review": "common_pharmacist_review"}
        if specification["prescription_followthrough_policy"]:
            specification["prescription_followthrough_policy"] = dict(
                PRESCRIPTION_FOLLOWTHROUGH_POLICY,
                success=endpoint,
                unresolved_end="ED clinical work remains incomplete",
                followup_budgets=emergency.WORK_POLICY["clinical_work"],
            )
    if acceptance is not None:
        specification["linked_acceptance"] = acceptance
        if scenarios.is_emergency(args.scenario_design) and acceptance.get("factorial"):
            from twinhospital.linked.intake import SHARED_REPORT_POLICY

            specification["paired_intake_report"] = args.paired_intake_report = SHARED_REPORT_POLICY
        specification["role_effort_analysis"] = scenarios.effort_plan()
        specification["acceptance_source_patient_hashes"] = sorted(digest(r["patient_key"]) for r in cases)
        specification["execution_policy"]["dispatch_unit"] = (
            "one_isolated_encounter_per_assignment"
            if acceptance["schedule_policy"] == ASSIGNMENT_SCHEDULE_POLICY
            else "one_encounter_per_patient_then_verify"
            if args.workers > 1
            else "one_encounter_then_verify_before_admitting_next"
        )
        execution = specification["execution_policy"]
        execution["dispatch_order"] = acceptance["schedule_policy"]
    ledger = BudgetLedger(args.budget_ledger, cap_cny=None if args.uncapped_budget else 1000)
    specification["budget_ledger"] = ledger.identity()
    if args.scenario_design in scenarios.SOAP_DESIGNS:
        from twinhospital.linked import study_registration
        from twinhospital.linked.native_partition import bind_native_partition

        if args.study_comparison:
            study_registration.bind(specification, args, config)
        else:
            bind_native_partition(specification)
            plan = os.environ.get("TH_COMPARISON_PLAN")
            if plan and study_registration.pin(plan, os.environ.get("TH_COMPARISON_PART")):
                raise ValueError("The registered study requires its pinned study configuration.")
    if batch_recovery.is_recovery(specification):
        batch_recovery.require_same_setup(
            batch_recovery.source_specification(cast(dict[str, Any], acceptance)["assignment_plan"]), specification
        )
    if args.dry_run:
        print(json.dumps({"specification": specification, "budget": ledger.summary()}, ensure_ascii=False, indent=2))
        return
    if args.close_interrupted:
        return close_interrupted_batch(args, specification, acceptance, cases, ledger)
    if admission_status(args.workflow_policy_data) == "not_open":
        raise ValueError("submission window has not opened; no model or HIS requests were made")
    batch_root = args.output / args.batch
    batch_root.mkdir(parents=True, exist_ok=True, mode=0o700)
    with (batch_root / "batch.lock").open("w") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        spec_path = batch_root / "specification.json"
        if spec_path.exists():
            if _read(spec_path) != specification:
                raise ValueError("batch inputs/code/config changed; create a new versioned batch")
        else:
            private_json(spec_path, specification)
        if batch_recovery.is_recovery(specification):
            batch_recovery.seed_intake_reports(cast(dict[str, Any], acceptance)["assignment_plan"], batch_root)
        started = time.monotonic()
        session_id = datetime.now(UTC).isoformat()
        session_log = batch_root / "batch_sessions.jsonl"
        record_batch_event(
            session_log,
            "batch_session_started",
            session_id=session_id,
            workers=args.workers,
            planned_cases=len(cases),
            specification_hash=digest(specification),
        )
        results = []
        stop_event = Event()
        progression_stop = None
        with observed_batch(args, batch_root):
            results, progression_stop = execute_continuation_schedule(
                cases,
                cast(dict[str, Any], acceptance),
                args=args,
                config=config,
                mapping=mapping,
                ledger=ledger,
                batch_root=batch_root,
                stop_event=stop_event,
                specification=specification,
                session_log=session_log,
                session_id=session_id,
            )
        final_ledger = ledger.summary()
        summary = {
            "batch": args.batch,
            "elapsed_seconds": time.monotonic() - started,
            "cases": results,
            "session_started_at": session_id,
            "session_finished_at": datetime.now(UTC).isoformat(),
            "execution_policy": specification["execution_policy"],
            "budget": final_ledger,
            "stopped_budget": stop_event.is_set() and not final_ledger.get("provider_unavailable", False),
            "stopped_provider": final_ledger.get("provider_unavailable", False),
            "stopped_operator": operator_stop_request(batch_root),
            "acceptance_progression_stop": progression_stop,
            "native_observation": capture_summary(batch_root),
            "evaluation_protocol": specification["evaluation_protocol"],
            "external_human_review_required": False,
            "clinical_evaluation": specification["clinical_evaluation"],
        }
        if args.medication_names_only:
            name = "technical_attempts.private.json"
            _atomic(
                batch_root / name, technical_attempts.archive(results, summary["native_observation"], batch=batch_root)
            )
            summary["private_technical_attempts"] = name
        _atomic(batch_root / "batch_summary.json", summary)
        record_batch_event(
            session_log,
            "batch_session_finished",
            session_id=session_id,
            cases_returned=len(results),
            stopped_budget=summary["stopped_budget"],
            stopped_provider=summary["stopped_provider"],
            stopped_operator=summary["stopped_operator"] is not None,
            elapsed_seconds=summary["elapsed_seconds"],
        )
        print(json.dumps({"batch": args.batch, "cases_finished": len(results), "budget": ledger.summary()}), flush=True)


if __name__ == "__main__":
    main()
