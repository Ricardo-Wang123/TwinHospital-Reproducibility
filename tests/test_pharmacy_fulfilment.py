"""Post-closure work, crash recovery and retrospective reporting on fictional encounters."""

import json
import os
from collections import Counter
from copy import deepcopy
from pathlib import Path
from types import SimpleNamespace

import pytest

from tests.support.batches import write
from tests.support.cited_notes import CitedRole
from tests.support.encounters import RoleActors, SoapHIS
from tests.support.pharmacy import DISPENSER, PREPARER, Pharmacy
from tests.support.workflows import profiles_v3, run_profile
from twinhospital.handoff import pharmacy_fulfilment as backlog
from twinhospital.handoff.ed_metrics import fulfilment_table
from twinhospital.linked import emergency, fulfilment, v4_checks
from twinhospital.linked.batch_recovery import recovery_reason
from twinhospital.linked.clinical import LinkedEncounterRunner, _Execution
from twinhospital.linked.continuation import JournaledEncounterContinuation
from twinhospital.linked.native_his import (
    ROLE_SETTINGS,
    NativeBlocked,
    NativeError,
    NativeOpenHISPort,
    NativeRejected,
    NativeTransportError,
    NativeUnauthorized,
)
from twinhospital.linked.native_pharmacy import OPERATORS
from twinhospital.linked.native_readback import verify_dispensing
from twinhospital.linked.protocol_his import PaperProtocolPort
from twinhospital.tools import his_refusal_test as refusals

WRITES = (
    "preSettleOutpatientCharges",
    "confirmOutpatientChargeSettlement",
    "savePrepareOutpatientMedicationDispense",
    "dispenseOutpatientMedications",
)


def visit(root, pharmacy, enabled=True, run_id=None):
    label, conditions = next(iter(profiles_v3().items()))
    return run_profile(
        root,
        label,
        conditions,
        RoleActors(CitedRole),
        scenario_design=emergency.DESIGN_V4,
        pharmacy_npc=enabled,
        backend=SoapHIS(pharmacy),
        run_id=run_id,
    )


def test_switch_and_outcome_isolation(tmp_path):
    from tests.test_emergency_v3_design import golden_parts
    from tests.test_emergency_v4_design import GOLDEN

    pharmacy = Pharmacy(tmp_path / "native")
    run, _, _ = visit(tmp_path, pharmacy, enabled=False)
    assert run["fulfilment"]["status"] == "disabled" and not pharmacy.writes
    assert not any(e.get("operation") in OPERATORS for e in run["events"])
    assert v4_checks.pharmacy_checks(run) == {"writes_use_designated_accounts": True}
    clinical = dict(run)
    del clinical["fulfilment"]
    assert golden_parts(clinical) == json.loads(GOLDEN.read_bytes())["digests"][next(iter(profiles_v3()))]["clinical"]
    with pytest.raises(ValueError):
        LinkedEncounterRunner(None, None, scenario_design="emergency-v3", pharmacy_npc=False)

    pharmacy = Pharmacy(tmp_path / "empty" / "native")
    pharmacy.stock = 0
    run, _, _ = visit(tmp_path / "empty", pharmacy)
    result = run["fulfilment"]
    assert (result["status"], result["reason"], result["message"]) == ("not_completed", "stock", "Insufficient stock")
    assert run["status"] == "completed" and run["workflow_complete"] and run["native_complete"]
    assert not run.get("technical_failure_code") and fulfilment.eligible(result)
    assert recovery_reason(run, max_fresh_retries=2) is None
    from twinhospital.linked import document_fact_verification

    audit = document_fact_verification.verified_audits(run, policy=document_fact_verification.POLICY, assisted=False)
    assert audit["cited_note_verification"]["locked_readback"] == "verified"
    assert "pharmacy_two_person_dispense" not in v4_checks.pharmacy_checks(run)
    assert (
        len(
            [
                e
                for e in run["events"]
                if e.get("operation") == "dispense.prepare" and e["event"] == "business_request_intent"
            ]
        )
        == 1
    )


@pytest.mark.parametrize("lost", WRITES)
def test_restart_after_committed_write(tmp_path, lost, monkeypatch):
    pharmacy = Pharmacy(tmp_path / "native")
    run, _, _ = visit(tmp_path, pharmacy, enabled=False)
    signed = emergency.receipt(run, "order.attest")["readback"]
    payload = {"order_id": run["artifacts"]["ed_closure"]["order_id"]}
    journal = tmp_path / "continuation.jsonl"
    if os.name == "nt":
        # Windows has no POSIX directory descriptor. Exercise the real journal with a
        # regular file standing in for just the parent-directory lock and fsync.
        directory_flag = 1 << 28
        open_file = os.open
        monkeypatch.setattr(os, "O_DIRECTORY", directory_flag, raising=False)

        def open_fixture(path, flags, *args, **kwargs):
            if flags & directory_flag and Path(path) == tmp_path:
                return open_file(tmp_path / "directory-handle", os.O_RDWR | os.O_CREAT, 0o600)
            return open_file(path, flags, *args, **kwargs)

        monkeypatch.setattr(os, "open", open_fixture)

    def lose_response(method):
        if method == lost:
            raise KeyboardInterrupt

    pharmacy.after_write = lose_response

    def execute():
        continuation = JournaledEncounterContinuation(journal, {"run_id": run["run_id"]})
        execution = _Execution.for_closed_pharmacy(run, continuation.backend(pharmacy.port))
        for operation, (role, _) in OPERATORS.items():
            execution.perform(operation, payload, role, write=operation != "dispense.read")

    with pytest.raises(KeyboardInterrupt):
        execute()
    pharmacy.after_write = lambda path: None
    # Reopen the gateway from its persisted operation state, with the same simulated hospital.
    pharmacy.native = NativeOpenHISPort(pharmacy.directory, clients=pharmacy.sessions, audit_accounts=True)
    pharmacy.port = PaperProtocolPort(pharmacy.native)
    monkeypatch.setattr(pharmacy.native, "recover_payment_draft", lambda binding, ids: deepcopy(pharmacy.draft))
    execute()
    execution = _Execution.for_closed_pharmacy(run, pharmacy.port)
    result = fulfilment.stage(execution, signed)
    assert result["status"] == "completed", result
    assert pharmacy.writes == Counter(WRITES)
    assert pharmacy.stock == 99_999 and pharmacy.requests[0]["statusEnum"] == "COMPLETED"


@pytest.mark.parametrize("failure", ["once", "always"])
def test_transport_is_the_only_inline_retry(tmp_path, monkeypatch, failure):
    pharmacy = Pharmacy(tmp_path / "native")
    real = pharmacy.sessions["pharmacist"].post
    attempted = []

    def lost(path, body):
        if path.endswith("/pageOutpatientPharmacyDispenseRecords"):
            attempted.append(path)
            if failure == "always" or len(attempted) == 1:
                raise NativeTransportError("Lost pharmacy readback")
        return real(path, body)

    monkeypatch.setattr(pharmacy.sessions["pharmacist"], "post", lost)
    run, _, _ = visit(tmp_path, pharmacy)
    assert len(attempted) == 2 and run["status"] == "completed"
    assert pharmacy.writes == Counter(WRITES)
    if failure == "once":
        assert run["fulfilment"]["status"] == "completed" and v4_checks.pharmacy_two_person_dispense(run)
    else:
        assert run["fulfilment"]["reason"] == "transport"


def test_candidate_identity_and_native_business_gates(tmp_path):
    pharmacy = Pharmacy(tmp_path / "native")
    run, _, _ = visit(tmp_path, pharmacy, enabled=False)
    client = pharmacy.sessions["pharmacist"]
    payload = {"encounterId": run["encounter_id"], "lines": [{"dispenseId": "slip-1", "quantity": 1}]}
    for pid, message in ((DISPENSER, "EX-OPP-202"), ("admin", "Administrator"), (PREPARER, "PREPARATION")):
        with pytest.raises(NativeRejected, match=message):
            client.post(
                "/outpatientPharmacyDispense/savePrepareOutpatientMedicationDispense",
                {**payload, "preparerPractitionerId": pid},
            )
    with pytest.raises(NativeRejected, match="cannot be dispensed"):
        client.post("/outpatientPharmacyDispense/dispenseOutpatientMedications", payload)
    pharmacy.candidates.clear()
    execution = _Execution.for_closed_pharmacy(run, pharmacy.port)
    result = fulfilment.stage(execution, emergency.receipt(run, "order.attest")["readback"])
    assert result["status"] == "not_completed" and "candidate" in result["message"]
    for operation, role in (
        ("dispense.issue", "pharmacist_preparer"),
        ("note.attest", "pharmacist"),
        ("order.attest", "cashier"),
        ("dispense.prepare", "pharmacist"),
    ):
        with pytest.raises(NativeBlocked):
            pharmacy.port.execute(
                operation,
                {"order_id": run["artifacts"]["ed_closure"]["order_id"]},
                {**execution.context, "actor_id": role + "-1", "role": role, "idempotency_key": "refusal"},
            )


def test_backfill_preserves_original_record_and_reports_source(tmp_path, monkeypatch):
    from twinhospital.tools import ward_replay

    batch = tmp_path / "fict"
    label = next(iter(profiles_v3()))
    root = batch / "example" / label
    # The clinical fixture names its registered prescriber fixture-doctor.
    username, org, _ = ROLE_SETTINGS["doctor"]
    monkeypatch.setitem(ROLE_SETTINGS, "doctor", (username, org, "fixture-doctor"))
    pharmacy = Pharmacy(root / "native")
    run, _, case = visit(root, pharmacy, enabled=False, run_id=f"fict:example:{label}")
    [file] = (root / "runs").glob("*/run.json")
    original = file.read_bytes()
    record = {"result_path": str(file), "status": "completed", "attempt_number": 1}
    spec = {
        "scenario_design": emergency.DESIGN_V4,
        "prescribing_diagnosis": run["prescribing_diagnosis"],
        "pharmacy_npc": False,
    }
    write(batch / "batch_summary.json", {"cases": [{"case_id": "example", "attempts": {label: record}}]})
    write(batch / "specification.json", spec)
    write(tmp_path / "case.json", case)
    write(tmp_path / "manifest", {"cases": [{"case_id": "example", "path": str(tmp_path / "case.json")}]})
    cfg = SimpleNamespace(
        name="fict",
        batch=batch,
        scenario_design=emergency.DESIGN_V4,
        his_url="fixture",
        credentials=None,
        his_interface="native",
        deploy=None,
        path=lambda key: tmp_path / key,
    )
    monkeypatch.setattr(
        backlog,
        "NativeOpenHISPort",
        lambda folder, **kw: NativeOpenHISPort(folder, clients=pharmacy.sessions, audit_accounts=True),
    )
    pharmacy.stock = 0
    assert backlog.fulfil_batch(cfg)["not_completed"] == 1
    pharmacy.stock = 10
    assert backlog.fulfil_batch(cfg)["completed"] == 1
    assert backlog.fulfil_batch(cfg)["skipped"] == 1
    assert file.read_bytes() == original
    assert pharmacy.writes == Counter(WRITES)
    row = backlog.report_result(run, spec, backlog.stored_results(batch))
    assert row["source"] == "after_the_fact" and row["status"] == "completed" and not row["pharmacy_npc"]
    assert all(row["checks"].values())
    [group] = fulfilment_table([{"fulfilment": row}])
    assert group["closed_encounters"] == 1 and group["completed_share"] == 1
    assert group["result_sources"] == {"after_the_fact": 1}
    entry = {"run_id": run["run_id"], "batch": batch.name, "path": str(file)}
    flow = ward_replay.selected_events(entry, run)
    ward_replay.check_flow("A1-B1-C1", flow)
    assert tuple(e["act"] for e in flow[-4:]) == ward_replay.PHARMACY
    assert all(e["fulfilment_source"] == "after_the_fact" for e in flow[-5:])
    assert ward_replay.selected_events({**entry, "batch": "other"}, run)[-1]["fulfilment"] == "disabled"
    with pytest.raises(ValueError, match="identifier"):
        ward_replay.selected_events({**entry, "run_id": "other"}, run)
    altered = deepcopy(run)
    altered["artifacts"]["ed_closure"]["order_id"] = "another"
    with pytest.raises(ValueError, match="another signed closure"):
        ward_replay.selected_events(entry, altered)
    assert run["fulfilment"]["status"] == "disabled"
    assert json.loads(file.read_bytes())["fulfilment"]["status"] == "disabled"


def test_dispense_completion_and_account_proof_are_separate(tmp_path):
    pharmacy = Pharmacy(tmp_path / "native")
    run, _, _ = visit(tmp_path, pharmacy)
    original = backlog.report_result(run, {}, {})
    changed = deepcopy(run)
    changed["fulfilment"]["write_accounts"] = {}
    missing = backlog.report_result(changed, {}, {})
    assert missing["status"] == "completed" and missing["checks"]["writes_use_designated_accounts"] is False
    changed["fulfilment"]["lines"] = []
    incomplete = backlog.report_result(changed, {}, {})
    [table] = fulfilment_table([{"fulfilment": r} for r in (original, missing, {**missing, "checks": {}}, incomplete)])
    assert table["completed"] == 3 and table["closed_encounters"] == 4
    assert table["completed_with_verified_accounts"] == 1
    assert table["completed_with_failed_account_check"] == 1
    assert table["completed_without_account_check"] == 1
    assert table["verified_account_share_among_completed"] == 1 / 3
    assert fulfilment_table([{"fulfilment": incomplete}])[0]["verified_account_share_among_completed"] is None


def test_refusal_table_distinguishes_native_evidence_from_bridge_decisions(tmp_path, monkeypatch):
    project = "twinhospital-exp-smoke-fict"
    monkeypatch.setenv("TH_OPENHIS_PROJECT", project)
    monkeypatch.setenv("TH_OPENHIS_PORT", "28082")
    refusals.require_test_project(project)
    for other in ("twinhospital-exp", "twinhospital-exp-smoke-study", "twinhospital-exp-smoke-fict-other"):
        with pytest.raises(ValueError):
            refusals.require_test_project(other)
    pharmacy = Pharmacy(tmp_path / "native")
    run, _, _ = visit(tmp_path, pharmacy, enabled=False)
    probe = refusals.BusinessProbes(pharmacy.native, run, emergency.receipt(run, "order.attest")["readback"], "admin")
    execution = _Execution.for_closed_pharmacy(run, probe)
    for action in list(refusals.EXPECTED)[:4]:
        role = "doctor" if action == "edit_locked_note" else "pharmacy_npc"
        result = execution.perform("refusal.probe", {"action": action}, role)
        assert result["observed"] == result["expected"] == "refused" and result["layer"] == "openhis"
        assert result["evidence_kind"] == "application_rejection"
        assert result["message"]
        assert execution.perform("refusal.probe", {"action": action}, role) == result
    assert not pharmacy.writes
    source = {
        "project": project,
        "observations": [
            {
                "action": action,
                "observed": observed,
                "layer": "openhis",
                "message": "Fictional recorded decision",
                "readback_verified": observed == "allowed",
            }
            for action, observed in zip(
                refusals.CROSS_ACCOUNT, ("refused", "allowed", "allowed", "refused"), strict=True
            )
        ],
    }
    rows = refusals.observed_account_rows(source, project)
    assert rows["cashier_signs_order"]["expected"] == "unknown"
    assert rows["cashier_signs_order"]["evidence_kind"] == "imported_observation"
    source["observations"][0]["message"] = "HTTP 404 on /fixture"
    assert refusals.observed_account_rows(source, project)[refusals.CROSS_ACCOUNT[0]]["observed"] == "inconclusive"
    source["observations"][1]["readback_verified"] = False
    with pytest.raises(ValueError, match="evidence"):
        refusals.observed_account_rows(source, project)


@pytest.mark.parametrize("code", [400, 403, 404, 429])
def test_refusal_probe_separates_http_errors_from_business_decisions(tmp_path, monkeypatch, code):
    from tests.support import pharmacy as support

    original = support.Client.post

    def post(self, path, payload):
        try:
            return original(self, path, payload)
        except NativeRejected:
            raise NativeError(f"HTTP {code} on " + path) from None

    monkeypatch.setattr(support.Client, "post", post)
    pharmacy = Pharmacy(tmp_path / "native")
    run, _, _ = visit(tmp_path, pharmacy, enabled=False)
    probe = refusals.BusinessProbes(pharmacy.native, run, emergency.receipt(run, "order.attest")["readback"], "admin")
    execution = _Execution.for_closed_pharmacy(run, probe)
    result = execution.perform("refusal.probe", {"action": "pharmacist_names_self"}, "pharmacy_npc")
    assert result["message"].startswith(f"HTTP {code}")
    assert result["observed"] == ("refused" if code == 400 else "inconclusive")
    assert result["evidence_kind"] == ("http_rejection" if code == 400 else "http_error")
    assert refusals.native_refusal(NativeError(result["message"])) is (code == 400)
    assert execution.perform("refusal.probe", {"action": "pharmacist_names_self"}, "pharmacy_npc") == result
    legacy = {"data": {"observed": "refused", "message": result["message"]}}
    assert refusals._cached_receipt(legacy)["data"]["observed"] == result["observed"]
    assert not pharmacy.writes
    assert not refusals.native_refusal(NativeError("HTTP 500 on /x"))
    assert not refusals.native_refusal(NativeUnauthorized("/x"))


def test_split_lots_match_the_original_signed_quantity_before_payment(tmp_path):
    pharmacy = Pharmacy(tmp_path / "native")
    run, _, _ = visit(tmp_path, pharmacy, enabled=False)
    (first,) = pharmacy.rows
    first["quantity"] = 0.5
    pharmacy.rows.append({**first, "lotNumber": "LOT-B", "dispenseId": "slip-2"})
    signed = emergency.receipt(run, "order.attest")["readback"]
    result = fulfilment.stage(_Execution.for_closed_pharmacy(run, pharmacy.port), signed)
    assert result["status"] == "completed", result
    assert {r["lotNumber"] for r in result["lines"]} == {"LOT-1", "LOT-B"}
    assert sum(r["quantity"] for r in result["lines"]) == signed[0]["quantity"]
    pharmacy = Pharmacy(tmp_path / "changed" / "native")
    run, _, _ = visit(tmp_path / "changed", pharmacy, enabled=False)
    pharmacy.requests[0]["quantity"] = 2
    result = fulfilment.stage(_Execution.for_closed_pharmacy(run, pharmacy.port), signed)
    assert result["status"] == "not_completed" and not pharmacy.writes


def test_post_closure_checkpoint_and_native_audit(tmp_path):
    pharmacy = Pharmacy(tmp_path / "native")
    saved = {}

    def check_checkpoint(method):
        if method == WRITES[0]:
            [path] = (tmp_path / "runs").glob("*/run.json")
            saved.update(json.loads(path.read_bytes()))

    pharmacy.after_write = check_checkpoint
    run, _, _ = visit(tmp_path, pharmacy)
    assert saved["status"] == "completed" and saved["fulfilment"]["reason"] == "interrupted"
    assert emergency.verified_closure(saved) == emergency.verified_closure(run)
    assert saved["history_coverage"] == run["history_coverage"]
    assert saved["history_query_counts"] == run["history_query_counts"] and saved["calls"] == run["calls"]
    assert recovery_reason(saved, max_fresh_retries=2) is None
    signed = emergency.receipt(run, "order.attest")["readback"]
    (line,) = run["fulfilment"]["lines"]
    slips = [
        {
            "id": str(line["dispenseId"]),
            "preparer": PREPARER,
            "issuer": DISPENSER,
            "quantity": line["quantity"],
            "lot": line["lotNumber"],
        }
    ]
    payments = [{"channel": "CASH", "amount": "1"}]

    def query(sql):
        if "FROM med_medication_dispense" in sql:
            assert "status_enum='COMPLETED'" in sql
            return slips
        assert "p.status_enum='SUCCESS'" in sql and "d.result_enum='SUCCESS'" in sql
        return payments

    def audit():
        verify_dispensing(pharmacy.native, SimpleNamespace(value=query), run, run["fulfilment"], signed)

    audit()
    slips[0]["preparer"] = DISPENSER
    with pytest.raises(NativeError, match="preparation"):
        audit()
    slips[0]["preparer"] = PREPARER
    payments[0]["channel"] = "OTHER"
    with pytest.raises(NativeError, match="cash"):
        audit()


def test_historical_absence_and_terminal_reasons(tmp_path):
    pharmacy = Pharmacy(tmp_path / "native")
    run, _, _ = visit(tmp_path, pharmacy, enabled=False)
    del run["fulfilment"]
    row = backlog.report_result(run, {}, {})
    assert row["source"] == "absent" and row["status"] == "disabled" and row["pharmacy_npc"] is False
    assert row["checks"] == {"writes_use_designated_accounts": False}
    assert fulfilment.eligible(backlog.effective(run, {})[0])
    for reason in ("his_refused", "amount_mismatch", "readback", "unknown"):
        run["fulfilment"] = {"status": "not_completed", "reason": reason}
        result, source = backlog.effective(run, {})
        assert source == "in_run" and not fulfilment.eligible(result)


def test_pharmacy_fhir_contract_is_scoped_to_enabled_visits():
    from twinhospital.linked.fhir_his import operation_code, operation_definitions

    old, enabled = operation_definitions(), operation_definitions(pharmacy_npc=True)
    assert enabled.keys() - old.keys() == {operation_code(op) for op in OPERATORS}
    assert all(enabled[name] == definition for name, definition in old.items())
    for op in OPERATORS:
        definition = enabled[operation_code(op)]
        parameters = {p["name"]: p for p in definition["parameter"] if p["use"] == "in"}
        for key in ("order_id", "idempotency_key", "actor_id", "run_id"):
            assert parameters[key]["type"] == "Identifier" and parameters[key]["min"] == 1
        assert definition["affectsState"] is (op != "dispense.read")
