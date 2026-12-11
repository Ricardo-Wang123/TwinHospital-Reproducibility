"""Fictional outpatient financial and pharmacy service responses, shared by the native and visit tests."""

from collections import Counter
from collections.abc import Callable
from copy import deepcopy

from twinhospital.linked.native_accounts import WRITE_ACCOUNTS, WRITE_PATHS
from twinhospital.linked.native_his import ROLE_SETTINGS, NativeOpenHISPort, NativeRejected
from twinhospital.linked.native_pharmacy import DISPENSABLE
from twinhospital.linked.protocol_his import PaperProtocolPort

PREPARER = ROLE_SETTINGS["pharmacist_preparer"][2]
DISPENSER = ROLE_SETTINGS["pharmacist"][2]
STAMP = "2026-01-01T12:00:00"


class Pharmacy:
    def __init__(self, directory):
        self.writes = Counter()
        self.sessions = {}
        self.charges = []
        self.rows = []
        self.requests = []
        self.draft = {}
        self.accounts = {}
        self.docs = {}
        self.candidates = [{"practitionerId": PREPARER, "displayName": "Fixture Preparer"}]
        self.stock = 100_000
        self.directory = directory
        self.after_write: Callable[[str], None] = lambda path: None
        self.native = NativeOpenHISPort(directory, clients=self.sessions, audit_accounts=True)
        self.native.clients = self.sessions
        for role in ("doctor", "cashier", "pharmacist"):
            self.sessions[role] = Client(self, role)
        self.port = PaperProtocolPort(self.native)

    def signed(self, context, order, rows):
        self.requests = [{**r, "authoredById": ROLE_SETTINGS["doctor"][2]} for r in rows]
        for n, row in enumerate(rows, 1):
            self.rows.append(
                {
                    "dispenseId": f"slip-{n}",
                    "medReqId": row["requestId"],
                    "encounterId": row["encounterId"],
                    "medicationId": row["productDefinitionId"],
                    "unitCode": row["unitCode"],
                    "quantity": row["quantity"],
                    "lotNumber": f"LOT-{n}",
                    "dispenseLocationId": "322954949549363200",
                    "statusEnum": "DRAFT",
                    "limitTime": "2000-01-01T00:00:00",
                }
            )
            self.charges.append(
                {
                    "chargeItemId": f"charge-{n}",
                    "serviceId": row["requestId"],
                    "serviceTable": "med_medication_request",
                    "quantityValue": row["quantity"],
                    "totalPrice": row["quantity"],
                    "statusCode": "PLANNED",
                }
            )
        key = context["run_id"] + ":" + context["case_id"]
        binding = {k: context[k] for k in ("patient_id", "encounter_id")}
        ids = [r["requestId"] for r in rows]
        self.native.state["bindings"][key] = {
            **binding,
            "registration_name": "Fixture Patient",
            "orders": {order: {"status": "signed", "native_ids": ids}},
            "note": {"status": "draft"},
        }
        self.port.state["queues"][key] = binding
        self.native.state["idempotency"]["fixture-signed"] = {
            "operation": "order.attest",
            "state": "complete",
            "result": {"data": {"order_id": order}, "readback": deepcopy(self.requests)},
        }
        self.port.state["attestations"][key + ":" + order] = {
            "signatory_id": ROLE_SETTINGS["doctor"][2],
            "native_ids": ids,
        }
        self.native._save()
        self.port._save()

    def clinical_write(self, op, payload, context, result):
        if op not in WRITE_PATHS:
            return
        account = WRITE_ACCOUNTS[op]
        row = {
            "path": WRITE_PATHS[op],
            "session": account,
            "username": ROLE_SETTINGS[account][0],
            "user_id": "fixture-user-" + account,
            "practitioner_id": "fixture-doctor" if account == "doctor" else ROLE_SETTINGS[account][2],
            "active": True,
        }
        if row["path"] == "/document/save":
            row["document"] = {"id": "fixture-note", "createdBy": row["user_id"], "updatedBy": row["user_id"]}
        if op == "registration.create":
            row.update(name="Fixture Cashier", cashierName="Fixture Cashier")
        if op == "encounter.begin_consultation":
            row["doctorId"] = "fixture-doctor"
        self.accounts[context["idempotency_key"]] = [row]
        if op == "order.attest":
            self.signed(context, payload["order_id"], result["readback"])
        if op in {"note.attest", "encounter.record_disposition"}:
            doc = result["readback"]
            self.docs[doc["id"]] = deepcopy(doc)
        if op == "encounter.record_disposition":
            self.native.state["idempotency"][context["idempotency_key"]] = {
                "operation": op,
                "state": "complete",
                "result": deepcopy(result),
            }
            self.native._save()
        if op == "note.attest":
            self.native._binding(context)["note"]["status"] = "locked"
            self.native._save()

    def write_accounts(self):
        return {**self.accounts, **self.native.write_accounts()}


class Client:
    def __init__(self, pharmacy, role):
        self.pharmacy = pharmacy
        username, _, pid = ROLE_SETTINGS[role]
        self.identity = {
            "userName": username,
            "id": "fixture-user-" + role,
            "practitionerId": pid,
            "isActive": True,
            "isLockedOut": False,
        }

    def post(self, path, payload):
        pharmacy = self.pharmacy
        method = path.rsplit("/", 1)[-1]

        def refuse(message):
            raise NativeRejected(path, message)

        if method == "getContent":
            return deepcopy(pharmacy.docs[payload["documentId"]])
        if method == "save":
            doc = pharmacy.docs[payload["documentId"]]
            if doc["status"] == "LOCKED":
                refuse("文书已锁定或归档，不可修改")
            raise AssertionError("The refusal fixture exercises the doctor's locked note")
        if method == "listDoctorStationAdvice":
            return {"content": deepcopy(pharmacy.requests)}
        if method == "loadPendingChargeItems":
            paid = all(r["statusCode"] == "SETTLED" for r in pharmacy.charges)
            return {
                "encounterId": payload["encounterId"],
                "items": deepcopy(pharmacy.charges),
                "settlementInsuranceOptions": [
                    {
                        "paymentId": pharmacy.draft["paymentDraftId"],
                        "chargeItemIds": pharmacy.draft["chargeItemIds"],
                        "displayAmount": pharmacy.draft["displayAmount"],
                        "medfeeSumamt": sum(r["totalPrice"] for r in pharmacy.charges),
                    }
                ]
                if paid
                else [],
            }
        if method == "listOriginalPayChannelCodes":
            assert payload["paymentId"] == pharmacy.draft["paymentDraftId"]
            return list(pharmacy.draft["channels"])
        if method == "loadPharmacyDispensePageInit":
            return {
                "preparerCandidatePage": {"content": pharmacy.candidates, "totalElements": len(pharmacy.candidates)}
            }
        if method == "pageEncounterMedicationDispenseSlips":
            return {"content": deepcopy(pharmacy.rows), "totalCount": len(pharmacy.rows)}
        if method == "pageOutpatientPharmacyDispenseRecords":
            assert payload["dispenseDateFrom"] <= payload["dispenseDateTo"] and payload["patientKeyword"]
            rows = [
                {
                    **r,
                    "patientId": pharmacy.requests[0]["patientId"],
                    "pharmacyLocationId": r["dispenseLocationId"],
                    "dispenserName": r["dispensingPractitionerName"],
                    "dispenserPractitionerId": DISPENSER,
                    "dispenseTime": STAMP,
                    "recordTypeCode": "DISPENSE",
                }
                for r in pharmacy.rows
                if r["statusEnum"] == "COMPLETED"
            ]
            return {"content": rows, "totalCount": len(rows)}
        result = None
        if method == "preSettleOutpatientCharges":
            pharmacy.draft = {
                "paymentDraftId": "payment-1",
                "chargeItemIds": payload["chargeItemIds"],
                "displayAmount": sum(r["totalPrice"] for r in pharmacy.charges),
            }
            result = deepcopy(pharmacy.draft)
        elif method == "confirmOutpatientChargeSettlement":
            if payload["paymentDetails"] != [
                {"payChannelCode": "CASH", "amount": str(pharmacy.draft["displayAmount"])}
            ]:
                refuse("Cash amount mismatch")
            assert (
                payload["paymentDraftId"] == pharmacy.draft["paymentDraftId"]
                and payload["billDate"]
                and payload["outcomeEnum"]
            )
            for charge in pharmacy.charges:
                charge.update(statusCode="SETTLED", cashierUserId=self.identity["practitionerId"])
            pharmacy.draft["channels"] = [d["payChannelCode"] for d in payload["paymentDetails"]]
            for row in pharmacy.rows:
                assert row["statusEnum"] == "DRAFT"
                row["statusEnum"] = "PREPARATION"
            for request in pharmacy.requests:
                request["statusEnum"] = "COMPLETED"
        elif method == "savePrepareOutpatientMedicationDispense":
            pid = payload["preparerPractitionerId"]
            if pid == self.identity["practitionerId"]:
                refuse("EX-OPP-202 调配药师不能与当前登录用户为同一人")
            if pid == "admin":
                refuse("Administrator cannot prepare")
            if any(r["statusEnum"] != "PREPARATION" for r in pharmacy.rows):
                refuse("PREPARATION required")
            if pharmacy.stock < sum(r["quantity"] for r in pharmacy.rows):
                refuse("Insufficient stock")
            assert pid == PREPARER
            for line, row in zip(payload["lines"], pharmacy.rows, strict=True):
                assert line == {k: row[k] for k in ("dispenseId", "dispenseLocationId", "lotNumber", "quantity")}
                row.update(statusEnum="IN_PROGRESS", preparerPractitionerName="Fixture Preparer")
        elif method == "dispenseOutpatientMedications":
            if any(r["statusEnum"] not in DISPENSABLE for r in pharmacy.rows):
                refuse("Slip cannot be dispensed")
            for line, row in zip(payload["lines"], pharmacy.rows, strict=True):
                assert line["dispenseId"] == row["dispenseId"]
                row.update(statusEnum="COMPLETED", dispensingPractitionerName="Fixture Dispenser")
                pharmacy.stock -= row["quantity"]
        else:
            raise AssertionError(path)
        pharmacy.writes[method] += 1
        pharmacy.after_write(method)
        return result
