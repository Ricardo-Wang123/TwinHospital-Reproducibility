"""Case-stable source IDs and a separate, role-visible evidence table for each v4 call."""

from __future__ import annotations

from collections import Counter
from copy import deepcopy
from typing import Any

from twinhospital.linked import chart_projection, emergency
from twinhospital.linked.chart import HistoryChart
from twinhospital.linked.intake import UNKNOWN_REPLY
from twinhospital.linked.note_fields import item_text, iter_items

MEDICATION_SECTIONS = {
    "current_use_record",
    "current_use_items",
    "historical_orders",
    "historical_dispenses",
    "historical_administrations",
    "ed_medication_reconciliation",
    "ed_medication_administrations",
}
RESULT_SECTIONS = {
    "current_observations",
    "ed_workup",
    "ed_reassessment_workup",
    "ed_lab_reports",
    "ed_diagnostic_reports",
    "ed_reassessment_reports",
    "historical_observations",
    "historical_outpatient_measurements",
    "historical_microbiology",
}


def _prefix(section, kind):
    if section in {"allergy_record", "allergy_items", "ed_allergy_updates"} or "allergy" in kind:
        return "AL"
    if section in MEDICATION_SECTIONS or "medication" in kind:
        return "M"
    if kind in {"ed_collateral_history", "triage_reason"}:
        return "H"
    return "R" if section in RESULT_SECTIONS else "H"


class CaseIndex:
    """Number source keys before any workflow selects its visible subset. Store no clinical values here."""

    def __init__(self, patient_facts, chart: HistoryChart, opening=None, triage=()):
        counts = Counter()
        self.ids: dict[str, str] = {}
        self.keys: dict[str, str] = {}
        self.headers = {}
        self.allergy_refs = chart.record_refs("allergy_items")
        self.triage_refs = []
        triage_by_text = {}

        def register(prefix, key):
            if key not in self.ids:
                counts[prefix] += 1
                short = f"{prefix}{counts[prefix]}"
                self.ids[key] = short
                self.keys[short] = key

        for fact in patient_facts:
            register("F", fact["fact_id"])
        for section, ref, kind, reason in chart.record_index():
            if reason is not None:
                triage_by_text.setdefault(reason, ref)
            register(_prefix(section, kind), ref)
            self.headers.setdefault(section, ref)
        for i, _ in enumerate((opening or {}).get("prior_working_assessment", {}).get("entries", [])):
            register("H", self.prior_key(i))
        for i, reason in enumerate(triage):
            key = triage_by_text.get(reason, f"triage/recorded_reasons/{i}")
            register("H", key)
            self.triage_refs.append(key)

    def prior_key(self, index):
        return f"{self.headers['current_use_record']}/prior_visit/diagnoses/{index}"


def resolve(identifier: str, record: dict[str, Any]) -> list[str]:
    """Follow the stored graph, including private parents of a visible summary. Fail on missing roots or cycles."""

    def walk(node, path):
        if node in path:
            raise ValueError("Cycle in evidence links.")
        if node in record["links"]:
            parents = record["links"][node]
            if not isinstance(parents, list) or not parents:
                raise ValueError("Missing source links.")
            return [key for parent in parents for key in walk(parent, path | {node})]
        key = record["keys"].get(node)
        if not isinstance(key, str) or not key:
            raise ValueError("Unknown evidence source.")
        return [key]

    return list(dict.fromkeys(walk(identifier, set())))


def _clinical_text(value):
    """Render only fields in the delivered projection. Source pointers stay outside the table."""
    if isinstance(value, dict):
        parts = []
        for key, child in value.items():
            if key in {"detail_section", "query_section", "items_expanded", "item_count", "record_id"} or key.endswith(
                ("_ref", "_refs", "_id", "_ids")
            ):
                continue
            text = _clinical_text(child)
            if text:
                parts.append(f"{key.replace('_', ' ')}: {text}")
        return "; ".join(parts)
    if isinstance(value, list):
        return "; ".join(text for child in value if (text := _clinical_text(child)))
    return "" if value is None else str(value)


class EvidenceTable:
    def __init__(self, index: CaseIndex):
        self.index = index
        self.entries: dict[str, dict[str, Any]] = {}
        self.keys: dict[str, str] = {}
        self.links: dict[str, list[str]] = {}

    def add(self, identifier, source, text, **fields):
        if text:
            self.entries[identifier] = {"id": identifier, "source": source, "text": text, **fields}

    def leaf(self, key, source, text, **fields):
        identifier = self.index.ids[key]
        self.keys[identifier] = key
        self.add(identifier, source, text, **fields)
        return identifier

    def derived(self, identifier, source, text, links, parents, **fields):
        def inherit(node):
            if node in self.keys or node in self.links:
                return
            if node in self.index.keys:
                self.keys[node] = self.index.keys[node]
            elif node in parents["keys"]:
                self.keys[node] = parents["keys"][node]
            else:
                self.links[node] = list(parents["links"][node])
                for ancestor in self.links[node]:
                    inherit(ancestor)

        for parent in links:
            inherit(parent)
        self.links[identifier] = list(links)
        self.add(identifier, source, text, links=list(links), **fields)

    def record(self):
        return deepcopy({"entries": list(self.entries.values()), "keys": self.keys, "links": self.links})

    def chart_row(self, ref, source, row):
        if not ref:
            return
        text = _clinical_text(row)
        if text:
            time = row.get("time") or {}
            hours = time.get(
                "event_offset_hours",
                time.get(
                    "recorded_offset_hours", row.get("time.event_offset_hours", row.get("time.recorded_offset_hours"))
                ),
            )
            self.leaf(ref, source, text, **({"hours_from_arrival": hours} if hours is not None else {}))

    def chart_entries(self, context):
        history = context.get("hospital_history") or {}
        initial = history.get("initial_view") or {}
        opening = initial.get("opening_summary") or {}
        for field, section in (
            ("allergies", "allergy_record"),
            ("medications", "current_use_record"),
            ("problem_list", "problem_list"),
            ("prior_discharge_diagnoses", "diagnoses"),
            ("prior_working_assessment", "current_use_record"),
        ):
            block = opening.get(field) or {}
            header = {
                k: block[k]
                for k in (
                    "status",
                    "record_label",
                    "source_record_status",
                    "reconciliation_status",
                    "source_kind",
                    "as_of_offset_hours",
                    "patient_report",
                    "prior_documentation",
                )
                if k in block
            }
            if header and field != "prior_working_assessment":
                self.chart_row(self.index.headers.get(section), field, header)
            for i, row in enumerate(block.get("entries") or []):
                ref = row.get("record_ref") or (
                    self.index.prior_key(i) if field == "prior_working_assessment" else None
                )
                if not ref and field == "allergies":
                    ref = self.index.allergy_refs[i]
                self.chart_row(ref, field, row)
        if opening.get("patient"):
            self.chart_row(self.index.headers["demographics"], "opening IPS", opening["patient"])
        for section in ("allergy_record", "current_use_record"):
            if row := initial.get(section):
                self.chart_row(self.index.headers[section], section, row)
        pages = [
            context.get("current_encounter_measurements") or {},
            *(entry["page"] for entry in history.get("queried_pages") or []),
        ]
        pages.extend(
            initial.get(name) or {}
            for name in ("historical_laboratory_overview", "historical_diagnosis_overview", "recent_encounters")
        )
        for page in pages:
            for row in page.get("records") or []:
                record = (
                    chart_projection.expand_projected_record(page, row)
                    if chart_projection.supported_page(page)
                    else row.get("record", {})
                )
                self.chart_row(
                    row.get("record_ref"), page.get("section") or page.get("source_section") or "chart", record
                )
        for block in (context.get("ed_results") or {}).values():
            for table in block.get("tables", []):
                for row in emergency.table_records(table):
                    self.chart_row(row.get("record_ref"), table["section"], row)
        for row in history.get("ed_allergy_updates") or []:
            self.chart_row(row.get("record_ref"), "allergy update", row)


def mixed_unknown_turns(calls, events):
    answers = {c["sequence"]: c for c in calls if c["role"] == "patient" and c["status"] == "completed"}
    turns = set()
    for event in events:
        if event["event"] == "partially_answered_turn":
            call = answers[event["patient_call"]]
            answer = call["response"]
            if answer["unanswered"] and any(f["status"] != "unknown" for f in answer["source_facts"]):
                turns.add((event["dialogue_sequence"], call["phase"], answer["text"]))
    return turns


def unknown_turn(turn, mixed):
    return (
        turn["text"] in (UNKNOWN_REPLY, "No patient account of this was recorded at this ED visit.")
        or (turn["sequence"], turn.get("phase"), turn["text"]) in mixed
    )


def build_table(index, observation, statement_facts, *, dictations=(), confirmed=None, mixed=()):
    table = EvidenceTable(index)
    context = observation.get("clinical_context") or observation
    for i, reason in enumerate((observation.get("triage_record") or {}).get("recorded_reasons") or []):
        table.leaf(index.triage_refs[i], "ED triage", reason)
    question = ""
    for turn in context.get("transcript") or context.get("conversation") or []:
        if turn["speaker_role"] != "patient":
            question = turn["text"]
            continue
        sequence = turn["sequence"]
        turn_id = f"T{sequence}"
        for fact in statement_facts.get(sequence, []):
            if fact["status"] != "unknown":
                table.leaf(
                    fact["fact_id"], "patient", _clinical_text(fact["value"]), status=fact["status"], said_at=turn_id
                )
        if unknown_turn(turn, mixed):
            table.keys[turn_id] = turn_id
            table.add(turn_id, "patient", " ".join(filter(None, [question, turn["text"]])))
    for fact in (context.get("handoff") or {}).get("facts", []):
        identifier = index.ids[fact["fact_id"]]
        table.derived(
            "I" + identifier[1:],
            "intake report",
            _clinical_text(fact["value"]) or fact["status"],
            [identifier],
            {"keys": {}, "links": {}},
            status=fact["status"],
        )
    table.chart_entries(context)
    for prefix, source, items, parents in dictations:
        for i, item in enumerate(items, 1):
            identifier = f"{prefix}{i}"
            table.derived(identifier, source, item["text"], item["cites"], parents)
    if confirmed is not None:
        sections, problems, parents = confirmed
        for _, heading, item in iter_items(sections, problems):
            table.derived(item["id"], "confirmed note", item_text(heading, item), item["cites"], parents)
    return table.record()
