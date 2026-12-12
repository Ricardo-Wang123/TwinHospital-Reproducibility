"""Record OpenHIS business refusals and bridge decisions for an explicitly named fictional instance."""

import argparse
import json
import os
import re
from pathlib import Path

from twinhospital.handoff.ed_readback import recorded_runs, verify_live_closure
from twinhospital.handoff.run import RunConfig
from twinhospital.linked.clinical import _Execution
from twinhospital.linked.emergency import DESIGN_V4, verified_closure
from twinhospital.linked.file_lock import acquire_exclusive
from twinhospital.linked.native_his import (
    ROLE_SETTINGS,
    NativeBlocked,
    NativeError,
    NativeOpenHISPort,
    NativeRejected,
    digest,
    isolated_port,
    write_private,
)
from twinhospital.linked.native_pharmacy import preparer, require, slips
from twinhospital.linked.protocol_his import PaperProtocolPort

EXPECTED = {
    "pharmacist_names_self": "refused",
    "administrator_as_preparer": "refused",
    "preparation_before_settlement": "refused",
    "edit_locked_note": "refused",
    "other_account_edits_doctor_note": "refused",
    "pharmacist_locks_doctor_note": "allowed",
    "preparer_dispenses_own_slip": "allowed",
    "cashier_signs_order": "unknown",
}
CROSS_ACCOUNT = tuple(EXPECTED)[4:]


def require_test_project(project):
    if (
        not re.fullmatch(r"twinhospital-exp-smoke-[a-z0-9-]+", project)
        or not any(word in project for word in ("fict", "refusal"))
        or project != os.environ.get("TH_OPENHIS_PROJECT")
        or isolated_port() == 28081
    ):
        raise ValueError(
            "A matching explicitly configured fictional or refusal smoke instance and dedicated port are required"
        )


def native_refusal(exc):
    """Only an application rejection or the historical HTTP 400 observation counts as refused."""
    return isinstance(exc, NativeRejected) or (type(exc) is NativeError and _http_observation(str(exc))[0] == "refused")


def row(action, expected, observed, layer, message, evidence_kind="bridge_decision"):
    return {
        "action": action,
        "expected": expected,
        "observed": observed,
        "layer": layer,
        "message": message,
        "evidence_kind": evidence_kind,
    }


def _http_observation(message):
    if message.startswith("HTTP 400 on "):
        return "refused", "http_rejection"
    return "inconclusive", "http_error"


def _cached_receipt(receipt):
    """Read legacy receipts conservatively without repeating a write."""
    data = receipt["data"]
    if "evidence_kind" in data:
        return receipt
    decision, kind = data["observed"], "legacy_observation"
    if decision == "refused" and re.match(r"HTTP 4\d\d on ", data["message"]):
        decision, kind = _http_observation(data["message"])
    return {**receipt, "data": {**data, "observed": decision, "evidence_kind": kind}}


def observed_account_rows(evidence, project):
    """Read previously captured server decisions. A missing observation never becomes an experimental result."""
    if evidence.get("project") != project:
        raise ValueError("Refusal evidence belongs to another project")
    results = {}
    for entry in evidence["observations"]:
        action = entry["action"]
        if (
            action not in CROSS_ACCOUNT
            or action in results
            or entry["layer"] != "openhis"
            or entry["observed"] not in {"refused", "allowed"}
            or not entry["message"]
            or (entry["observed"] == "allowed" and entry.get("readback_verified") is not True)
        ):
            raise ValueError("Missing or conflicting native refusal evidence")
        observed = entry["observed"]
        if observed == "refused" and re.match(r"HTTP 4\d\d on ", entry["message"]):
            observed, _ = _http_observation(entry["message"])
        results[action] = row(action, EXPECTED[action], observed, "openhis", entry["message"], "imported_observation")
    return results


class BusinessProbes:
    def __init__(self, native, run, signed, admin_id):
        self.native = native
        self.binding = native._binding(run)
        self.signed = {str(r["requestId"]): r for r in signed}
        self.note = verified_closure(run)["document_id"]
        self.admin_id = admin_id
        self.path = native.root / "refusal_probes.private.json"

    def execute(self, operation, payload, context):
        action = payload["action"]
        key = context["idempotency_key"]
        state = json.loads(self.path.read_bytes()) if self.path.exists() else {}
        if key in state:
            if "receipt" not in state[key]:
                raise ValueError("Previous refusal probe has an unresolved outcome")
            return _cached_receipt(state[key]["receipt"])
        account = "doctor" if action == "edit_locked_note" else "pharmacist"
        client = self.native._client(account)
        require(str(client.identity["practitionerId"]) == ROLE_SETTINGS[account][2], "Wrong probe session")
        if action == "edit_locked_note":
            identity = {"documentId": self.note}

            def read_note():
                return client.post("/document/getContent", identity)

            snapshot = read_note
            before = snapshot()
            require(
                before["status"] == "LOCKED" and str(before["encounterId"]) == self.binding["encounter_id"],
                "Expected the locked fictional note",
            )
            content = before["content"]
            body = {
                **identity,
                "content": content if isinstance(content, str) else json.dumps(content),
                "saveVersion": True,
            }

            def save_note():
                return client.post("/document/save", body)

            submit = save_note
        else:

            def read_slips():
                return slips(client, self.binding, self.signed)

            snapshot = read_slips
            before = snapshot()
            require(
                all(r["statusEnum"] == "DRAFT" for r in before.values()), "Refusal probes need unsettled draft slips"
            )
            person = {
                "pharmacist_names_self": ROLE_SETTINGS["pharmacist"][2],
                "administrator_as_preparer": self.admin_id,
                "preparation_before_settlement": preparer(client)["id"],
            }[action]
            body = {
                "encounterId": self.binding["encounter_id"],
                "preparerPractitionerId": person,
                "lines": [
                    {k: r[k] for k in ("dispenseId", "dispenseLocationId", "quantity", "lotNumber")}
                    for r in before.values()
                ],
            }

            def save_slips():
                return client.post("/outpatientPharmacyDispense/savePrepareOutpatientMedicationDispense", body)

            submit = save_slips

        state[key] = {"action": action, "before_hash": digest(before)}
        write_private(self.path, state)
        try:
            response = submit()
        except NativeError as exc:
            message = str(exc)
            if isinstance(exc, NativeRejected):
                observed, kind = "refused", "application_rejection"
            elif type(exc) is NativeError and re.match(r"HTTP 4\d\d on ", message):
                observed, kind = _http_observation(message)
            else:
                raise
            after = snapshot()
            require(after == before, "Rejected request did not preserve the native record")
        else:
            after = snapshot()
            if action == "edit_locked_note":
                require(
                    str(response["id"]) == self.note and after["content"] == before["content"], "Missing save readback"
                )
            else:
                require(all(r["statusEnum"] == "IN_PROGRESS" for r in after.values()), "Missing preparation readback")
            observed, message = "allowed", "OpenHIS accepted the request and returned the bound record"
            kind = "verified_readback"
        receipt = self.native._result(
            row(action, EXPECTED[action], observed, "openhis", message, kind),
            after,
            native=observed == "allowed",
            source="fictional_instance_probe",
        )
        state[key]["receipt"] = receipt
        write_private(self.path, state)
        return receipt


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--project", required=True)
    parser.add_argument("--config", type=Path, required=True)
    parser.add_argument("--run-id", required=True, help="A closed, unsettled fictional v4 assignment")
    parser.add_argument(
        "--admin-practitioner-id", required=True, help="The fixture's platform administrator practitioner"
    )
    parser.add_argument(
        "--evidence", type=Path, help="Previously observed cross-account server decisions from this test instance"
    )
    parser.add_argument("--output", required=True, type=Path)
    args = parser.parse_args()
    require_test_project(args.project)
    cfg = RunConfig(args.config)
    if cfg.scenario_design != DESIGN_V4:
        raise ValueError("Refusal probes require a fictional emergency-v4 batch")
    cases = json.loads(cfg.path("manifest").read_bytes())["cases"]
    imported = observed_account_rows(json.loads(args.evidence.read_bytes()), args.project) if args.evidence else {}
    with (cfg.batch / "batch.lock").open("a") as lock:
        acquire_exclusive(lock)
        matched = [
            (run, path)
            for case, run, path, record in recorded_runs(cfg.batch, cases, include_prior=False)
            if run["run_id"] == args.run_id
            and run["status"] == "completed"
            and not record.get("invalidated")
            and case["data_kind"] == run["data_kind"] == "synthetic_independent"
        ]
        if len(matched) != 1:
            raise ValueError("Expected one completed fictional assignment")
        run, path = matched[0]
        native = NativeOpenHISPort(path.parents[2] / "native", credentials_path=cfg.credentials, base_url=cfg.his_url)
        probes = BusinessProbes(native, run, verify_live_closure(native, run), args.admin_practitioner_id)
        execution = _Execution.for_closed_pharmacy(run, probes)
        table = [
            execution.perform(
                "refusal.probe", {"action": action}, "doctor" if action == "edit_locked_note" else "pharmacy_npc"
            )
            for action in EXPECTED
            if action not in CROSS_ACCOUNT
        ]
        table.extend(imported.values())
        execution = _Execution.for_closed_pharmacy(run, PaperProtocolPort(native))
        for action, operation, role, payload in (
            (
                "pharmacist_locks_doctor_note",
                "note.attest",
                "pharmacist",
                {"note_id": probes.binding["note"]["logical_id"], "version": probes.binding["note"]["version"]},
            ),
            (
                "preparer_dispenses_own_slip",
                "dispense.issue",
                "pharmacist_preparer",
                {"order_id": run["artifacts"]["ed_closure"]["order_id"]},
            ),
        ):
            try:
                execution.perform(operation, payload, role)
            except NativeBlocked as exc:
                table.append(row(action, "refused", "refused", "bridge", str(exc)))
            else:
                table.append(row(action, "refused", "allowed", "bridge", "Bridge returned a verified receipt"))
        write_private(
            args.output,
            {"project": args.project, "rows": table, "unobserved": [a for a in CROSS_ACCOUNT if a not in imported]},
        )


if __name__ == "__main__":
    main()
