"""Bind each signed drug to a fact in the prescriber's actual input."""

import json
import re

from twinhospital.linked.chart_projection import expand_projected_record
from twinhospital.linked.emergency import table_records

PROTOCOL = "signed_medication_rationale_v3"
RESPONSE_INSTRUCTION = (
    " For each selected catalogue name write a short, drug-specific reason that connects a real "
    "clinical finding to the choice. In each medications row, select the ID of the supporting "
    "excerpt from medication_rationale_sources. A search with no results is an unknown, not "
    "evidence for a positive clinical finding."
)
PLAN_START = "[Signed medication rationale]"
PLAN_END = "[End signed medication rationale]"
_START_LINE = r"^[ \t]*" + re.escape(PLAN_START) + r"[ \t]*$"
_END_LINE = r"^[ \t]*" + re.escape(PLAN_END) + r"[ \t]*$"
PLAN_BLOCK = re.compile(_START_LINE + r"\n(?:(?!" + _START_LINE + r").)*?" + _END_LINE, re.M | re.S)
PLAN_MARKERS = re.compile(r"(?:" + _START_LINE + "|" + _END_LINE + r")\n?", re.M)
FINAL_ORDER_LABEL = "Final ED orders"
_PLAN_HEADING = re.compile(
    r"^[ \t]*#*[ \t]*(?:\*\*)?(?:Plan|计划|诊疗计划)(?:\*\*)?"
    r"(?:[ \t]*[:：](?:\*\*)?[ \t]*|[ \t]*$)",
    re.I,
)
_AUTHORED_ORDER_FIELD = re.compile(
    r"^[ \t]*(?:(?:[-*]+|\d+[.)])[ \t]+)?(?:\*\*)?"
    r"(?:final\s+(?:ED\s+)?(?:orders?|prescription|medication\s+(?:plan|list))"
    r"|ED\s+medications?|(?:signed|approved)\s+(?:ED\s+)?(?:medication\s+)?(?:orders?|prescription)"
    r"|最终\s*(?:ED\s*)?(?:医嘱|订单|指令|处方|用药清单)|(?:已)?签署(?:药物)?(?:医嘱|订单|处方))"
    r"(?:\*\*)?[ \t]*[:：](?:\*\*)?[ \t]*(.*)$",
    re.I,
)
_INLINE_DISPOSITION = re.compile(r"[ \t]*\|[ \t]*(?=(?:\*\*)?(?:ED\s*)?(?:disposition|处置)[ \t]*[:：])", re.I)


def _excerpt(value):
    if isinstance(value, dict):
        # Identify the clinical value and its context in the source field order.
        value = " | ".join(
            f"{key}={val}"
            if isinstance(val, (str, int, float))
            else f"{key}={json.dumps(val, ensure_ascii=False, sort_keys=True)}"
            for key, val in value.items()
            if key not in {"record_ref", "source_encounter_ref"} and val is not None and val != ""
        )
    return " ".join(str(value).split())[:480] if value is not None else ""


def visible_sources(observation):
    """Index delivered facts only. Each ID is local to this signature call."""
    context = observation["clinical_context"]
    sources = {}
    seen = set()

    def add(kind, reference, value):
        text = _excerpt(value)
        key = (kind, str(reference), text)
        if text and key not in seen:
            seen.add(key)
            sources[f"E{len(sources) + 1}"] = {"source": kind, "source_locator": str(reference), "excerpt": text}

    for index, reason in enumerate((observation.get("triage_record") or {}).get("recorded_reasons", []), 1):
        add("ED triage record", f"triage/{index}", reason)
    for turn in context.get("conversation", []):
        if turn["speaker_role"] == "patient" and turn.get("text"):
            add("Patient report", turn["sequence"], turn["text"])
    handoff = context.get("handoff") or {}
    for fact in handoff.get("facts", []):
        if fact.get("fact_id") and fact.get("value"):
            add("Intake report", fact["fact_id"], fact["value"])

    history = context.get("hospital_history") or {}
    ips = history.get("initial_view", {}).get("opening_summary") or {}
    add("Opening IPS", "patient", ips.get("patient"))
    for field in ("problem_list", "allergies", "medications", "prior_discharge_diagnoses", "prior_working_assessment"):
        section = ips.get(field) or {}
        label = {
            key: section[key]
            for key in ("status", "record_label", "patient_report", "prior_documentation")
            if key in section
        }
        if label:
            add("Opening IPS", field, label)
        for index, entry in enumerate(section.get("entries", []), 1):
            add("Opening IPS", entry.get("record_ref", f"{field}/{index}"), entry)

    measurements = context.get("current_encounter_measurements") or {}
    for row in measurements.get("records", []):
        add("Current measurement", row["record_ref"], row["record"])
    for entry in history.get("queried_pages", []):
        page = entry["page"]
        for row in page["records"]:
            add(f"Chart query ({page['section']})", row["record_ref"], expand_projected_record(page, row))
    # emergency-v2 shows the released ED results in their own tables (soap_visit.release_results).
    for block in (context.get("ed_results") or {}).values():
        for table in block.get("tables", []):
            for record in table_records(table):
                add(f"ED result ({table['section']})", record.get("record_ref"), record)
    return sources


def resolve_rationales(response, sources):
    # emergency-v2 rows also bind the drug to a recorded problem (soap_visit.py).
    return [
        {
            "name": row["name"],
            **({"problem_id": row["problem_id"]} if "problem_id" in row else {}),
            "reason": row["reason"],
            "evidence_id": row["evidence_id"],
            "evidence": sources[row["evidence_id"]],
        }
        for row in response["medications"]
    ]


def authored_note_text(text):
    """Exclude the carried-forward signed block from authored-text comparisons."""
    return PLAN_MARKERS.sub("", PLAN_BLOCK.sub("", text)).rstrip()


def _remove_authored_order_field(text, names):
    """Replace authored copies of the final-order field while retaining Plan narrative."""
    plan = continuation = False
    kept = []
    known_entries = {name.casefold() for name in names} | {"none"}
    for line in text.splitlines():
        heading = _PLAN_HEADING.match(line)
        plan = plan or heading is not None
        if plan:
            value = line[heading.end() :] if heading else line
            field = _AUTHORED_ORDER_FIELD.fullmatch(value)
            entries = _INLINE_DISPOSITION.split(field[1] if field else value, maxsplit=1)
            parts = {part.strip().casefold() for part in entries[0].strip().split("|") if part.strip()}
            if field or (continuation and parts and parts <= known_entries):
                if heading:
                    kept.append(heading[0].rstrip())
                if len(entries) > 1:
                    kept.append(entries[1])
                continuation = not entries[0].strip()
                continue
        continuation = False
        kept.append(line)
    return "\n".join(kept).rstrip()


def _plan_block(rationales, order=None):
    lines = [PLAN_START]
    if order is not None:
        lines.append(f"{FINAL_ORDER_LABEL}: {' | '.join(order['medication_names'])}")
    for row in rationales:
        reason = " ".join(row["reason"].split())
        if "cites" in row:
            lines.append(f"- {row['problem_id']} | {row['name']}: {reason} [{', '.join(row['cites'])}]")
            continue
        evidence = row["evidence"]
        lines.append(
            f"- {row['name']}: {reason} [{evidence['source']} / {evidence['source_locator']}] {evidence['excerpt']}"
        )
    lines.append(PLAN_END)
    return "\n\n" + "\n".join(lines)


def note_rationales_match(content, rationales, *, order=None):
    """Verify the protected section as stored, independently of the authored prose."""
    return (
        content.get("approved_medication_rationales") == rationales
        and (order is None or content.get("approved_medication_order_id") == order["order_id"])
        and content["text"].endswith(_plan_block(rationales, order))
    )


def carry_into_note(content, rationales, *, order=None):
    """Write the same approved structured records and their rendering into the SOAP Plan."""
    authored = authored_note_text(content["text"])
    updated = {**content, "approved_medication_rationales": rationales}
    if order is not None:
        authored = _remove_authored_order_field(authored, order["medication_names"])
        updated.update(
            approved_medication_order_id=order["order_id"], approved_medication_names=order["medication_names"]
        )
    return {**updated, "text": authored + _plan_block(rationales, order)}
