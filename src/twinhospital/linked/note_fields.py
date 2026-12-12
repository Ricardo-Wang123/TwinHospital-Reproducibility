"""Typed, cited items in the emergency-v4 ED note. Item IDs are local to a note version."""

from __future__ import annotations

from collections.abc import Iterator
from copy import deepcopy
from decimal import Decimal, InvalidOperation
from typing import Any

from jsonschema import Draft202012Validator

from twinhospital.linked import emergency
from twinhospital.linked.response_contracts import V3_OUTPUT_LIMITS as LIMITS
from twinhospital.linked.soap_visit import PLAN_PENDING, problem_line
from twinhospital.linked.vllm import closed_object

SUBJECTIVE = (
    "Chief Complaint",
    "History of Present Illness",
    "Past Medical History",
    "Family History",
    "Social History",
    "Medications",
    "Allergies",
)
OBJECTIVE = ("Vital Signs", "Physical Examination", "Results")
SYSTEMS = ("GENERAL", "HEENT", "RESP", "CV", "GI", "GU", "EXTREM", "NEURO", "SKIN", "PSYCH", "ACCESS")
TEXT = {"type": "string", "maxLength": LIMITS["characters_per_item"]}
REQUIRED_TEXT = {**TEXT, "minLength": 1}
FIELDS = {
    "Chief Complaint": {"text": REQUIRED_TEXT},
    "History of Present Illness": {"kind": {"enum": ["finding", "denial", "uncertain"]}, "text": REQUIRED_TEXT},
    "Past Medical History": {
        "condition": REQUIRED_TEXT,
        "category": {"enum": ["condition", "procedure", "functional_status"]},
        "status": {"enum": ["current", "past"]},
    },
    "Family History": {"relative": REQUIRED_TEXT, "condition": REQUIRED_TEXT},
    "Social History": {
        "substance": {"enum": ["tobacco", "alcohol", "drugs", "other"]},
        "status": {"enum": ["current", "past", "never"]},
        "text": REQUIRED_TEXT,
    },
    "Medications": {
        "name": REQUIRED_TEXT,
        "dose": TEXT,
        "unit": TEXT,
        "route": TEXT,
        "frequency": TEXT,
        "as_needed": {"type": "boolean"},
    },
    "Allergies": {"allergen": REQUIRED_TEXT, "reaction": TEXT},
    "Vital Signs": {"name": REQUIRED_TEXT, "value": REQUIRED_TEXT, "unit": TEXT},
    "Physical Examination": {
        "system": {"enum": list(SYSTEMS)},
        "status": {"enum": ["normal", "abnormal"]},
        "finding": REQUIRED_TEXT,
    },
    "Results": {"test": REQUIRED_TEXT, "value": TEXT, "unit": TEXT, "finding": TEXT},
    "Assessment": {"text": REQUIRED_TEXT},
}


def cites_schema(ids):
    return {"type": "array", "items": {"enum": list(ids)}, "minItems": 1, "maxItems": 4}


def citations(cites, ids):
    if (
        not isinstance(cites, list)
        or not 1 <= len(cites) <= 4
        or any(not isinstance(i, str) or i not in ids for i in cites)
    ):
        raise ValueError("Give one to four citations from the visible evidence table for each item.")
    return list(dict.fromkeys(cites))


def item_schema(heading, ids, *, shared_cites=False):
    cites = {"$ref": "#/$defs/cites"} if shared_cites else cites_schema(ids)
    item = closed_object({**FIELDS[heading], "cites": cites})
    if heading == "Allergies":
        return {"oneOf": [item, closed_object({"no_known_allergies": {"const": True}, "cites": cites})]}
    return item


def note_schema(problems, ids, limits=None):
    limits = limits or {}

    def group(headings, assessment=False):
        fields = {}
        for heading in headings:
            rows = {"type": "array", "items": item_schema("Assessment" if assessment else heading, ids)}
            cap = limits.get("items_in_results" if heading == "Results" else "items_per_heading")
            if assessment:
                rows["minItems"] = 1
            if cap is not None:
                rows["maxItems"] = cap
            fields[heading] = rows
        return closed_object(fields)

    return closed_object(
        {
            "Subjective": group(SUBJECTIVE),
            "Objective": group(OBJECTIVE),
            "Assessment": group((p["problem_id"] for p in problems), assessment=True),
        }
    )


ITEM_KEYS = frozenset(key for fields in FIELDS.values() for key in fields)
CUT_OFF_ERROR = (
    "{fields} reached the {cap}-character item limit and was cut off. Rewrite only that text in fewer than "
    "{cap} characters, keep the same facts and citations, and leave the rest of the response unchanged."
)


def cut_off_fields(rows):
    """Name each authored item field that reached the item limit.

    Constrained decoding closes a string at its schema limit, so a field of that length is cut mid-text.
    Rows come from a response that may not match its schema yet.
    """
    cap = LIMITS["characters_per_item"]
    return [
        f"{path}.{key}"
        for path, row in rows
        if isinstance(row, dict)
        for key, value in row.items()
        if key in ITEM_KEYS and isinstance(value, str) and len(value) >= cap
    ]


def validate_schema(value, schema):
    error = next(Draft202012Validator(schema).iter_errors(value), None)
    if error:
        path = ".".join(map(str, error.absolute_path)) or "response"
        raise ValueError(f"Check {path} against the required response ({error.validator}).")


def groups(sections, problems):
    for section, headings in (
        ("Subjective", SUBJECTIVE),
        ("Objective", OBJECTIVE),
        ("Assessment", [p["problem_id"] for p in problems]),
    ):
        for heading in headings:
            yield section, heading, sections[section][heading]


def iter_items(sections, problems) -> Iterator[tuple[str, str, dict[str, Any]]]:
    for section, heading, rows in groups(sections, problems):
        for row in rows:
            yield section, heading, row


def _measurement(item):
    name, value, unit = item["name"], item["value"], item["unit"]
    written = " ".join(filter(None, (name, value, unit)))
    key = unit.strip().casefold().replace("°", "")
    try:
        number = Decimal(value)
    except InvalidOperation:
        return written
    if not number.is_finite() or number.adjusted() > 8:
        return written
    if "temp" in name.casefold() and key in {"f", "fahrenheit"}:
        return f"{written} ({(number - 32) * 5 / 9:.1f} C)"
    if "temp" in name.casefold() and key in {"c", "celsius"}:
        return f"{written} ({number * 9 / 5 + 32:.1f} F)"
    if "weight" in name.casefold() and key in {"lb", "lbs", "pound", "pounds"}:
        return f"{written} ({number * Decimal('0.45359237'):.1f} kg)"
    if "weight" in name.casefold() and key in {"kg", "kilogram", "kilograms"}:
        return f"{written} ({number / Decimal('0.45359237'):.1f} lb)"
    return written


def item_text(heading, item):
    match heading:
        case "Past Medical History":
            return f"{item['condition']} ({item['status']})"
        case "Family History":
            return f"{item['relative']}: {item['condition']}"
        case "Social History":
            return f"{item['substance'].title()} ({item['status']}): {item['text']}"
        case "Medications":
            parts = [item[k] for k in ("name", "dose", "unit", "route", "frequency")]
            return " ".join(filter(None, [*parts, "as needed" if item["as_needed"] else ""]))
        case "Allergies":
            if item.get("no_known_allergies") is True:
                return "No known allergies"
            return item["allergen"] + (f" ({item['reaction']})" if item["reaction"] else "")
        case "Vital Signs":
            return _measurement(item)
        case "Physical Examination":
            return f"{item['system']}: {item['status']} - {item['finding']}"
        case "Results":
            return " ".join(filter(None, (item["test"], item["value"], item["unit"], item["finding"])))
        case _:
            return item["text"]


def note_content(raw, problems, ids, limits=None):
    """Validate the provider's exact wire fields before assigning IDs or rendering any text."""
    validate_schema(raw, note_schema(problems, ids, limits))
    sections = deepcopy(raw)
    lines = []
    counters = {"Subjective": 0, "Objective": 0}
    current = None
    total = assessment = 0
    for section, heading, rows in groups(sections, problems):
        if section != current:
            lines.append(section + ":")
            current = section
        if section == "Assessment":
            if not rows:
                raise ValueError("Give at least one cited Assessment sentence for every recorded problem.")
            lines.append(problem_line(next(p for p in problems if p["problem_id"] == heading)))
        else:
            lines.append(heading + ":")
        sentences = []
        for n, row in enumerate(rows, 1):
            row["cites"] = citations(row["cites"], ids)
            text = item_text(heading, row)
            if not text.strip() or any(
                isinstance(v, str) and (v != v.strip() or len(v.splitlines()) > 1) for v in row.values()
            ):
                raise ValueError("Write each note item on one line with its recorded field values.")
            # A structured result has four separately bounded fields. Joining them adds
            # labels, units and spaces to a value that can already occupy its full limit.
            # Count the whole rendered row below, without clipping the value or its cites.
            if (section, heading) != ("Objective", "Results") and len(text) > LIMITS["characters_per_item"]:
                raise ValueError("The note item exceeds the character limit.")
            if section == "Assessment":
                row["id"] = f"A:{heading}:{n}"
                assessment += len(text)
            else:
                counters[section] += 1
                row["id"] = f"{section[0]}{counters[section]}"
            total += len(text)
            sentences.append(text)
        if section == "Assessment" or heading == "History of Present Illness":
            lines.append(" ".join(sentences) or "None recorded")
        else:
            lines.extend(("- " + s for s in sentences) if sentences else ["None recorded"])
    if assessment > LIMITS["assessment_characters"] or total > LIMITS["note_characters"]:
        raise ValueError("The combined note items exceed the stated output limits.")
    text = "\n".join([*lines, "Plan:", PLAN_PENDING])
    if not emergency.soap_sections(text, preserve_text=True):
        raise ValueError("An item cannot introduce another SOAP section.")
    return {"text": text, "items": sections}


def apply_changes(content, changes, problems, ids, limits=None, *, idempotent_additions=False):
    """Resolve every edit against the displayed version, then number the next version once."""
    sections = deepcopy(content["items"])
    locations = {row["id"]: (rows, row) for _, _, rows in groups(sections, problems) for row in rows}
    if not isinstance(changes, list) or not changes:
        raise ValueError("List the item changes for a revision.")
    used = set()
    additions = []
    for change in changes:
        action = change["action"]
        if action == "add":
            if "problem_id" in change:
                rows = sections["Assessment"][change["problem_id"]]
            else:
                heading = change["heading"]
                rows = sections["Subjective" if heading in SUBJECTIVE else "Objective"][heading]
            additions.append((rows, deepcopy(change["new"])))
        else:
            target = change["item"]
            if target not in locations or target in used:
                raise ValueError("Change each existing item at most once using its displayed ID.")
            used.add(target)
            rows, row = locations[target]
            index = rows.index(row)
            if action == "delete":
                rows.pop(index)
            elif action == "replace":
                rows[index] = deepcopy(change["new"])
            else:
                raise ValueError("Use add, replace or delete.")
    for _, _, row in iter_items(sections, problems):
        row.pop("id", None)
    for rows, new in additions:
        if not idempotent_additions or new not in rows:
            rows.append(new)
    return note_content(sections, problems, ids, limits)
