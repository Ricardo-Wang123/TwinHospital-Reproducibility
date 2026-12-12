"""Rebuild human time from finished encounter traces.

The simulation is not paced: model speed says nothing about human work. This module reads a finished
run (run.json) after the fact and prices each human action at measured speeds
(study/SOAP_WORKFLOW.md#post-hoc-timeline-reconstruction). It has two steps:

1. ``workload(run)`` extracts quantities once per run: dialogue words and turns, words of prose, note drafts
   and the chart and result rows read for the first time, new words written or edited, copies pulled, words
   dictated, look-ups, structured entries, decisions, AI calls.
2. ``price(load, params)`` turns quantities into seconds. Time is linear in the parameters, so parameter
   draws are cheap.

``contrasts`` compares workflows within a case, under the emergency-v1 constants (``DEFAULT_TIMING``)
and under the reconstruction, with parameter draws shared by all workflows of a case. ``calibrate`` fits
the calibration parameters on the unassisted workflow to the ED audit-log medians. Documentation is
reported two ways, per run, in the baseline summary and in the contrasts: the audit-log category, which
calibration uses, and documentation with dictation, which is not calibrated.

Usage from the repository root:
    uv run python -m twinhospital.handoff.timeline RUNS... --output timeline.json
    uv run python -m twinhospital.handoff.timeline RUNS... --calibrate fitted_parameters.json
RUNS are run.json files or folders searched for run.json and *.run.json. Output from MIMIC runs is
MIMIC-derived: keep it in the authorized environment.
"""

from __future__ import annotations

import argparse
import json
import random
import re
import statistics
from collections import Counter, defaultdict
from pathlib import Path
from typing import cast

from twinhospital.linked import note_fields, v4_responses
from twinhospital.linked.emergency import DESIGN_V4, NOTE_HEADINGS, table_records
from twinhospital.linked.scenario_design import BASELINES, WORKFLOWS
from twinhospital.paths import CONFIG_DIR

# v1.3 classifies the emergency-v3 inputs: output limits and the design name are protocol, the formulary page
# feedback is a look-up, and the primary binding the physician confirms is chart reading. The echoed chart search
# term and the chart view's interpretation notes are metadata; a product strength is content. v1.2 read the
# first four as chart text and reported them as unclassified. v1.2 charges typing only for new words: text copied
# from the role's own earlier responses, or pulled from the chart into a note's Objective, costs one pull per item
# instead. Short rows of chart tables are read as result rows, not word by word, and reading a note draft is
# documentation. v1.1 read an emergency-v2 note once, by its sections, and classified the emergency-v2 keys below;
# v1 counted the note twice and the keys' prose as chart reading.
VERSION = "timeline_reconstruction_v1.4"
TIMING_SOURCE = "reconstructed_from_trace"
HUMAN_ROLES = ("doctor", "patient", "pharmacist")
AI_ROLES = frozenset({"preconsult_ai", "rx_ai", "scribe"})
# The physician waits for these tools' answers before the next step.
WAITED_AI_ROLES = frozenset({"rx_ai", "scribe"})
LOOKUP_ACTIONS = frozenset({"read_history", "search_formulary"})
PRESCRIBING_ACTIONS = frozenset({"propose_medication_names", "sign_medication_names"})
DICTATION_ACTIONS = frozenset({"write_brief", "dictate_addendum"})

# Observation keys, by what a person does with them.
PROTOCOL_KEYS = frozenset(
    {
        "action",
        "allergy_dialogue",
        "allowed_decisions",
        "allowed_problem_ids",
        "allowed_response_actions",
        "allowed_source_scope",
        "current_episode",
        "current_note_identity",
        "data_kind",
        "decision_instruction",
        "diagnosis_coding_scope",
        "diagnosis_scope",
        "documentation_fact_instruction",
        "ed_chart_as_of",
        "ed_chart_interpretation",
        "ed_clock_interpretation",
        "ed_order_scope",
        "ed_prescribing_task",
        "encounter_setting",
        "evidence_use",
        "fixed_allergy_history",
        "input_mode",
        "instruction",
        "interview_scope",
        "ips_on_demand",
        "is_final_prefix",
        "output_limits",
        "prescribing_scope",
        "previous_review_index",
        "previous_revision_unchanged",
        "question_recipients",
        "remaining_history_queries",
        "remaining_interactions",
        "remaining_note_revisions",
        "repeat_review",
        "required_response",
        "response_contract_version",
        "review_context_policy",
        "review_followup",
        "scenario_design",
        "schema_correction",
        "simulation_scope",
        "soa_note_template",
        "source_quote_required",
        "stage_of_visit",
        "version",
        "version_id",
        "work_continuation",
    }
)
# Pick lists and search indexes stand in for a hospital system's search box; using them is a look-up.
INTERFACE_KEYS = frozenset(
    {
        "available_chart_sections",
        "available_medication_names",
        "catalogue_lookup",
        "catalogue_page_feedback",
        "chart_search_receipts",
        "diagnosis_catalogue",
        "documentation_facts",
        "formulary_search",
        "medication_name_search_results",
        "medication_rationale_sources",
        "source_inventory",
    }
)
DIALOGUE_KEYS = frozenset({"conversation", "transcript", "question"})
PROSE_KEYS = frozenset(
    {
        "answered_requests",
        "clinical_addendum",
        "clinical_brief",
        "content",
        "handoff",
        "medication_name_advice",
        "note_draft",
        "pharmacist_return",
        "physician_initial_medication_names",
        "physician_initial_medications",
        "physician_initial_reason",
        "prescribing_clarifications",
        "previous_draft",
        "prior_signed_disposition",
        "prior_signed_medication_rationales",
        "prior_signed_reason",
        "returned_medication_names",
        "revision_request",
        "signed_disposition",
        "signed_medication_names",
        "signed_medication_rationales",
        "signed_physician_reason",
    }
)
# Prose keys that hold a note draft, with the action that shows it: the draft under review (finalize_note), the
# draft a rejection returned for rewriting (document), and the emergency-v1 draft in view at the disposition.
# Reading a draft is time in the note, which audit logs and the scribe trials count as documentation. The intake
# report and other prose are record review.
DRAFT_KEYS = frozenset(
    {("finalize_note", "content"), ("document", "previous_draft"), ("decide_ed_disposition", "note_draft")}
)
CHART_KEYS = frozenset(
    {
        "clinical_context",
        "consultation",
        "current_ed_medication_activity",
        "current_encounter_measurements",
        "demographics",
        "ed_results",
        "elicited_facts",
        "hospital_history",
        "opening_summary",
        "patient_memory",
        "prescribing_record",
        "primary_binding_confirmation",
        "recorded_problems",
        "triage_record",
        "unanswered_questions",
    }
)

# Fields inside a record that carry readable content, and fields that never do.
CONTENT_FIELDS = frozenset(
    {
        "assessment",
        "basis",
        "comment",
        "description",
        "display",
        "excerpt",
        "finding",
        "flag_raw",
        "label",
        "lab_comment_raw",
        "risk_flags",
        "statement",
        "unanswered_questions",
        "unresolved",
        "name",
        "plan",
        "prod_strength",
        "question",
        "reason",
        "record_label",
        "recorded_reasons",
        "summary",
        "text",
        "title",
        "unit",
        "unit_raw",
        "value",
        "value_raw",
    }
)
NUMERIC_FIELDS = frozenset({"value", "value_raw"})
METADATA_FIELDS = frozenset(
    {
        "action",
        "as_of_offset_hours",
        "available_at",
        "available_at_ms",
        "certainty",
        "code",
        "content_hash",
        "decision",
        "detail_section",
        "entry_count",
        "evidence_id",
        "expanded_record_count",
        "fact_id",
        "format",
        "id",
        "loinc",
        "next_offset",
        "offset",
        "page_size",
        "phase",
        "primary",
        "problem_id",
        "query",
        "query_section",
        "record_id",
        "record_ref",
        "scope",
        "section",
        "sequence",
        "shape_description",
        "source",
        "source_kind",
        "source_locator",
        "source_ref",
        "speaker_role",
        "status",
        "system",
        "template",
        "time",
        "time_origin",
        "topic",
        "total",
        "total_count",
        "unexpanded_count",
        "version",
        "view",
        "view_type",
        "event_offset_hours",
        "event_time_known",
        "history_offset_origin",
        "kind",
        "observed_at",
        "queried_after_sequence",
        "recorded_offset_hours",
        "source_operation",
        "source_section",
        "stage",
        "term",
        # Reading guidance that the chart view gives the model, not chart content.
        "access",
        "age_status",
        "attribution",
        "clinical_interpretation",
        "derived_time_rule",
        "origin",
        "instruction",
        "interpretation",
        "local_raw_verification",
        "meaning",
        "reading_guide",
        "record_defaults_apply_to",
        "time_basis",
        "time.basis",
    }
)
# Containers whose contents qualify a record's time rather than state a finding.
METADATA_CONTAINERS = frozenset({"time", "time_basis"})
# Lists of names under these suffixes are content: drug names, test names, report names.
NAME_LIST_SUFFIXES = ("names", "tests", "reports")
# Every field of a note's sections is content, whatever its heading.
CONTENT_CONTAINERS = frozenset({"sections"})

IDENTIFIER = re.compile(r"https?://\S+|\b[A-Za-z]{0,6}[-_]?[0-9a-f]{10,}\b")
WORD = re.compile(r"[A-Za-z0-9]+(?:['./\-][A-Za-z0-9]+)*")
KINDS = (
    "dialogue",
    "reading_prose",
    "reading_draft",
    "reading_chart",
    "reading_rows",
    "writing",
    "dictation",
    "editing",
    "pull",
    "lookup",
    "entry",
    "decision",
)
# A unit of a chart table record with at most this many words is a result row, read at a glance: a laboratory
# value, one vital sign, a medication line. A longer unit is a narrative finding or comment, such as an
# examination or ECG excerpt, and is read word by word.
RESULT_ROW_WORDS = 12
# Templates pull vital signs, examination findings and results from the chart into the Objective section
# (soap_visit.render_note and its OBJECTIVE headings; emergency-v1 notes use the same four NOTE_HEADINGS as text).
TEMPLATE_SECTIONS = frozenset({"Objective"})
# A chart table shows a record's fields in its own order: emergency.chart_review_pages sorts them and moves the
# fields that all rows share into common, so a laboratory row may read "mmol/L Lactate 2.1". A template pulls a
# result in clinical order whatever the order of the columns. The fields that hold each part, by preference
# (chart._OBS, handoff/ed_workup.py), are matched by the last part of a dotted field name.
CLINICAL_ORDER = (
    ("name", "display", "label", "test"),
    ("value_raw", "value", "numeric_value_raw"),
    ("unit_raw", "unit"),
    ("flag_raw", "flag"),
)
REFERENCE_RANGE = ("ref_range_lower", "ref_range_upper")
HEADINGS = {heading.casefold(): heading for heading in NOTE_HEADINGS}
START = ""  # pairs with the first word of a text; WORD never matches an empty string
# The ED audit-log categories, by the kinds of physician work they hold. Audit logs count all time in a note,
# reading a draft included, as documentation (Iscoe et al. 2024).
AUDIT_LOG = {
    "documentation": ("reading_draft", "writing", "editing", "pull"),
    "record_review": ("reading_chart", "reading_prose", "reading_rows", "lookup"),
    "order_entry": ("entry",),
}
AUDIT_LOG_MEDIAN_MINUTES = {"documentation": 3.72, "record_review": 1.05, "order_entry": 0.60}
AUDIT_LOG_SOURCE = "Iscoe et al. 2024, JAMA Netw Open 7(8):e2427389; attending EHR time per encounter"
# Documentation two ways, reported side by side: the audit-log category, which calibration uses, and the
# physician's whole documentation effort, which adds dictation and is never calibrated. A brief or addendum
# dictated to a tool is physician time that no audit log sees.
DOCUMENTATION_MEASURES = ("documentation", "documentation_with_dictation")


def count_words(text):
    return len(WORD.findall(IDENTIFIER.sub(" ", text)))


def _tokens(text):
    """The words count_words counts, casefolded."""
    return [word.casefold() for word in WORD.findall(IDENTIFIER.sub(" ", text))]


def bigrams(text):
    """Each word of a text paired with the word before it, the first word with the start marker."""
    words = _tokens(text)
    return set(zip([START, *words], words))  # noqa: B905


def new_words(text, *sources):
    """Words of a text whose pair with the word before it occurs in none of the sources, and all its words."""
    words = _tokens(text)
    return sum(not any(pair in source for source in sources) for pair in zip([START, *words], words)), len(words)  # noqa: B905


def copy_rule(kind, items, *sources, template=()):
    """New words and pulls of written items, given as (section, text) pairs.

    A word counts as typed only if it is new: its pair with the word before it occurs in no source text. Template
    pairs, from the chart the writer has seen, count only for items in TEMPLATE_SECTIONS. An item with at least half
    of its words not new was copied or pulled into place: one pull."""
    typed = pulls = 0
    for section, text in items:
        new, total = new_words(text, *sources, *((template,) if section in TEMPLATE_SECTIONS else ()))
        typed += new
        pulls += total > 0 and 2 * (total - new) >= total
    return Counter({kind: typed, "pull": pulls})


def _free_text(texts):
    """One item per line of free text."""
    return [(None, line) for text in texts if isinstance(text, str) for line in _lines(text)]


def _normal(text):
    return " ".join(text.split()).casefold()


def _readable(key, item, unknown, content=False):
    """The text a person reads in one field, or None. Unknown fields that hold prose are counted and
    reported, so that a new structure is never dropped silently."""
    if item is None or isinstance(item, bool):
        return None
    if isinstance(item, (int, float)):
        return str(item) if content or key in NUMERIC_FIELDS else None
    if not isinstance(item, str) or not item.strip():
        return None
    # Chart tables flatten nested fields with dots, e.g. time.recorded_offset_hours.
    last = (key or "").rsplit(".", 1)[-1]
    if key in METADATA_FIELDS or (
        last != key and (last in METADATA_FIELDS or key.split(".")[0] in METADATA_CONTAINERS)
    ):
        return None
    if content or key in CONTENT_FIELDS or last in CONTENT_FIELDS or (key or "").endswith(NAME_LIST_SUFFIXES):
        return item.strip()
    if not (" " in item.strip() and len(WORD.findall(item)) >= 2):
        return None
    unknown.add(key)
    return item.strip()


def _lines(text):
    return (line.strip() for line in text.splitlines() if line.strip())


def _all_text(value):
    """True when every leaf is a string: the shape of a note's sections, not of a chart's section index."""
    if isinstance(value, dict):
        return all(_all_text(item) for item in value.values())
    if isinstance(value, list):
        return all(_all_text(item) for item in value)
    return isinstance(value, str)


def text_units(value, unknown, key=None, content=False):
    """Readable units: one per line of free text, one per record of short fields."""
    return (text for text, _ in _units(value, unknown, key, content))


def cited_sections(value):
    """Both the submitted draft and the saved note carry the three typed sections."""
    sections = value.get("items", value)
    if isinstance(sections, dict) and all(
        isinstance(sections.get(s), dict) for s in ("Subjective", "Objective", "Assessment")
    ):
        return sections
    return None


def cited_item_texts(sections):
    for section, headings in sections.items():
        if section in ("Subjective", "Objective", "Assessment"):
            for heading, rows in headings.items():
                for row in rows:
                    yield section, note_fields.item_text("Assessment" if section == "Assessment" else heading, row)


def _units(value, unknown, key=None, content=False, table=False):
    """Readable units as (text, table) pairs; table is True for units of a chart table's records."""
    if isinstance(value, list):
        for item in value:
            if isinstance(item, (dict, list)):
                yield from _units(item, unknown, key, content, table)
            else:
                text = _readable(key, item, unknown, content)
                if text:
                    yield from ((line, table) for line in _lines(text))
    elif isinstance(value, dict):
        if (sections := cited_sections(value)) is not None:
            yield from ((text, table) for _, text in cited_item_texts(sections))
            return
        if key in METADATA_CONTAINERS and not content:
            return
        if "sections" in value and isinstance(value.get("text"), str):
            # An emergency-v2 note holds its sections and their rendering as text (soap_visit.render_note). It is
            # read, written or edited once, by its sections.
            value = {field: item for field, item in value.items() if field != "text"}
        if {"common", "columns", "rows"} <= set(value):
            # A chart table: one record per row, each with the fields the rows share.
            for record in table_records(value):
                yield from _units(record, unknown, key, content, True)
            return
        inner = content or (key in CONTENT_CONTAINERS and _all_text(value))
        row = []
        for field, item in value.items():
            if isinstance(item, (dict, list)):
                yield from _units(
                    item, unknown, field, inner or (field in CONTENT_CONTAINERS and _all_text(item)), table
                )
                continue
            text = _readable(field, item, unknown, inner)
            if text and "\n" in text:
                yield from ((line, table) for line in _lines(text))
            elif text:
                row.append(text)
        if row:
            yield " ".join(row), table
    else:
        text = _readable(key, value, unknown, content)
        if text:
            yield from ((line, table) for line in _lines(text))


def clinical_rows(value):
    """The text of each chart-table record in a value in clinical order: name, value, unit, flag and reference
    range, found by the table's field names. A record without a name or a value has none; its text in the table's
    order is the only one."""
    if isinstance(value, list):
        for item in value:
            yield from clinical_rows(item)
    elif isinstance(value, dict):
        if {"common", "columns", "rows"} <= set(value):
            for record in table_records(value):
                fields = {}
                for field, item in record.items():
                    if isinstance(item, (str, int, float)) and not isinstance(item, bool) and str(item).strip():
                        fields.setdefault(field.rsplit(".", 1)[-1], str(item).strip())
                parts = [next((fields[name] for name in names if name in fields), "") for names in CLINICAL_ORDER]
                if parts[0] and parts[1]:
                    parts.append("-".join(fields[name] for name in REFERENCE_RANGE if name in fields))
                    yield " ".join(part for part in parts if part)
            return
        for item in value.values():
            yield from clinical_rows(item)


def note_items(content):
    """A note's written items as (section, text) pairs: one per list entry or line. A note written as free text
    is split into sections at its heading lines."""
    if isinstance(content, str):
        content = {"text": content}
    if not isinstance(content, dict):
        return
    if (typed := cited_sections(content)) is not None:
        yield from cited_item_texts(typed)
        return
    sections = content.get("sections")
    if isinstance(sections, dict) and _all_text(sections):
        for section, value in sections.items():
            for text in text_units(value, set(), section, content=True):
                yield section, text
        content = {field: item for field, item in content.items() if field not in ("sections", "text")}
    section = None
    for text in text_units(content, set()):
        section = HEADINGS.get(text.split(":", 1)[0].strip("#* ").casefold(), section)
        yield section, text


def _words_of(units):
    return sum(count_words(unit) for unit in units)


def note_renderings(value):
    """The lines of every emergency-v2 note's rendered text in a value. Whoever reads or writes the note has seen
    them, so a later view of the same note as text alone is not new reading."""
    if isinstance(value, dict):
        if ("sections" in value or cited_sections(value) is not None) and isinstance(value.get("text"), str):
            yield from _lines(value["text"])
        for item in value.values():
            if isinstance(item, (dict, list)):
                yield from note_renderings(item)
    elif isinstance(value, list):
        for item in value:
            yield from note_renderings(item)


def revision(kind, draft, content, own, chart):
    """New words and pulls of a note written over a draft, or from scratch when the draft is None. Items left as
    they were cost nothing, and the draft is text to copy from."""
    before = list(note_items(draft))
    unchanged = Counter((section, _normal(text)) for section, text in before)
    sources = [text for _, text in before] + list(note_renderings(draft))
    revised = {pair for text in sources for pair in bigrams(text)}
    changed = []
    for section, text in note_items(content):
        key = (section, _normal(text))
        if unchanged[key]:
            unchanged[key] -= 1
        else:
            changed.append((section, text))
    return copy_rule(kind, changed, own, revised, template=chart)


def _field_texts(value, field):
    """Every string under a given field name, at any depth."""
    if isinstance(value, dict):
        for key, item in value.items():
            if key == field and isinstance(item, str):
                yield item
            else:
                yield from _field_texts(item, field)
    elif isinstance(value, list):
        for item in value:
            yield from _field_texts(item, field)


def _participants(transcript):
    phases = defaultdict(set)
    for row in transcript:
        phases[row.get("phase")].add(row.get("speaker_role"))
    return phases


def _dialogue(transcript):
    """Words and turns per dialogue phase. A turn is a run of one speaker's consecutive utterances."""
    phases = {}
    previous = {}
    for row in sorted(transcript, key=lambda r: r.get("sequence", 0)):
        phase = row.get("phase")
        item = phases.setdefault(phase, {"phase": phase, "words": 0, "turns": 0, "utterances": 0, "speakers": set()})
        item["words"] += count_words(row.get("text") or "")
        item["utterances"] += 1
        item["speakers"].add(row.get("speaker_role"))
        if previous.get(phase) != row.get("speaker_role"):
            item["turns"] += 1
        previous[phase] = row.get("speaker_role")
    return [{**item, "speakers": sorted(item["speakers"])} for item in phases.values()]


def workload(run):
    """Quantities of human and AI work in one run, action by action."""
    transcript = run.get("artifacts", {}).get("transcript") or []
    participants = _participants(transcript)
    known = defaultdict(set)
    # Word pairs that a role may copy rather than type: its own earlier responses (own), counted per response so
    # that a superseded attempt can be taken back (written), and the chart text it has seen (chart).
    own, written, chart, charted = defaultdict(Counter), {}, defaultdict(set), defaultdict(set)
    unknown_keys, unknown_fields = set(), set()
    excluded = Counter()
    actions = []
    last_prescribing, last_lookup, charged_lookups = {}, {}, defaultdict(set)
    for row in transcript:
        for role in participants.get(row.get("phase"), ()):
            known[role].add(_normal(row.get("text") or ""))
    for call in sorted(run.get("calls") or [], key=lambda c: c.get("sequence", 0)):
        role = call.get("role")
        if call.get("status") != "completed":
            excluded[call.get("status") or "unknown"] += 1
            continue
        observation = call.get("observation") or {}
        response = call.get("response")
        action = observation.get("action")
        entry = {"sequence": call.get("sequence"), "role": role, "phase": call.get("phase"), "action": action}
        if role in AI_ROLES:
            entry.update(kind="ai", waited=role in WAITED_AI_ROLES)
            actions.append(entry)
            continue
        if role not in HUMAN_ROLES:
            excluded["unknown_role"] += 1
            continue
        quantities = Counter()
        seen = known[role]
        lookup = observation.get("catalogue_lookup")
        if action in PRESCRIBING_ACTIONS and isinstance(lookup, dict) and role in last_prescribing:
            # A decision is one role's propose or sign phase. Its lookup lists every name looked up so far in
            # that decision, so a changed list is a new lookup, and the next decision starts a new list.
            decision = (role, call.get("phase"))
            marker = json.dumps(lookup, sort_keys=True, ensure_ascii=False)
            if last_lookup.get(decision) != marker:
                # The previous propose or sign call named drugs that had to be looked up: it was an
                # order-entry attempt, not a signature. Its entries become look-ups, and the disposition
                # reason is charged once, at the signature that follows.
                last_lookup[decision] = marker
                attempt = actions[last_prescribing[role]]
                if attempt["quantities"].get("entry"):
                    names = lookup.get("looked_up_names")
                    names = [n for n in names if isinstance(n, str)] if isinstance(names, list) else []
                    # An attempt is charged only the names that its own lookup added to the list.
                    charged = charged_lookups[decision]
                    fresh = [n for n in dict.fromkeys(names) if n not in charged]
                    charged.update(names)
                    attempt["quantities"].pop("writing", None)
                    attempt["quantities"].pop("pull", None)
                    # Its text is written once, at the call that follows, so it is no source to copy from.
                    own[role] -= written.pop(last_prescribing[role], Counter())
                    entries = attempt["quantities"].pop("entry")
                    attempt["quantities"]["lookup"] = attempt["quantities"].get("lookup", 0) + (len(fresh) or entries)
                    attempt["attempt"] = True
        for key, value in observation.items():
            if run.get("scenario_design") == DESIGN_V4 and key in ("evidence", "review_items", "review_context_policy"):
                # Alternate views of the delivered sources and draft. Preserve review counts for calibration.
                if key == "review_items":
                    entry["displayed_citations"] = sum(
                        len(row["cites"] if "cites" in row else row["evidence"]) for row in value
                    )
                continue
            if key in PROTOCOL_KEYS or key in INTERFACE_KEYS:
                continue
            if key in DIALOGUE_KEYS:
                rows = value if isinstance(value, list) else []
                for row in rows:
                    if not isinstance(row, dict):
                        continue
                    text = _normal(row.get("text") or "")
                    if role in participants.get(row.get("phase"), ()) or not text or text in seen:
                        continue
                    seen.add(text)
                    quantities["reading_prose"] += count_words(row.get("text") or "")
                continue
            if key not in PROSE_KEYS and key not in CHART_KEYS:
                unknown_keys.add(key)
            kind = (
                "reading_draft"
                if (action, key) in DRAFT_KEYS
                else "reading_prose"
                if key in PROSE_KEYS
                else "reading_chart"
            )
            if key in CHART_KEYS:
                for text in clinical_rows(value):
                    normal = _normal(text)
                    if normal not in charted[role]:
                        charted[role].add(normal)
                        chart[role].update(bigrams(text))
            # A classified key that holds plain text is content as a whole.
            for unit, table in _units(value, unknown_fields, key, content=isinstance(value, str)):
                normal = _normal(unit)
                if key in CHART_KEYS and normal not in charted[role]:
                    charted[role].add(normal)
                    chart[role].update(bigrams(unit))
                if normal and normal not in seen:
                    seen.add(normal)
                    words = count_words(unit)
                    if table and key in CHART_KEYS and 0 < words <= RESULT_ROW_WORDS:
                        quantities["reading_rows"] += 1
                    else:
                        quantities[kind] += words
            seen.update(_normal(line) for line in note_renderings(value))
        if role == "patient":
            # The patient's time is the dialogue; reading its own memory is not work.
            quantities.clear()
        elif isinstance(response, dict):
            quantities["decision"] += 1
            reply = response.get("action")
            if reply in LOOKUP_ACTIONS:
                queries = response.get("queries")
                quantities["lookup"] += len(queries) if isinstance(queries, list) and queries else 1
            elif action == "document" and isinstance(response.get("content"), dict):
                # A rewrite after a rejection is written over the returned draft.
                quantities.update(
                    revision("writing", observation.get("previous_draft"), response["content"], own[role], chart[role])
                )
            elif action == "finalize_note" and response.get("decision") == "revise":
                revised_content = response.get("content")
                if run.get("scenario_design") == DESIGN_V4 and "changes" in response:
                    entry["note_item_changes"] = len(response["changes"])
                    revised_content = v4_responses.reviewed_note(
                        observation, response["changes"], observation["recorded_problems"]
                    )
                quantities.update(
                    revision("editing", observation.get("content"), revised_content, own[role], chart[role])
                )
            elif action in DICTATION_ACTIONS:
                # Speaking again is not a copy: dictation counts every word.
                quantities["dictation"] += _words_of(text_units(response.get("content") or {}, set()))
            elif action == "record_diagnosis" and isinstance(response.get("diagnoses"), list):
                quantities["entry"] += len(response["diagnoses"])
                texts = [
                    response.get("assessment"),
                    response.get("plan"),
                    *_field_texts({k: v for k, v in response.items() if k != "diagnoses"}, "basis"),
                ]
                quantities.update(copy_rule("writing", _free_text(texts), own[role]))
            elif action in PRESCRIBING_ACTIONS and isinstance(response.get("medications"), list):
                # Per-drug rationales are a study construct that no hospital record keeps; only the
                # disposition reason reaches the locked note.
                quantities["entry"] += len(response["medications"])
                disposition = response.get("disposition")
                if isinstance(disposition, dict) and isinstance(disposition.get("reason"), str):
                    quantities.update(copy_rule("writing", _free_text([disposition["reason"]]), own[role]))
            elif role == "pharmacist" and isinstance(response.get("reason"), str):
                quantities.update(copy_rule("writing", _free_text([response["reason"]]), own[role]))
        if isinstance(response, (dict, list)):
            units = (*text_units(response, set()), *note_renderings(response))
            seen.update(_normal(u) for u in units)
            pairs = Counter({pair for unit in units for pair in bigrams(unit)})
            own[role] += pairs
            if action in PRESCRIBING_ACTIONS:
                written[len(actions)] = pairs
        entry.update(kind="human", quantities={name: amount for name, amount in quantities.items() if amount})
        if action in PRESCRIBING_ACTIONS and role != "patient":
            last_prescribing[role] = len(actions)
        actions.append(entry)
    return {
        "run_id": run.get("run_id"),
        "case_id": run.get("case_id"),
        "group": run.get("group"),
        "config_id": run.get("config_id"),
        "scenario_design": run.get("scenario_design"),
        "status": run.get("status"),
        "prescribing_diagnosis": run.get("prescribing_diagnosis"),
        "workflow": workflow_of(run),
        "dialogue": _dialogue(transcript),
        "actions": actions,
        "excluded_calls": dict(excluded),
        "unclassified": {"keys": sorted(unknown_keys), "fields": sorted(unknown_fields)},
        "default_timing": default_timing(run),
    }


def workflow_of(run):
    conditions = run.get("conditions") or {}
    try:
        return tuple(conditions[task]["workflow"] for task in WORKFLOWS)
    except (KeyError, TypeError):
        return None


def default_timing(run):
    """Seconds charged by the emergency-v1 constants (clinical.DEFAULT_TIMING), by role."""
    totals = Counter()
    for activity in run.get("activities") or []:
        totals[activity["role"]] += activity["active_seconds"]
    return dict(totals)


DEFAULT_PARAMETERS = CONFIG_DIR / "timing_parameters.json"


def load_parameters(path):
    data = json.loads(Path(path).read_bytes())
    params = data["parameters"]
    # Earlier parameter files predate the row and pull quantities in v1.2.
    if any(name not in params for name in ("result_row_seconds", "template_pull_seconds")):
        defaults = json.loads(DEFAULT_PARAMETERS.read_bytes())["parameters"]
        for name in ("result_row_seconds", "template_pull_seconds"):
            params.setdefault(name, defaults[name])
    for name, spec in params.items():
        if not spec["low"] <= spec["value"] <= spec["high"]:
            raise ValueError(f"{name}: value outside its range")
    return data


def central(parameters):
    return {name: spec["value"] for name, spec in parameters["parameters"].items()}


def draw(parameters, rng):
    return {
        name: rng.triangular(spec["low"], spec["high"], spec["value"])
        for name, spec in parameters["parameters"].items()
    }


def seconds_of(kind, amount, p):
    """Seconds for one quantity of human work."""
    return {
        "reading_prose": amount * 60 / p["prose_reading_words_per_minute"],
        "reading_draft": amount * 60 / p["prose_reading_words_per_minute"],
        "reading_chart": amount * 60 / p["chart_reading_words_per_minute"],
        "reading_rows": amount * p["result_row_seconds"],
        "writing": amount * 60 / p["writing_words_per_minute"],
        "editing": amount * 60 / p["writing_words_per_minute"],
        "pull": amount * p["template_pull_seconds"],
        "dictation": amount * 60 / p["monologue_words_per_minute"],
        "lookup": amount * p["lookup_seconds"],
        "entry": amount * p["entry_seconds"],
        "decision": amount * p["decision_seconds"],
    }[kind]


def price(load, p, *, timeline=False):
    """Seconds per actor and per kind of work. Actions follow call order; each dialogue phase is placed
    before the first call made in that phase. Elapsed time assumes no overlap within the encounter."""
    physician, pharmacist = Counter(), Counter()
    patient = 0.0
    waiting = 0.0
    entries = []
    dialogue = {item["phase"]: item for item in load["dialogue"]}
    placed = set()
    clock = 0.0

    def add(entry, seconds):
        nonlocal clock
        if timeline:
            entries.append({**entry, "start": round(clock, 2), "end": round(clock + seconds, 2)})
        clock += seconds

    def place_dialogue(phase):
        nonlocal patient
        item = dialogue.get(phase)
        if item is None or phase in placed:
            return
        placed.add(phase)
        seconds = item["words"] * p["dialogue_seconds_per_word"] + item["turns"] * p["dialogue_seconds_per_turn"]
        if "doctor" in item["speakers"]:
            physician["dialogue"] += seconds
        if "patient" in item["speakers"]:
            patient += seconds
        add(
            {
                "kind": "dialogue",
                "phase": phase,
                "actors": [r for r in item["speakers"] if r in HUMAN_ROLES],
                "words": item["words"],
                "turns": item["turns"],
            },
            seconds,
        )

    for action in load["actions"]:
        place_dialogue(action["phase"])
        if action["kind"] == "ai":
            seconds = p["ai_latency_seconds"]
            if action["waited"]:
                waiting += seconds
            add(
                {
                    "kind": "ai",
                    "role": action["role"],
                    "action": action["action"],
                    "sequence": action["sequence"],
                    "physician_waits": action["waited"],
                },
                seconds,
            )
            continue
        if action["role"] == "patient":
            continue
        target = physician if action["role"] == "doctor" else pharmacist
        seconds = 0.0
        for kind, amount in action["quantities"].items():
            spent = seconds_of(kind, amount, p)
            target[kind] += spent
            seconds += spent
        add(
            {
                "kind": "human",
                "role": action["role"],
                "action": action["action"],
                "sequence": action["sequence"],
                "quantities": action["quantities"],
                **{key: action[key] for key in ("note_item_changes", "displayed_citations") if key in action},
            },
            seconds,
        )
    for phase in dialogue:
        place_dialogue(phase)
    audit = {category: sum(physician[kind] for kind in kinds) for category, kinds in AUDIT_LOG.items()}
    result = {
        "physician_active_seconds": sum(physician.values()),
        "physician_seconds_by_kind": {kind: physician.get(kind, 0.0) for kind in KINDS},
        "physician_waiting_ai_seconds": waiting,
        "patient_seconds": patient,
        "pharmacist_seconds": sum(pharmacist.values()),
        "elapsed_seconds": clock,
        "audit_log_proxy_seconds": audit,
        "documentation_with_dictation_seconds": audit["documentation"] + physician["dictation"],
    }
    if timeline:
        result["timeline"] = entries
    return result


def quantities(load):
    totals = Counter()
    for action in load["actions"]:
        if action["kind"] == "human" and action["role"] == "doctor":
            totals.update(action["quantities"])
    return {
        **{kind: totals.get(kind, 0) for kind in KINDS if kind != "dialogue"},
        "dialogue_words": sum(d["words"] for d in load["dialogue"] if "doctor" in d["speakers"]),
        "dialogue_turns": sum(d["turns"] for d in load["dialogue"] if "doctor" in d["speakers"]),
        "ai_calls": sum(a["kind"] == "ai" for a in load["actions"]),
    }


def summarize(load, parameters):
    p = central(parameters)
    priced = price(load, p, timeline=True)
    return {
        key: load[key]
        for key in (
            "run_id",
            "case_id",
            "group",
            "config_id",
            "scenario_design",
            "status",
            "prescribing_diagnosis",
            "excluded_calls",
            "unclassified",
            "default_timing",
        )
    } | {
        "workflow": list(load["workflow"]) if load["workflow"] else None,
        "timing_source": TIMING_SOURCE,
        "reconstruction": VERSION,
        "physician_quantities": quantities(load),
        **priced,
    }


def _quantile(values, q):
    values = sorted(values)
    return values[min(len(values) - 1, max(0, round(q * (len(values) - 1))))]


def _contrast_rates(p):
    rates = {kind: seconds_of(kind, 1, p) for kind in KINDS if kind != "dialogue"}
    return {**rates, "dialogue_words": p["dialogue_seconds_per_word"], "dialogue_turns": p["dialogue_seconds_per_turn"]}


def _contrast_seconds(amounts, rates):
    """Price a mean within-case difference in physician quantities under one shared draw."""
    spent = {kind: value * rates[kind] for kind, value in amounts.items()}
    documentation = sum(spent[kind] for kind in AUDIT_LOG["documentation"])
    return sum(spent.values()), documentation, documentation + spent["dictation"]


def _spread(difference, draws):
    """A contrast's central difference, its 95% interval over the draws and the share of draws with its sign."""
    sign = (difference > 0) - (difference < 0)
    return {
        "reconstructed_seconds": round(difference, 2),
        "interval_95": [round(_quantile(draws, 0.025), 2), round(_quantile(draws, 0.975), 2)] if draws else None,
        "share_of_draws_with_same_sign": round(sum(((x > 0) - (x < 0)) == sign for x in draws) / len(draws), 3)
        if draws
        else None,
    }


def contrasts(loads, parameters, *, draws=1000, seed=0):
    """Within-case factor contrasts of physician active time, under the constants and the reconstruction, and
    beside them of both documentation measures, under the reconstruction.

    A contrast compares two levels of one factor among runs of the same case, design and setting that
    share the other two factors. Cases weigh equally. Each draw takes one parameter set for every run.
    When every disease group holds at least two contributing cases, each draw also resamples cases within
    groups, as the study's stratified bootstrap does; otherwise the interval covers parameters only. All
    measures of a contrast share the parameter draws and the resampled cases."""
    groups = defaultdict(dict)
    strata = {}
    for load in loads:
        if load["status"] == "completed" and load["workflow"]:
            key = (load["case_id"], load["scenario_design"], load["prescribing_diagnosis"])
            groups[key][load["workflow"]] = load
            strata[key] = load.get("group")
    rng = random.Random(seed)
    rates = [_contrast_rates(central(parameters))] + [_contrast_rates(draw(parameters, rng)) for _ in range(draws)]
    case_keys = sorted(groups, key=str)
    amounts = {key: {wf: quantities(load) for wf, load in groups[key].items()} for key in case_keys}
    default = {
        key: {wf: load["default_timing"].get("doctor", 0.0) for wf, load in groups[key].items()} for key in case_keys
    }
    tasks = list(WORKFLOWS)
    results = []
    for index, task in enumerate(tasks):
        levels = WORKFLOWS[task]
        for a in range(len(levels)):
            for b in range(a + 1, len(levels)):
                per_case = {}
                for key in case_keys:
                    runs = groups[key]
                    pairs = []
                    for wf in runs:
                        if wf[index] != levels[a]:
                            continue
                        other = wf[:index] + (levels[b],) + wf[index + 1 :]
                        if other in runs:
                            pairs.append((wf, other))
                    if pairs:
                        per_case[key] = pairs
                if not per_case:
                    continue
                cases = sorted(per_case, key=str)

                def case_diff(key, values):
                    return statistics.fmean(values[key][o] - values[key][w] for w, o in per_case[key])  # noqa: B023

                # Seconds are linear in quantities for a fixed draw. Pair the quantities once, then
                # average within cases before pricing. This avoids replaying 2,700 traces for every draw.
                deltas = {
                    key: {
                        kind: statistics.fmean(amounts[key][o][kind] - amounts[key][w][kind] for w, o in per_case[key])
                        for kind in rates[0]
                    }
                    for key in cases
                }

                def mean_quantities(sample):
                    return {kind: statistics.fmean(deltas[k][kind] for k in sample) for kind in rates[0]}  # noqa: B023

                default_diff = statistics.fmean(case_diff(k, default) for k in cases)
                central_quantities = mean_quantities(cases)
                central_diffs = _contrast_seconds(central_quantities, rates[0])
                by_stratum = defaultdict(list)
                for k in cases:
                    by_stratum[strata[k]].append(k)
                resample = all(len(members) >= 2 for members in by_stratum.values())
                diffs = []
                for rate in rates[1:]:
                    sampled = central_quantities
                    if resample:
                        sampled = mean_quantities(
                            [rng.choice(members) for members in by_stratum.values() for _ in members]
                        )
                    diffs.append(_contrast_seconds(sampled, rate))
                spreads = [_spread(central, [x[m] for x in diffs]) for m, central in enumerate(central_diffs)]
                sign = (central_diffs[0] > 0) - (central_diffs[0] < 0)
                default_sign = (default_diff > 0) - (default_diff < 0)
                results.append(
                    {
                        "factor": task,
                        "from": levels[a],
                        "to": levels[b],
                        "cases": len(cases),
                        "pairs": sum(len(v) for v in per_case.values()),
                        "default_timing_seconds": round(default_diff, 2),
                        **spreads[0],
                        "sign_agrees_with_default_timing": sign == default_sign,
                        "uncertainty": "parameters_and_cases_within_groups" if resample else "parameters_only",
                        "documentation_measures": dict(zip(DOCUMENTATION_MEASURES, spreads[1:])),  # noqa: B905
                    }
                )
    return {"draws": draws, "seed": seed, "contrasts": results}


def _baseline(runs):
    """The completed runs, loads or summaries, of the unassisted workflow A1-B1-C1."""
    return [r for r in runs if r["workflow"] and set(r["workflow"]) <= BASELINES and r["status"] == "completed"]


def baseline_calibration(summaries):
    """Reconstructed audit-log categories for the unassisted workflow, beside the ED audit-log medians, and
    documentation with dictation, which has no audit-log counterpart."""
    baseline = _baseline(summaries)
    if not baseline:
        return None
    return {
        "runs": len(baseline),
        "reconstructed_median_minutes": {
            key: round(statistics.median(s["audit_log_proxy_seconds"][key] for s in baseline) / 60, 2)
            for key in AUDIT_LOG
        },
        "documentation_with_dictation_median_minutes": round(
            statistics.median(s["documentation_with_dictation_seconds"] for s in baseline) / 60, 2
        ),
        "audit_log_median_minutes": dict(AUDIT_LOG_MEDIAN_MINUTES),
        "audit_log_source": AUDIT_LOG_SOURCE,
    }


def _bisect(f, low, high, target):
    """The x in [low, high] where the monotonic f(x) meets target, and False; when target lies beyond f's values
    there, the bound nearer to it, and True."""
    at_low, at_high = f(low) - target, f(high) - target
    if at_low == 0 or at_high == 0 or (at_low > 0) == (at_high > 0):
        return (low, at_low != 0) if abs(at_low) <= abs(at_high) else (high, at_high != 0)
    for _ in range(200):
        middle = (low + high) / 2
        if middle in (low, high):
            break
        difference = f(middle) - target
        if difference == 0:
            return middle, False
        if (difference > 0) == (at_low > 0):
            low, at_low = middle, difference
        else:
            high = middle
    return (low + high) / 2, False


def calibrate(loads, parameters, targets=AUDIT_LOG_MEDIAN_MINUTES):
    """Fit the calibration parameters on the unassisted workflow (A1-B1-C1) to the ED audit-log medians.

    Each category depends on its own parameters and is monotonic in them, so each is fitted alone, by bisection
    within the parameter ranges: the writing rate to documentation, with drafts read at the prose reading rate; one
    factor k to record review, which multiplies the chart reading rate and divides the seconds per result row; the
    seconds per entry to order entry. A fit that cannot meet its target within the ranges stops at the nearer bound
    and is marked clipped."""
    baseline = [quantities(load) for load in _baseline(loads)]
    if not baseline:
        return None
    specs, p = parameters["parameters"], central(parameters)

    def minutes(category, values):
        return (
            statistics.median(
                sum(seconds_of(kind, totals[kind], values) for kind in AUDIT_LOG[category]) for totals in baseline
            )
            / 60
        )

    def span(name):
        return specs[name]["low"], specs[name]["high"]

    values, fitted = dict(p), {}

    def fit(category, scaled, low, high):
        x, clipped = _bisect(lambda x: minutes(category, {**p, **scaled(x)}), low, high, targets[category])
        for name, value in scaled(x).items():
            values[name] = min(max(float(f"{value:.6g}"), specs[name]["low"]), specs[name]["high"])
            fitted[name] = {"value": values[name], "clipped": clipped, "category": category}
        return float(f"{x:.6g}")

    fit("documentation", lambda x: {"writing_words_per_minute": x}, *span("writing_words_per_minute"))
    chart, row = p["chart_reading_words_per_minute"], p["result_row_seconds"]
    (chart_low, chart_high), (row_low, row_high) = span("chart_reading_words_per_minute"), span("result_row_seconds")
    factor = fit(
        "record_review",
        lambda k: {"chart_reading_words_per_minute": chart * k, "result_row_seconds": row / k},
        max(chart_low / chart, row / row_high),
        min(chart_high / chart, row / row_low),
    )
    fit("order_entry", lambda x: {"entry_seconds": x}, *span("entry_seconds"))
    return {
        "runs": len(baseline),
        "fitted": fitted,
        "record_review_factor": factor,
        "median_minutes": {category: round(minutes(category, values), 4) for category in AUDIT_LOG},
        "target_minutes": {category: targets[category] for category in AUDIT_LOG},
        "target_source": AUDIT_LOG_SOURCE,
    }


def fitted_parameters(parameters, calibration):
    """The parameter file with the fitted values, each within its range, and a record of the fit."""
    data = json.loads(json.dumps(parameters))
    for name, fit in calibration["fitted"].items():
        data["parameters"][name].update(value=fit["value"], status="calibrated")
    data["calibration"] = {"reconstruction": VERSION, **calibration}
    return data


def run_files(paths):
    for path in map(Path, paths):
        if path.is_dir():
            yield from sorted({*path.rglob("run.json"), *path.rglob("*.run.json")})
        else:
            yield path


def main(argv=None):
    parser = argparse.ArgumentParser(description=cast(str, __doc__).split("\n\n")[0])
    parser.add_argument(
        "runs", nargs="+", help="run.json files or folders, or terminal batch directories with --final-batches"
    )
    parser.add_argument("--partition-plan", type=Path, help="Frozen native plan for cross-endpoint final batches")
    parser.add_argument(
        "--final-batches",
        action="store_true",
        help="follow recovery plans from the last closed batch of each completed part",
    )
    parser.add_argument("--parameters", default=DEFAULT_PARAMETERS)
    parser.add_argument("--draws", type=int, default=1000)
    parser.add_argument("--seed", type=int, default=0)
    parser.add_argument(
        "--output",
        type=Path,
        help="write timelines and contrasts with the supplied parameters, or the newly fitted values with --calibrate",
    )
    parser.add_argument(
        "--calibrate",
        type=Path,
        metavar="FITTED",
        help="fit the calibration parameters on the A1-B1-C1 runs and write them as a parameter file",
    )
    args = parser.parse_args(argv)
    if args.output is None and args.calibrate is None:
        parser.error("give --output, --calibrate or both")
    parameters = load_parameters(args.parameters)
    if args.calibrate and args.output and args.calibrate.resolve() == args.output.resolve():
        parser.error("--calibrate and --output need distinct files")
    if args.partition_plan and not args.final_batches:
        parser.error("--partition-plan requires --final-batches")
    if args.final_batches:
        from twinhospital.handoff.timeline_inputs import final_runs
        from twinhospital.linked.native_partition import NativePartitionPlan

        coverage = Counter()
        plan = NativePartitionPlan(args.partition_plan) if args.partition_plan else None
        runs = final_runs(args.runs, coverage, plan)
    else:
        runs = (json.loads(path.read_bytes()) for path in run_files(args.runs))
    loads, seen = [], set()
    for run in runs:
        if run.get("run_id") in seen:
            continue
        seen.add(run.get("run_id"))
        loads.append(workload(run))
    calibration = None
    if args.calibrate:
        calibration = calibrate(loads, parameters)
        if calibration is None:
            parser.error("no completed A1-B1-C1 run to calibrate on")
        parameters = fitted_parameters(parameters, calibration)
        args.calibrate.write_text(json.dumps(parameters, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        print(json.dumps({"calibration": calibration}, indent=1))
        if args.output is None:
            return calibration
    summaries = [summarize(load, parameters) for load in loads]
    result = {
        "reconstruction": VERSION,
        "parameters": parameters,
        "runs": summaries,
        "baseline_calibration": baseline_calibration(summaries),
        **contrasts(loads, parameters, draws=args.draws, seed=args.seed),
    }
    if calibration:
        result["calibration"] = calibration
    if args.final_batches:
        # The final-batches branch creates the coverage counter.
        result["final_batch_coverage"] = dict(coverage)  # pyright: ignore[reportPossiblyUnboundVariable]
    cast(Path, args.output).write_text(json.dumps(result, ensure_ascii=False, indent=1) + "\n", encoding="utf-8")
    unclassified = sorted({k for s in summaries for k in s["unclassified"]["keys"]})
    print(
        json.dumps(
            {"runs": len(summaries), "contrasts": len(result["contrasts"]), "unclassified_keys": unclassified}, indent=1
        )
    )
    return result


if __name__ == "__main__":
    main()
