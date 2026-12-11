"""Cash settlement and two-person dispensing against the outpatient OpenHIS services."""

from collections import defaultdict
from decimal import Decimal, InvalidOperation

from twinhospital.linked.native_his import ROLE_SETTINGS, NativeBlocked, NativeError, now
from twinhospital.linked.native_readback import document_body

OPERATORS = {
    "charge.settle": ("cashier_npc", "cashier"),
    "dispense.prepare": ("pharmacy_npc", "pharmacist"),
    "dispense.issue": ("pharmacy_npc", "pharmacist"),
    "dispense.read": ("pharmacy_npc", "pharmacist"),
}
DISPENSABLE = {"IN_PROGRESS", "PREPARED", "SUMMARIZED"}


def require(condition, message):
    if not condition:
        raise NativeError(message)


def number(value):
    try:
        amount = Decimal(str(value))
    except InvalidOperation as exc:
        raise NativeError("Missing or invalid numeric pharmacy readback") from exc
    require(amount.is_finite() and amount >= 0, "Invalid pharmacy quantity or amount")
    return amount


def pages(fetch, *, spring=False):
    page, seen = 1, 0
    while True:
        result = fetch({"pageNo": page, "pageSize": 100})
        rows = result["content"]
        total = int(result["totalElements" if spring else "totalCount"])
        seen += len(rows)
        require(isinstance(rows, list) and seen <= total, "Invalid pharmacy page")
        yield from rows
        if seen == total:
            return
        require(rows, "Truncated pharmacy page")
        page += 1


def slips(client, binding, signed):
    encounter = binding["encounter_id"]
    rows = pages(
        lambda page: client.post(
            "/outpatientPharmacyDispense/pageEncounterMedicationDispenseSlips", {"encounterId": encounter, **page}
        )
    )
    selected = {}
    totals = defaultdict(Decimal)
    for row in rows:
        rid = str(row["medReqId"])
        if rid not in signed:
            continue
        key = str(row["dispenseId"])
        quantity = number(row["quantity"])
        require(
            row["dispenseId"]
            and key not in selected
            and str(row["encounterId"]) == encounter
            and str(row["medicationId"]) == str(signed[rid]["productDefinitionId"])
            and row["unitCode"] == signed[rid]["unitCode"]
            and quantity > 0
            and row["dispenseLocationId"]
            and row["lotNumber"]
            and row["statusEnum"],
            "Incomplete or conflicting native dispense slip",
        )
        totals[rid] += quantity
        selected[key] = {
            k: row.get(k)
            for k in (
                "dispenseId",
                "medReqId",
                "encounterId",
                "medicationId",
                "unitCode",
                "quantity",
                "lotNumber",
                "dispenseLocationId",
                "statusEnum",
                "preparerPractitionerName",
                "dispensingPractitionerName",
            )
        }
    require(totals == {k: number(v["quantity"]) for k, v in signed.items()}, "Slip quantities differ from signed order")
    return selected


def preparer(client):
    candidates = list(
        pages(
            lambda page: client.post("/outpatientPharmacyDispense/loadPharmacyDispensePageInit", page)[
                "preparerCandidatePage"
            ],
            spring=True,
        )
    )
    pid = ROLE_SETTINGS["pharmacist_preparer"][2]
    matches = [r for r in candidates if str(r["practitionerId"]) == pid]
    if len(matches) != 1 or not matches[0].get("displayName") or pid == str(client.identity["practitionerId"]):
        raise NativeBlocked("The designated independent preparer is missing from the pharmacy candidates")
    require(
        sum(row["displayName"] == matches[0]["displayName"] for row in candidates) == 1,
        "The preparer name in the slip cannot uniquely identify the candidate",
    )
    return {"id": pid, "name": matches[0]["displayName"]}


def charge_rows(client, binding, signed, reserved):
    listing = client.post("/outpatientCharge/loadPendingChargeItems", {"encounterId": binding["encounter_id"]})
    require(str(listing["encounterId"]) == binding["encounter_id"], "Charge encounter differs")
    rows = {}
    covered = defaultdict(Decimal)
    for row in listing["items"]:
        anchor = str(row["serviceId"])
        if row["serviceTable"] == "med_medication_dispense" and anchor in reserved:
            rid = str(reserved[anchor]["medReqId"])
        elif row["serviceTable"] == "med_medication_request" and anchor in signed:
            rid = anchor
        else:
            continue
        key = str(row["chargeItemId"])
        require(row["chargeItemId"] and key not in rows, "Duplicate or absent charge identity")
        covered[rid] += number(row["quantityValue"])
        rows[key] = {
            k: row.get(k)
            for k in (
                "chargeItemId",
                "serviceTable",
                "serviceId",
                "statusCode",
                "cashierUserId",
                "quantityValue",
                "totalPrice",
            )
        }
    require(covered == {k: number(v["quantity"]) for k, v in signed.items()}, "Charges differ from signed quantities")
    return rows, listing


def settle(port, client, binding, signed, reserved, progress):
    rows, listing = charge_rows(client, binding, signed, reserved)
    ids = sorted(rows)
    total = sum(number(r["totalPrice"]) for r in rows.values())
    require(ids and total > 0, "Missing payable amount for the signed medication charges")
    common = {"encounterId": binding["encounter_id"], "chargeItemIds": ids}
    if "charge_ids" in progress:
        require(ids == progress["charge_ids"] and total == number(progress["amount"]), "Settlement inputs changed")
    if all(r["statusCode"] == "PLANNED" for r in rows.values()):
        if "draft" not in progress:
            # The authenticated POST is journalled before transport. A stop before that
            # entry leaves no pending submission, even if we already saved its charge IDs.
            posted = port._account_log is None or any(
                row["path"] == "/outpatientCharge/preSettleOutpatientCharges" for row in port._account_log
            )
            if progress.get("draft_started") and posted:
                draft = port.recover_payment_draft(binding, ids)
            else:
                progress.update(charge_ids=ids, amount=str(total), draft_started=True)
                port._save()
                draft = client.post("/outpatientCharge/preSettleOutpatientCharges", common)
            require(draft.get("paymentDraftId"), "Missing OpenHIS payment draft")
            progress["draft"] = {
                "paymentDraftId": str(draft["paymentDraftId"]),
                "displayAmount": draft["displayAmount"],
            }
            port._save()
        draft = progress["draft"]
        require(number(draft["displayAmount"]) == total and total > 0, "Payment amount mismatch")
        client.post(
            "/outpatientCharge/confirmOutpatientChargeSettlement",
            {
                **common,
                "paymentDraftId": draft["paymentDraftId"],
                "billDate": now(),
                "outcomeEnum": "SUCCESS",
                "paymentDetails": [{"payChannelCode": "CASH", "amount": str(total)}],
            },
        )
        rows, listing = charge_rows(client, binding, signed, reserved)
    require(
        set(rows) == set(ids)
        and all(
            r["statusCode"] == "SETTLED" and str(r["cashierUserId"]) == ROLE_SETTINGS["cashier"][2]
            for r in rows.values()
        ),
        "Settlement or cashier missing from charge readback",
    )
    draft_id = progress.get("draft", {}).get("paymentDraftId")
    payments = [
        p
        for p in listing.get("settlementInsuranceOptions", [])
        if str(p["paymentId"]) == draft_id
        and sorted(str(i) for i in p["chargeItemIds"]) == ids
        and number(p["displayAmount"]) == total
        and number(p["medfeeSumamt"]) == total
    ]
    require(len(payments) == 1, "Payment does not match the cash draft and settled charges")
    channels = client.post("/outpatientRefund/listOriginalPayChannelCodes", {"paymentId": draft_id})
    require(channels == ["CASH"], "Settled payment did not use the cash channel")
    return {"payment_id": draft_id, "amount": str(total), "channels": channels, "charges": list(rows.values())}


def records(client, binding, selected, since):
    rows = pages(
        lambda page: client.post(
            "/outpatientPharmacyDispenseRecord/pageOutpatientPharmacyDispenseRecords",
            {
                "dispenseDateFrom": since,
                "dispenseDateTo": now()[:10],
                "recordTypeCode": "DISPENSE",
                "patientKeyword": binding["registration_name"],
                **page,
            },
        )
    )
    observed = {}
    for row in rows:
        key = str(row["dispenseId"])
        if key not in selected:
            continue
        slip = selected[key]
        require(
            key not in observed
            and row["recordTypeCode"] == "DISPENSE"
            and str(row["patientId"]) == binding["patient_id"]
            and str(row["encounterId"]) == binding["encounter_id"]
            and str(row["medReqId"]) == str(slip["medReqId"])
            and str(row["medicationId"]) == str(slip["medicationId"])
            and row["unitCode"] == slip["unitCode"]
            and number(row["quantity"]) == number(slip["quantity"])
            and row["lotNumber"] == slip["lotNumber"]
            and str(row["pharmacyLocationId"]) == str(slip["dispenseLocationId"])
            and str(row["dispenserPractitionerId"]) == ROLE_SETTINGS["pharmacist"][2]
            and row["dispenserName"]
            and row["dispenserName"] == slip["dispensingPractitionerName"],
            "Dispense record differs from the completed slip or designated dispenser",
        )
        observed[key] = {
            **slip,
            "dispenserPractitionerId": str(row["dispenserPractitionerId"]),
            "dispenseTime": row["dispenseTime"],
        }
    require(observed.keys() == selected.keys(), "Missing final dispense record")
    return list(observed.values())


def dispatch(port, operation, payload, context):
    role, account = OPERATORS[operation]
    if context.get("actor_id") != role + "-1" or context.get("role") != role or not context.get("idempotency_key"):
        raise NativeBlocked("Pharmacy operation requires its designated NPC session and idempotency key")
    binding = port._binding(context)
    order = binding["orders"].get(payload["order_id"])
    if not order or order["status"] != "signed" or binding.get("note", {}).get("status") != "locked":
        raise NativeBlocked("Pharmacy requires a locked note and signed medication order")
    dispositions = [
        entry["result"]["readback"]
        for entry in port.state["idempotency"].values()
        if entry.get("operation") == "encounter.record_disposition" and entry["state"] == "complete"
    ]
    if not any(
        doc.get("status") == "LOCKED"
        and str(doc.get("encounterId")) == binding["encounter_id"]
        and str(doc.get("patientId")) == binding["patient_id"]
        and document_body(doc).get("order_id") == payload["order_id"]
        for doc in dispositions
    ):
        raise NativeBlocked("Pharmacy requires the locked disposition for this signed order")
    client = port._client(account)
    if str(client.identity.get("practitionerId")) != ROLE_SETTINGS[account][2]:
        raise NativeBlocked("Authenticated pharmacy operator differs from the designated account")
    signed = {str(r["requestId"]): r for r in port._read_valid_signed_order(binding, order)}
    signatures = [
        entry["result"]["readback"]
        for entry in port.state["idempotency"].values()
        if entry.get("operation") == "order.attest"
        and entry["state"] == "complete"
        and entry["result"]["data"]["order_id"] == payload["order_id"]
    ]
    require(len(signatures) == 1, "Missing original native signature receipt")

    def quantities(rows):
        return sorted(
            (str(r["requestId"]), str(r["productDefinitionId"]), r["unitCode"], number(r["quantity"])) for r in rows
        )

    require(
        quantities(signatures[0]) == quantities(signed.values()), "Live order differs from signed product or quantity"
    )
    pharmacy = port._client("pharmacist")
    selected = slips(pharmacy, binding, signed)
    progress = order.setdefault("fulfilment", {})
    reserved = [
        {
            k: row[k]
            for k in (
                "dispenseId",
                "medReqId",
                "encounterId",
                "medicationId",
                "unitCode",
                "quantity",
                "lotNumber",
                "dispenseLocationId",
            )
        }
        for _, row in sorted(selected.items())
    ]
    if "reserved" not in progress:
        require(
            operation == "charge.settle" and all(r["statusEnum"] == "DRAFT" for r in selected.values()),
            "Cannot establish the signed order's draft lot reservations",
        )
        progress["reserved"] = reserved
        port._save()
    require(progress["reserved"] == reserved, "Reserved lot, location or quantity changed")
    if operation == "charge.settle":
        data = settle(port, client, binding, signed, selected, progress)
    else:
        require(progress.get("settled"), "Cash settlement has no verified readback")
        person = preparer(client)
        states = {r["statusEnum"] for r in selected.values()}
        if operation == "dispense.prepare":
            if states == {"PREPARATION"}:
                lines = [
                    {k: row[k] for k in ("dispenseId", "dispenseLocationId", "lotNumber", "quantity")}
                    for row in reserved
                ]
                client.post(
                    "/outpatientPharmacyDispense/savePrepareOutpatientMedicationDispense",
                    {
                        "encounterId": binding["encounter_id"],
                        "preparerPractitionerId": person["id"],
                        "lines": lines,
                    },
                )
                selected = slips(client, binding, signed)
            require(all(r["statusEnum"] in DISPENSABLE for r in selected.values()), "Preparation was not observed")
        else:
            require(
                all(r["preparerPractitionerName"] == person["name"] for r in selected.values()),
                "Slip preparer differs from the independent candidate",
            )
            if operation == "dispense.issue" and states <= DISPENSABLE:
                progress.setdefault("issue_date", now()[:10])
                port._save()
                client.post(
                    "/outpatientPharmacyDispense/dispenseOutpatientMedications",
                    {
                        "encounterId": binding["encounter_id"],
                        "lines": [{"dispenseId": row["dispenseId"]} for row in reserved],
                    },
                )
                selected = slips(client, binding, signed)
            require(all(r["statusEnum"] == "COMPLETED" for r in selected.values()), "Dispensing was not observed")
        require(
            all(r["preparerPractitionerName"] == person["name"] for r in selected.values()), "Slip preparer differs"
        )
        data = {"preparer_candidate": person, "lines": list(selected.values())}
        if operation == "dispense.read":
            data["lines"] = records(client, binding, selected, progress["issue_date"])
    if operation == "charge.settle":
        progress["settled"] = True
    return port._result(data, data, native=operation != "dispense.read", source="outpatient_pharmacy_readback")
