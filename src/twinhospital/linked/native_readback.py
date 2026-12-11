"""Read the stored OpenHIS document and medication signature state."""

import json

# OutpatientChargeAppService completes the medication request at cash settlement.
# Subsequent preparation and dispensing advance the separate medication dispense rows.
VALID_SIGNED_REQUEST_STATES = frozenset({"ACTIVE", "VERIFIED", "COMPLETED"})


def document_body(doc):
    content = doc["content"]
    if isinstance(content, str):
        content = json.loads(content)
    return json.loads(content["content"][0]["content"][0]["text"])


def verify_dispensing(native, db, run, result, signed):
    """Fresh API and read-only database evidence for audit --observe-native."""
    from twinhospital.linked.native_his import ROLE_SETTINGS
    from twinhospital.linked.native_observation import q
    from twinhospital.linked.native_pharmacy import number, records, require, slips

    binding = native._binding(run)
    progress = binding["orders"][result["order_id"]]["fulfilment"]
    client = native._client("pharmacist")
    selected = slips(client, binding, {str(r["requestId"]): r for r in signed})
    live = records(client, binding, selected, progress["issue_date"])
    require(
        {str(r["dispenseId"]): r for r in live} == {str(r["dispenseId"]): r for r in result["lines"]},
        "Live dispensing records differ from the pharmacy result",
    )
    ids = ",".join(q(key) for key in selected)
    rows = db.value(
        "SELECT coalesce(json_agg(json_build_object('id',id::text,'preparer',preparer_id::text,"
        "'issuer',practitioner_id::text,'quantity',dispense_quantity::text,'lot',lot_number)), '[]') "
        "FROM med_medication_dispense WHERE NOT is_deleted AND status_enum='COMPLETED' "
        f"AND encounter_id={q(binding['encounter_id'])} AND patient_id={q(binding['patient_id'])} AND id IN ({ids})"
    )
    require(
        {r["id"] for r in rows} == set(selected)
        and all(
            r["preparer"] == ROLE_SETTINGS["pharmacist_preparer"][2]
            and r["issuer"] == ROLE_SETTINGS["pharmacist"][2]
            and number(r["quantity"]) == number(selected[r["id"]]["quantity"])
            and r["lot"] == selected[r["id"]]["lotNumber"]
            for r in rows
        ),
        "Native preparation, issue or lot differs from the dispensing record",
    )
    amounts = db.value(
        "SELECT coalesce(json_agg(json_build_object('channel',d.pay_enum,'amount',d.amount::text)), '[]') "
        "FROM fin_payment_rec_detail d JOIN fin_payment_reconciliation p ON p.id=d.reconciliation_id "
        "WHERE NOT p.is_deleted AND NOT d.is_deleted AND p.status_enum='SUCCESS' AND d.result_enum='SUCCESS' "
        f"AND p.id={q(result['payment_id'])} AND p.encounter_id={q(binding['encounter_id'])} "
        f"AND p.patient_id={q(binding['patient_id'])} AND p.enterer_id={q(ROLE_SETTINGS['cashier'][2])}"
    )
    require(
        amounts
        and all(r["channel"] == "CASH" for r in amounts)
        and sum(number(r["amount"]) for r in amounts) == number(progress["amount"]),
        "Native cash payment differs",
    )
