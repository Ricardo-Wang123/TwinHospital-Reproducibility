"""Flag locked v4 fields for review using only the confirming physician's visible inputs."""

import re
from collections import Counter, defaultdict
from decimal import Decimal, InvalidOperation

from twinhospital.linked import chart_projection, emergency

POLICY = "cited_field_review_v1"
_DENIES = re.compile(r"^(?:the )?(?:patient |pt )?denies\b", re.I)
_REPORTS = re.compile(r"^(?:the )?(?:patient|pt) (?:reports|endorses)\b", re.I)
_NEGATIVE = re.compile(r"\b(?:no|not|never|without|negative|denies|absence|lack)\b", re.I)


def _readings(observation):
    """Keep the parent reference of every row in a multi-measurement panel."""
    panel = observation.get("current_encounter_measurements") or {}
    history = observation.get("hospital_history") or {}
    for page in (panel, *(entry["page"] for entry in history.get("queried_pages") or [])):
        for row in page.get("records") or []:
            record = (
                chart_projection.expand_projected_record(page, row)
                if chart_projection.supported_page(page)
                else row.get("record") or {}
            )
            yield row.get("record_ref"), record, page is panel
    for block in (observation.get("ed_results") or {}).values():
        for table in block.get("tables", []):
            for row in emergency.table_records(table):
                yield row.get("record_ref"), row, False


def _value(text):
    raw = str(text).strip()
    try:
        number = Decimal(raw)
    except InvalidOperation:
        return raw
    return number if number.is_finite() else raw


def _label(text):
    return " ".join(str(text).casefold().split())


def _measurement_issue(item, sources):
    if not sources:
        return "no_direct_measurement_source"
    # Partial labels and alternative units are prompts to inspect, never clinical judgments.
    label = _label(item.get("name") or item.get("test"))
    named = [(v, u) for name, v, u in sources if name == label or name.endswith(" " + label)]
    if not named:
        return "measurement_label_review"
    same_unit = [v for v, u in named if u == item["unit"].strip()]
    if not same_unit:
        return "measurement_unit_review"
    if _value(item["value"]) not in same_unit:
        return "measurement_value_review"
    return None


def review(run):
    """Return item IDs and reasons only. A note with no flags still has unscored clinical support."""
    author = next(
        c
        for c in reversed(run["calls"])
        if c["status"] == "completed" and c["observation"]["action"] == "finalize_note"
    )
    ledger = author["evidence_ledger"]
    visible = {e["id"]: ledger["keys"].get(e["id"]) for e in ledger["entries"]}
    records = defaultdict(list)
    has_vitals = False
    for ref, record, current in _readings(author["observation"]):
        if not ref:
            continue
        for row in record.get("measurements") or [record]:
            if not isinstance(row, dict):
                continue
            value = next(
                (row[k] for k in ("numeric_value_raw", "value_raw", "value") if row.get(k) not in (None, "")), None
            )
            name = row.get("name") or row.get("display")
            if name and value is not None:
                unit = str(row.get("unit_raw") or row.get("unit") or "").strip()
                records[ref].append((_label(name), _value(value), unit))
                has_vitals |= current and ref in visible.values()

    items = run["artifacts"]["attested_note"]["content"]["items"]
    objective = items["Objective"]
    flags = []
    measurements = 0
    if has_vitals and not objective["Vital Signs"]:
        flags.append({"heading": "Vital Signs", "code": "empty_vital_signs"})
    for heading in ("Vital Signs", "Results"):
        for item in objective[heading]:
            if item["value"]:
                measurements += 1
                sources = [r for cite in item["cites"] for r in records.get(visible.get(cite), [])]
                issue = _measurement_issue(item, sources)
            else:
                issue = None if item.get("finding") else "empty_result"
            if issue:
                flags.append({"item_id": item["id"], "code": issue})
    for item in items["Subjective"]["History of Present Illness"]:
        text = item["text"]
        if (item["kind"] == "denial" and _REPORTS.match(text) and not _NEGATIVE.search(text)) or (
            item["kind"] == "finding" and _DENIES.match(text)
        ):
            flags.append({"item_id": item["id"], "code": "polarity_review"})
    return {"policy": POLICY, "measurement_items": measurements, "flags": flags}


def summary(reviews):
    return {
        "policy": POLICY,
        "notes_reviewed": len(reviews),
        "notes_flagged": sum(bool(r["flags"]) for r in reviews),
        "measurement_items": sum(r["measurement_items"] for r in reviews),
        "flag_counts": dict(Counter(f["code"] for r in reviews for f in r["flags"])),
    }
