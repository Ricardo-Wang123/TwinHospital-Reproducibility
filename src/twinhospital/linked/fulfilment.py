"""Post-closure pharmacy work. The signed encounter is its only clinical input."""

from collections import defaultdict
from copy import deepcopy
from decimal import Decimal
from typing import Any

from twinhospital.linked.native_his import (
    ROLE_SETTINGS,
    NativeBlocked,
    NativeError,
    NativeRejected,
    NativeTransportError,
)
from twinhospital.linked.native_observation import ObservationUnknown
from twinhospital.linked.native_pharmacy import DISPENSABLE, OPERATORS, number, require

RETRYABLE = frozenset({"transport", "stock", "reservation_expired", "interrupted"})


def eligible(result):
    return (
        result is None
        or result.get("status") == "disabled"
        or (result.get("status") == "not_completed" and result.get("reason") in RETRYABLE)
    )


def failure(exc) -> dict[str, Any]:
    message = str(exc)
    if isinstance(exc, (NativeTransportError, ObservationUnknown)):
        reason = "transport"
    elif any(word in message.lower() for word in ("reservation expired", "预留过期", "预占过期")):
        reason = "reservation_expired"
    elif any(word in message.lower() for word in ("stock", "库存不足", "可用库存", "可用量不足")):
        reason = "stock"
    elif any(word in message.lower() for word in ("amount mismatch", "金额", "账单单价")):
        reason = "amount_mismatch"
    else:
        reason = "his_refused" if isinstance(exc, (NativeRejected, NativeBlocked)) else "readback"
    return {"status": "not_completed", "reason": reason, "message": message}


def verified_lines(receipts, signed, encounter):
    """Independently join the request lines, preparation slips and final dispensing records."""
    settled, prepared, issued, final = (receipts[op] for op in OPERATORS)
    charges = settled["charges"]
    require(
        signed
        and settled["payment_id"]
        and settled["channels"] == ["CASH"]
        and charges
        and all(
            c["statusCode"] == "SETTLED" and str(c["cashierUserId"]) == ROLE_SETTINGS["cashier"][2] for c in charges
        ),
        "Missing settled medication charges or cashier",
    )
    require(
        sum(number(c["totalPrice"]) for c in charges) == number(settled["amount"]) > 0, "Settlement amount mismatch"
    )
    candidate = prepared["preparer_candidate"]
    require(
        candidate == issued["preparer_candidate"] == final["preparer_candidate"]
        and candidate["id"] == ROLE_SETTINGS["pharmacist_preparer"][2]
        and candidate["name"],
        "Missing preparer identity",
    )
    rows = {str(r["requestId"]): r for r in signed}
    require(len(rows) == len(signed), "Duplicate signed request")
    previous = None
    issuers = {str(r["dispenseId"]): r["dispensingPractitionerName"] for r in issued["lines"]}
    for receipt, statuses in ((prepared, DISPENSABLE), (issued, {"COMPLETED"}), (final, {"COMPLETED"})):
        totals = defaultdict(Decimal)
        lots = {}
        for line in receipt["lines"]:
            rid, did = str(line["medReqId"]), str(line["dispenseId"])
            quantity = number(line["quantity"])
            require(
                line["dispenseId"]
                and did not in lots
                and line["lotNumber"]
                and line["dispenseLocationId"]
                and quantity > 0
                and str(line["encounterId"]) == encounter
                and line["statusEnum"] in statuses
                and line["unitCode"] == rows[rid]["unitCode"]
                and str(line["medicationId"]) == str(rows[rid]["productDefinitionId"])
                and line["preparerPractitionerName"] == candidate["name"],
                "Incomplete or conflicting slip evidence",
            )
            totals[rid] += quantity
            lots[did] = (rid, line["lotNumber"], str(line["dispenseLocationId"]), quantity)
            if receipt is final:
                require(
                    str(line["dispenserPractitionerId"]) == ROLE_SETTINGS["pharmacist"][2] != candidate["id"]
                    and line["dispensingPractitionerName"]
                    and line["dispensingPractitionerName"] == issuers[did]
                    and line["dispenseTime"],
                    "Missing dispenser identity or time",
                )
        require(
            totals == {k: number(v["quantity"]) for k, v in rows.items()}, "Dispensed quantity differs from signature"
        )
        require(previous is None or lots == previous, "Slip identity or reserved lot changed")
        previous = lots
    charge_totals = defaultdict(Decimal)
    charge_ids = set()
    for c in charges:
        require(c["chargeItemId"] and str(c["chargeItemId"]) not in charge_ids, "Missing or duplicate charge")
        charge_ids.add(str(c["chargeItemId"]))
        anchor = str(c["serviceId"])
        if c["serviceTable"] == "med_medication_request":
            rid = anchor
        elif c["serviceTable"] == "med_medication_dispense" and previous and anchor in previous:
            rid = previous[anchor][0]
        else:
            raise NativeError("Medication charge lacks a signed request or reserved slip")
        charge_totals[rid] += number(c["quantityValue"])
    require(
        charge_totals == {k: number(v["quantity"]) for k, v in rows.items()}, "Settled quantities differ from signature"
    )
    return final["lines"]


def stage(execution, signed):
    closure = execution.result["artifacts"]["ed_closure"]
    receipts = {}
    try:
        for operation, (role, _) in OPERATORS.items():
            for attempt in range(2):
                try:
                    execution.perform(
                        operation, {"order_id": closure["order_id"]}, role, write=operation != "dispense.read"
                    )
                    break
                except NativeTransportError:
                    if attempt:
                        raise
            receipt = execution.events[-1]["response"]
            require(
                receipt["status"] in {"executed", "replayed", "ok"}
                and receipt["readback_verified"] is True
                and (operation == "dispense.read" or receipt["native_effect"] is True),
                "Unverified pharmacy receipt",
            )
            receipts[operation] = receipt["readback"]
        lines = verified_lines(receipts, signed, closure["encounter_id"])
        return {
            "status": "completed",
            "order_id": closure["order_id"],
            "payment_id": receipts["charge.settle"]["payment_id"],
            "lines": deepcopy(lines),
        }
    except Exception as exc:
        return failure(exc)


def account_evidence(execution):
    try:
        reader = getattr(execution.runner.backend, "write_accounts", None)
        return deepcopy(reader()) if reader else {}
    except (OSError, ValueError, TypeError, KeyError, NativeError):
        # Missing audit evidence fails check 7 independently of dispensing and clinical closure.
        return {}


def after_closure(execution):
    from twinhospital.linked.emergency import receipt

    result = {"status": "disabled"}
    accounts = {}
    try:
        accounts = account_evidence(execution)
        if execution.runner.pharmacy_npc:
            signed = receipt({"events": execution.events}, "order.attest")["readback"]
            execution.checkpoint_closed_encounter(accounts)
            result = stage(execution, signed)
            accounts = account_evidence(execution)
    except Exception as exc:
        result = failure(exc)
    execution.result["fulfilment"] = {**result, "write_accounts": accounts}
