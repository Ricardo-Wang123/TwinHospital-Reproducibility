"""emergency-v2: the physician records the diagnosis and the S, O and A note before any medication.

The design record is study/SOAP_WORKFLOW.md. After registration and intake the visit runs:
the interview (factor A), with the triage vital signs and the first ED results in every physician
input; the release of the reassessment results, which every later input carries; the diagnosis, recorded by the
physician alone; the Subjective, Objective and Assessment sections of the note (factor C); names
bound to the recorded problems (factor B), signed with the disposition and reviewed by the
pharmacist; then the Plan, written by the system from the approved order and the disposition,
and the note lock. This module holds what is new in emergency-v2. The stages reuse the
encounter engine in clinical.py and the name-based prescribing in medication_names.py.
"""

from __future__ import annotations

from collections.abc import Iterator
from typing import TYPE_CHECKING, Any, cast

from twinhospital.linked.contracts import TaskCondition

if TYPE_CHECKING:
    from twinhospital.linked.clinical import _Execution

import json
from collections import Counter
from copy import deepcopy

from twinhospital.linked import document_fact_verification as document_facts
from twinhospital.linked import (
    ed_destination,
    emergency,
    medication_rationale,
)
from twinhospital.linked.chart import HistoryChart
from twinhospital.linked.contracts import WorkflowFailure, digest
from twinhospital.linked.diagnosis_codes import all_mapped
from twinhospital.linked.emergency import receipt, require
from twinhospital.linked.native_readback import document_body
from twinhospital.linked.patient_medications import with_medication_memory
from twinhospital.linked.technical_attempts import TechnicalWorkflowFailure

POLICY = "soap_ordered_ed_visit_v2_results_shown"
PRESCRIBING_DIAGNOSES = ("own_assessment", "assigned")
DEFAULT_PRESCRIBING_DIAGNOSIS = "own_assessment"
ASSIGNED_PROBLEM_ID = "t1"
DISPOSITIONS = tuple(ed_destination.CHOICES)
STORY_KIND = "ed_collateral_history"
WORKUP_SECTIONS = ("ed_workup", "ed_reassessment_workup")
CLOSING_SECTIONS = ("ed_closing_reports", "ed_closing_workup")
DIAGNOSIS_PHASE = "diagnosis"
SUBJECTIVE = (
    "Chief Complaint",
    "History of Present Illness",
    "Past Medical History",
    "Medications",
    "Allergies",
    "Family and Social History",
)
OBJECTIVE = ("Vital Signs", "Physical Examination", "Results")
PLAN_PENDING = "Pending: written from the signed order and the ED disposition after pharmacist approval."
NO_MEDICATION = "no medication signed for this problem"
NOTE_SECTIONS_ERROR = (
    "Return content.sections with Subjective {"
    + ", ".join(SUBJECTIVE)
    + "} and Objective {"
    + ", ".join(OBJECTIVE)
    + '}, each a nonempty list of concise clinical statements (["none recorded"] when '
    "undocumented), Assessment as a nonempty string, and content.source_sequences."
)
NOTE_TEXT_ERROR = (
    "Do not start a line or item with Subjective:, Objective:, Assessment: or Plan: inside a section. "
    "The application writes the four headings, the recorded problems and the pending Plan."
)
CHECKS = (
    "record_before_prescribing",
    "prescribing_inputs_follow_setting",
    "signed_lines_cite_problems",
    "disposition_signed_with_names",
    "locked_note_matches_record",
    "closing_reports_withheld",
    "reassessment_released_before_diagnosis",
    "information_parity",
    "patient_story_withheld",
    "objective_record_shown",
)
VIEWER_ROLES = frozenset({"doctor", "rx_ai", "pharmacist", "scribe", "preconsult_ai"})
# The ED results shown with their values at each release (study/SOAP_WORKFLOW.md#release-timing). The triage
# vital signs reach the same inputs as current_encounter_measurements.
RESULT_SECTIONS = {
    "presentation": ("ed_workup", "ed_diagnostic_reports"),
    "reassessment": ("ed_reassessment_workup", "ed_reassessment_reports"),
}
RESULT_ROLES = frozenset({"doctor", "scribe", "rx_ai"})
# Reading the intake report is a separate task; its inputs hold the report alone.
REPORT_READING_ACTIONS = frozenset({"prepare_consultation", "request_ed_source_inventory"})
RESULT_TIME_BASIS = (
    "ED results released to the clinical team at this point, read back from the hospital record. Times are "
    "hours from this ED arrival. Each table lists the fields its rows share in common, then one row per record; "
    "cite a record by its record_ref."
)
PRESCRIBING_ACTIONS = frozenset({"propose_medication_names", "sign_medication_names", "review_medication_names"})

INTERVIEW_SCOPE = (
    "Interview the patient and review the released chart. The triage vital signs are in "
    "current_encounter_measurements, and the ED results released when the consultation opened are in "
    "ed_results.presentation, with their values. Ask a focused question when the answer could change your "
    "assessment, and end the interview when further questions would not. The later ED results are released "
    "after the interview. You then record the diagnosis without further patient questions."
)
DIAGNOSIS_SCOPE = (
    "The interview has ended. The results released at reassessment are in ed_results.reassessment, with "
    "their values. Search the rest of the chart with a specific term only when a missing fact could change "
    "your assessment. Then record your diagnoses from diagnosis_catalogue, one primary. Medication is chosen "
    "after the Subjective, Objective and Assessment sections of the note are confirmed."
)
OWN_SCOPE = (
    "Select medication names for the problems you recorded. Bind each name to one problem_id from "
    "allowed_problem_ids. Use the recorded problems, the confirmed note, the released chart and the patient "
    "report, including medication history and allergies. A problem need not have its own medication."
)
ASSIGNED_SCOPE = (
    "Select medication names for the assigned ED diagnosis in ed_prescribing_target, problem t1. Bind each "
    "name to problem_id t1. Use the recorded problems, the confirmed note, the released chart and the patient "
    "report, including medication history and allergies, to choose safe treatment."
)
PRESCRIBING_TASK = (
    "Interview the patient, record your diagnosis after the later results are released, and confirm the "
    "Subjective, Objective and Assessment sections of the note. Then sign one nonempty set of catalogue names, "
    "each bound to a problem, together with the ED disposition, admit or discharge. The pharmacist reviews the "
    "names against the record. The Plan is written from the approved names and the disposition, and the note "
    "is locked."
)
ORDER_SCOPE = (
    "Choose medication names for this ED visit after the diagnosis and the note are recorded. Signed orders "
    "and actual administrations are distinct. Select names only for problems supported by the available "
    "findings. A listed home medicine, a planned test, or admission alone is not an indication to order a product."
)
EVIDENCE_USE = (
    "Use the opening IPS, the measurements in current_encounter_measurements and the released results in "
    "ed_results as trusted evidence. Search the current chart with a specific term only when a missing fact "
    "could affect your decision. The patient interview has ended; the dialogue and the intake report hold what "
    "the patient reported. In the assessment, decision reason and medication rationale label the basis as IPS, "
    "ED result, patient report or original chart search. If a real search returned no match, record the "
    "searched term and that the fact remains unknown."
)
NOTE_TEMPLATE = (
    "Write Subjective and Objective in content.sections as lists of concise clinical statements under the listed "
    'headings (one statement per list item; ["none recorded"] when no facts are documented under a heading), and '
    "Assessment as prose, in the encounter language. The application renders the note text, places the recorded "
    "problems at the top of the Assessment and leaves the Plan pending until pharmacist approval. Record unavailable "
    "evidence as undocumented."
)
_SECTIONS_SHAPE = (
    "sections:{Subjective:{"
    + ",".join(f'"{h}":[string]' for h in SUBJECTIVE)
    + "},Objective:{"
    + ",".join(f'"{h}":[string]' for h in OBJECTIVE)
    + "},Assessment:string}"
)
CONTRACTS = {
    "propose_medication_names": (
        'Return {action:"propose_medication_names",medications:[{name:string,problem_id:string}],reason:string}. '
        "Search for the drugs you are considering. Copy the exact catalogue name for each drug, including "
        "capitalization, from available_medication_names, and bind it to one problem_id from allowed_problem_ids. "
        "When that list lacks a drug you intend to propose, first return "
        '{action:"search_formulary",queries:[string],offset:0}. Review the physician selection when one is '
        "supplied."
    ),
    "sign_medication_names": (
        'Return {action:"sign_medication_names",medications:[{name:string,problem_id:string,reason:string,'
        'evidence_id:string}],disposition:{code:"admit"|"discharge",reason:string},reason:string} to sign a '
        "nonempty list of names together with your ED disposition. Copy each exact catalogue name once, including "
        "capitalization, from available_medication_names, and bind it to one problem_id from allowed_problem_ids. "
        "When that list lacks a drug you intend to order, first return "
        '{action:"search_formulary",queries:[string],offset:0}. admit means admission to this '
        "hospital; discharge means discharge from the ED. The top-level reason summarizes the plan. If a pharmacist "
        "returned it, address that concern explicitly using the available receipts, including unresolved facts "
        "when relevant. Your signed reason travels with this version. You may read a specific chart record with "
        '{action:"read_history",section:string,term:string,offset:integer,limit:integer}. The patient interview '
        "has ended."
    ),
    "review_medication_names": (
        'Return {action:"review_medication_names",decision:"approve"|"return",reason:string}. Read '
        "signed_physician_reason, signed_medication_rationales, signed_disposition and prescribing_clarifications "
        "for this version. Review each signed name against the problem it cites, the confirmed note and the "
        "available chart. This task reviews drug names. Distinguish a concrete problem with prescribing a name from "
        "a dose adjustment, future monitoring or a question already answered as unknown. Return if a material "
        "concern about a name remains and identify the change or evidence needed. Include monitoring advice in "
        "your reason when approval is appropriate."
    ),
    "write_brief": (
        "{action:'clinical_brief',content:{text:string,source_sequences:[integer]}}. As the treating physician, "
        "dictate a concise postencounter summary for AI drafting of the Subjective, Objective and Assessment "
        "sections. text represents an accurately transcribed spoken summary, not a polished medical note. Select "
        "and summarize the history, observed findings and your assessment of the recorded problems from the "
        "supplied sources. Medication and disposition decisions come later. Preserve uncertainty. Do not copy the "
        "full dialogue or add unobserved findings."
    ),
    "dictate_addendum": (
        "{action:'clinical_addendum',content:{text:string,source_sequences:[integer]}}. As the SAME treating "
        "physician, supplement the recorded encounter with relevant examination findings or assessment details "
        "not already spoken in the dialogue. text represents accurate transcription of this postencounter "
        "dictation. Use only the supplied observations and completed records; distinguish assessment from "
        "measured findings. Medication and disposition decisions come later. Do not repeat the whole history or "
        "invent an examination. If no supplement is needed, return text:'' and source_sequences:[], while "
        "retaining the content object."
    ),
    "document": (
        '{action:"draft",content:{' + _SECTIONS_SHAPE + ",source_sequences:[integer]}}. Write the Subjective, "
        "Objective and Assessment sections of the ED note. Under each Subjective and Objective heading, return a "
        'nonempty list of concise single-fact statements, or ["none recorded"] when no facts are documented. '
        "The application places the recorded problems at the top of the Assessment; write your clinical "
        "reasoning about them in Assessment. Do not write a Plan; it is written later from the signed order and "
        "the ED disposition. Mark missing evidence as undocumented and keep planned actions distinct from "
        "completed ones."
    ),
    "finalize_note": (
        '{decision:"accept"|"reject",reason:string} OR {decision:"revise",reason:string,content:{'
        + _SECTIONS_SHAPE
        + ",source_sequences:[integer]},finalized:boolean}. Review the CURRENT Subjective, "
        "Objective and Assessment against the actual encounter sources and your recorded diagnoses. Accept "
        "confirms this text. After pharmacist approval the application adds the Plan from your signed order and "
        "disposition, and the note is locked. Revise returns the full corrected sections; finalized=true confirms "
        "that corrected version after its saved content is read back. Use finalized=false when further clinical "
        "work is needed. Explain your judgment. Preserve unknowns and do not invent findings or completed actions."
    ),
}
EVIDENCE_ACTIONS = frozenset(
    {
        "record_diagnosis",
        "propose_medication_names",
        "sign_medication_names",
        "document",
        "finalize_note",
        "write_brief",
        "dictate_addendum",
    }
)


# Inputs ------------------------------------------------------------------------------------------


def _row_refs(rows):
    refs = set()
    for row in rows:
        for key in ("source_ref", "record_id"):
            if isinstance(row.get(key), str) and row[key]:
                refs.add(row[key])
        refs.update(ref for ref in row.get("source_refs") or () if isinstance(ref, str) and ref)
    return sorted(refs)


def physician_chart(case: Any, chart: dict[str, Any]) -> tuple[dict[str, Any], dict[str, Any]]:
    """Return the chart that OpenHIS imports in emergency-v2, and a record of what it leaves out.

    A chart row of kind ed_collateral_history that shares a source with a patient fact repeats the
    patient's own story (handoff/mimic_ed_note.py). The physician then learns that story only from
    the patient or the intake report. Reports without provable availability before ED departure,
    the closing sections, are not imported.

    Chart pages omit source references (chart_projection.py), so the record also lists the chart
    record references that the withheld rows would carry if OpenHIS held them. The execution checks
    search the trace for both kinds of reference.
    """
    fact_refs = sorted(
        {
            ref
            for fact in case["patient_initial"]["patient_facts"]
            for ref in fact.get("source_refs") or ()
            if isinstance(ref, str) and ref
        }
    )
    known = set(fact_refs)
    projected = deepcopy(chart)
    closing = {section: _row_refs(projected.pop(section)) for section in CLOSING_SECTIONS if section in projected}
    story = []
    for section in WORKUP_SECTIONS:
        if section not in projected:
            continue
        kept = []
        for row in projected[section]:
            refs = row.get("source_refs") or [row.get("source_ref")]
            if row.get("kind") == STORY_KIND and known.intersection(refs):
                story.append({"section": section, "source_refs": sorted(ref for ref in refs if ref)})
            else:
                kept.append(row)
        projected[section] = kept
    full, imported = HistoryChart(chart), HistoryChart(projected)
    story_record_refs = []
    for section in WORKUP_SECTIONS:
        if section in chart:
            remaining = Counter(imported.record_refs(section))
            for ref in full.record_refs(section):
                if remaining[ref]:
                    remaining[ref] -= 1
                else:
                    story_record_refs.append(ref)
    closing_record_refs = [ref for section in CLOSING_SECTIONS if section in chart for ref in full.record_refs(section)]
    return projected, {
        "policy": POLICY,
        "patient_fact_refs": fact_refs,
        "withheld_patient_story": story,
        "withheld_closing_rows": closing,
        "withheld_record_refs": {"patient_story": story_record_refs, "closing": closing_record_refs},
    }


def problem_list(diagnoses: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Number the physician's diagnoses p1..pn, primary first, otherwise in the recorded order."""
    ordered = sorted(diagnoses, key=lambda row: row.get("primary") is not True)
    return [
        {
            "problem_id": f"p{index}",
            "code": row["code"],
            "display": row["display"],
            "system": row["system"],
            "certainty": row["certainty"],
            "primary": row.get("primary") is True,
        }
        for index, row in enumerate(ordered, 1)
    ]


def assigned_problem(target: dict[str, Any]) -> dict[str, Any]:
    return {
        "problem_id": ASSIGNED_PROBLEM_ID,
        "code": target["code"],
        "display": target["display"],
        "system": target["system"],
        "origin": "assigned ED diagnosis",
    }


def problem_line(problem: Any) -> str:
    parts = [problem["problem_id"], problem["code"], problem["display"]]
    if "certainty" in problem:
        parts.append(problem["certainty"])
    if problem.get("primary"):
        parts.append("primary")
    return " | ".join(" ".join(str(part).split()) for part in parts)


def record_hashes(artifacts: dict[str, Any]) -> dict[str, Any]:
    return {
        "diagnoses": digest(artifacts["recorded_problems"]),
        "note": digest(artifacts["confirmed_soa_note"]["content"]),
    }


def prescribing_inputs(execution: _Execution) -> dict[str, Any]:
    """The record each prescribing input carries: diagnoses, the confirmed note, and their hashes."""
    artifacts = execution.result["artifacts"]
    note = artifacts["confirmed_soa_note"]
    inputs: dict[str, Any] = {
        "prescribing_record": {
            "recorded_problems": deepcopy(artifacts["recorded_problems"]),
            "confirmed_note": {"version": note["version"], "text": note["content"]["text"]},
            "record_hashes": record_hashes(artifacts),
        }
    }
    if execution.prescribing_diagnosis == "assigned":
        target = execution.case["ed_prescribing_target"]
        problems = [assigned_problem(target)]
        inputs.update(
            ed_prescribing_target=deepcopy(target),
            assigned_problem=deepcopy(problems[0]),
            prescribing_scope=ASSIGNED_SCOPE,
        )
    else:
        problems = deepcopy(artifacts["recorded_problems"])
        inputs["prescribing_scope"] = OWN_SCOPE
    artifacts["prescribing_problems"] = problems
    inputs["allowed_problem_ids"] = [problem["problem_id"] for problem in problems]
    return inputs


def finish_role_input(base: dict[str, Any], role: str, contract: dict[str, Any], setting: str) -> None:
    """Apply the emergency-v2 texts to a role input that the emergency-v1 engine has built.

    The engine appends instructions to the contract text, so the contract is replaced in place.
    After the interview no role can question the patient. The assigned ED diagnosis may reach only the
    prescribing inputs of the assigned setting; any other input that holds it stops the visit before
    the call (execution check 2).
    """
    action = base["action"]
    if _contains_key(base, "ed_prescribing_target") and not (setting == "assigned" and action in PRESCRIBING_ACTIONS):
        raise WorkflowFailure(f"The assigned ED diagnosis reached the {role} input for {action}.")
    shape = base["required_response"]
    if action in CONTRACTS:
        shape["shape_description"] = shape["shape_description"].replace(
            contract["required_response"], CONTRACTS[action]
        )
    if action == "sign_medication_names":
        base["allowed_response_actions"] = [a for a in base["allowed_response_actions"] if a != "ask"]
    if action == "record_diagnosis":
        shape["shape_description"] = shape["shape_description"].replace(
            " Ask treatment-specific questions at prescribing.", ""
        )
    if "ed_order_scope" in base:
        base["ed_order_scope"] = ORDER_SCOPE
    if "ed_prescribing_task" in base:
        base["ed_prescribing_task"] = PRESCRIBING_TASK
    # emergency-v2 binds names to the recorded problems instead of a primary-problem order scope.
    base.pop("primary_treatment_only", None)
    base.pop("ed_order_indication_policy", None)
    if role == "doctor" and action in EVIDENCE_ACTIONS and "evidence_use" in base:
        base["evidence_use"] = EVIDENCE_USE


# The S, O and A note -------------------------------------------------------------------------------

_SOAP_HEADING_PREFIX = frozenset(
    {
        "subjective",
        "objective",
        "assessment",
        "plan",
        "主观",
        "主观资料",
        "客观",
        "客观资料",
        "评估",
        "计划",
        "诊疗计划",
    }
)


def _clean_items(items):
    if not isinstance(items, list) or not items:
        return None
    cleaned = []
    for entry in items:
        if not isinstance(entry, str):
            return None
        text = " ".join(entry.split())
        if text.startswith(("- ", "* ")):
            text = text[2:].strip()
        if not text:
            return None
        cleaned.append(text)
    return cleaned


def _item_has_soap_heading(item):
    head = item.strip().strip("# ").replace("**", "").split(":", 1)[0].split("：", 1)[0].strip().casefold()
    return head in _SOAP_HEADING_PREFIX


def _filled(block, headings):
    return (
        isinstance(block, dict)
        and set(block) == set(headings)
        and all(_clean_items(block[h]) is not None for h in headings)
    )


def _valid_sections(sections):
    return (
        isinstance(sections, dict)
        and set(sections) == {"Subjective", "Objective", "Assessment"}
        and _filled(sections["Subjective"], SUBJECTIVE)
        and _filled(sections["Objective"], OBJECTIVE)
        and isinstance(sections["Assessment"], str)
        and bool(sections["Assessment"].strip())
    )


def _block(text):
    return "\n".join(line.rstrip() for line in text.strip().splitlines())


def render_note(sections: Any, problems: list[dict[str, Any]]) -> str:
    lines = ["Subjective:"]
    for heading in SUBJECTIVE:
        lines += [
            heading + ":",
            *(f"- {item}" for item in cast(list[str], _clean_items(sections["Subjective"][heading]))),
        ]
    lines.append("Objective:")
    for heading in OBJECTIVE:
        lines += [
            heading + ":",
            *(f"- {item}" for item in cast(list[str], _clean_items(sections["Objective"][heading]))),
        ]
    lines += ["Assessment:", *(problem_line(problem) for problem in problems), _block(sections["Assessment"])]
    lines += ["Plan:", PLAN_PENDING]
    return "\n".join(lines)


def normalized_note_content(content: dict[str, Any], problems: list[dict[str, Any]]) -> dict[str, Any]:
    """Render the structured sections into the note text. A supplied text must equal the rendering."""
    if (
        set(content) - {"sections", "source_sequences", "text"}
        or "sections" not in content
        or not _valid_sections(content["sections"])
        or not isinstance(content.get("source_sequences"), list)
    ):
        raise ValueError(NOTE_SECTIONS_ERROR)
    text = render_note(content["sections"], problems)
    if "text" in content and content["text"] != text:
        raise ValueError("Return content.sections and content.source_sequences only. The application renders the text.")
    return {
        "text": text,
        "sections": deepcopy(content["sections"]),
        "source_sequences": deepcopy(content["source_sequences"]),
    }


def note_errors(content: dict[str, Any], problems: list[dict[str, Any]]) -> list[str]:
    if (
        not isinstance(content, dict)
        or not _valid_sections(content.get("sections"))
        or content.get("text") != render_note(content["sections"], problems)
    ):
        return [NOTE_SECTIONS_ERROR]
    for block_name, headings in (("Subjective", SUBJECTIVE), ("Objective", OBJECTIVE)):
        for heading in headings:
            if any(
                _item_has_soap_heading(item)
                for item in cast(list[str], _clean_items(content["sections"][block_name][heading]))
            ):
                return [NOTE_TEXT_ERROR]
    sections = emergency.soap_sections(content["text"], preserve_text=True)
    if (
        not sections
        or sections["Plan"] != PLAN_PENDING
        or not sections["Assessment"].startswith("\n".join(problem_line(p) for p in problems))
    ):
        return [NOTE_TEXT_ERROR]
    return []


def note_fact_input(facts: list[dict[str, Any]]) -> dict[str, Any]:
    return {
        "documentation_facts": facts,
        "documentation_fact_instruction": (
            "For each selectable fact you document, include it as its own list item in the format ID | exact text under "  # noqa: E501
            "the matching heading of content.sections (or on its own line in Assessment), e.g. "
            "S-000000000000 | patient statement. Use the actual listed ID and text, preserving values, units, negation "
            "and uncertainty. Choose facts relevant to this encounter. Put other clinical statements as separate list "
            "items. Preserve valid fact items during review, and correct any that conflict with the available source."
        ),
    }


def plan_text(problems: list[dict[str, Any]], rationales: list[dict[str, Any]], disposition: dict[str, Any]) -> str:
    names = {}
    for row in rationales:
        name = row["name"]
        if "cites" in row:
            name += " [" + ", ".join(row["cites"]) + "]"
        names.setdefault(row["problem_id"], []).append(name)
    lines = [
        f"{emergency.NOTE_DISPOSITION_LABEL}: {disposition['code']}",
        "Disposition reason: " + " ".join(disposition["reason"].split()),
    ]
    lines += [
        problem_line(problem) + ": " + ("; ".join(names.get(problem["problem_id"], ())) or NO_MEDICATION)
        for problem in problems
    ]
    return "\n".join(lines)


def locked_content(
    confirmed: Any,
    problems: list[dict[str, Any]],
    rationales: list[dict[str, Any]],
    order: dict[str, Any],
    disposition: dict[str, Any],
) -> dict[str, Any]:
    """The locked note: the confirmed S, O and A text and the Plan written from the approved decisions."""
    pending = "\nPlan:\n" + PLAN_PENDING
    if not confirmed["text"].endswith(pending):
        raise WorkflowFailure("The confirmed note lacks its pending Plan.")
    content = {
        **deepcopy(confirmed),
        "ed_disposition": deepcopy(disposition),
        "text": confirmed["text"][: -len(PLAN_PENDING)] + plan_text(problems, rationales, disposition),
    }
    return medication_rationale.carry_into_note(content, deepcopy(rationales), order=order)


# Visit -----------------------------------------------------------------------------------------------


def run_visit(execution: _Execution, conditions: dict[str, TaskCondition], *, cited: bool = False) -> None:
    """Steps 2-8 of the emergency-v2 visit, after registration and intake."""
    from twinhospital.linked.medication_names import sign_and_review

    consultation = consult(execution)
    transcript = execution.physician_transcript()
    execution.result["stage_inputs"]["documentation"] = {
        "transcript": deepcopy(transcript),
        "handoff": deepcopy(execution.handoff),
        "consultation": deepcopy(consultation),
        "hospital_history": deepcopy(execution.history),
        "current_encounter_measurements": deepcopy(execution.current_measurement_panel),
        "ed_results": deepcopy(execution.ed_results),
        "recorded_problems": deepcopy(execution.result["artifacts"]["recorded_problems"]),
    }
    document_soa(execution, conditions["documentation"], transcript, consultation, cited=cited)
    sign_and_review(
        execution, deepcopy(cast(dict[str, Any], execution.consultation_record)), conditions["prescription"]
    )
    lock_note(execution)
    execution.close_ed_encounter()


def _without_source_refs(value: Any) -> Any:
    """A record as chart pages show it: source references stay in the trace."""
    if isinstance(value, dict):
        return {
            key: _without_source_refs(item)
            for key, item in value.items()
            if key not in {"source_ref", "source_refs", "record_id", "dictionary_source_ref"}
        }
    if isinstance(value, list):
        return [_without_source_refs(item) for item in value]
    return value


def release_results(execution: _Execution, stage: str, *, physician_call: int | None = None) -> None:
    """Show the ED results of a release with their values in every later clinical input.

    The rows are read back from OpenHIS. The chart copies of the patient's story and the closing results
    were never imported (physician_chart), so they cannot appear. Execution check 11 proves the delivery.
    """
    material = [
        (section, execution.ed_chart_rows(section))
        for section in RESULT_SECTIONS[stage]
        if section in execution.case["his_initial"]
    ]
    material = [(section, rows) for section, rows in material if rows]
    if (
        stage == "presentation"
        and execution.design == emergency.DESIGN_V4
        and execution.case["data_kind"] == "mimic_derived"
    ):
        execution.patient_memory = with_medication_memory(
            execution.case["case_id"],
            execution.patient_memory,
            execution.case["his_initial"],
            released_workup=(r["record"] for section, rows in material if section == "ed_workup" for r in rows),
        )
    shown = [
        (
            section,
            [
                {
                    "record_ref": row["record_ref"],
                    "record": {"record_ref": row["record_ref"], **_without_source_refs(row["record"])},
                }
                for row in rows
            ],
        )
        for section, rows in material
    ]
    tables = [table for page, _ in emergency.chart_review_pages(shown) for table in page]
    block = {"stage": stage, "time_basis": RESULT_TIME_BASIS, "tables": tables}
    execution.ed_results[stage] = block
    execution.result["artifacts"]["ed_results"] = deepcopy(execution.ed_results)
    if physician_call is None and execution.calls:
        physician_call = execution.calls[-1]["sequence"]
    execution.event(
        "ed_results_released",
        policy=POLICY,
        stage=stage,
        content_hash=digest(block),
        record_refs={section: [row["record_ref"] for row in rows] for section, rows in material},
        physician_call=physician_call,
    )


def result_records(block: dict[str, Any]) -> Iterator[tuple[str, dict[str, Any]]]:
    """Expand the tables of a released block into (section, record) pairs, one per row."""
    for table in block.get("tables", []):
        for record in emergency.table_records(table):
            yield table["section"], record


def end_interview(execution: _Execution, reason: str, physician_call: int) -> None:
    """Close the patient interview, then release the reassessment results (step 2 to step 3)."""
    if (
        execution.longitudinal_allergy
        and "consultation" not in execution.allergy_disclosed
        and cast(dict[str, TaskCondition], execution.scenario_conditions)["preconsult"].workflow
        == "direct_consultation"
    ):
        execution.ask_patient(
            "doctor", "The consultation is ending. Add your allergy history.", "consultation", volunteer_allergy=True
        )
    if execution.design != emergency.DESIGN_V4:
        physician_call = execution.calls[-1]["sequence"]
    execution.event(
        "interview_ended",
        policy=POLICY,
        reason=reason,
        physician_call=physician_call,
    )
    execution.release_reassessment_wave(physician_call)


def consult(execution: _Execution) -> dict[str, Any]:
    """Step 2, the interview, and step 3, the diagnosis recorded by the physician alone."""
    from twinhospital.linked.medication_names import lookup_key

    execution.open_consultation()
    if "ed_diagnostic_reports" in execution.case["his_initial"] and "ed_diagnostic_directory" not in cast(
        dict[str, Any], execution.history
    ):
        execution.open_ed_diagnostic_directory()
    interviewing, require_diagnosis = True, False
    turn = execution.consultation_interactions_used
    asked, elicited, exhausted = set(), set(), set()
    if execution.design == emergency.DESIGN_V4:
        for segment in execution.physician_transcript():
            if segment["speaker_role"] == "doctor":
                asked.add(lookup_key({"action": "ask", "question": segment["text"]}))
            elif segment["speaker_role"] == "patient":
                elicited.update(f["fact_id"] for f in execution.patient_statement_facts.get(segment["sequence"], []))
    no_progress = 0
    while True:
        execution.consultation_interactions_used = turn
        phase = "consultation" if interviewing else DIAGNOSIS_PHASE
        observation = {
            **execution.clinical_context(),
            "diagnosis_catalogue": deepcopy(execution.diagnosis_catalogue),
            "remaining_history_queries": execution.history_queries_remaining(phase),
        }
        if interviewing:
            observation.update(
                action="interview",
                interview_scope=INTERVIEW_SCOPE,
                remaining_interactions=execution.work_limit("consultation_turns", turn) - turn,
            )
        else:
            observation.update(action="record_diagnosis", diagnosis_scope=DIAGNOSIS_SCOPE)
            if require_diagnosis:
                observation["require_working_assessment"] = True
        response = execution.respond("doctor", observation, phase="consultation")
        action = response["action"]
        call = execution.calls[-1]["sequence"]
        stop = None
        if action == "end_interview":
            stop = "physician_ended_interview"
        elif action == "assessment_complete":
            return record_diagnosis(execution, response)
        elif action == "read_history":
            key = digest(lookup_key(response))
            if key in exhausted:
                execution.event("ed_history_source_exhausted", query_hash=key, physician_call=call)
                stop = "no_new_information"
            else:
                before = len(cast(dict[str, Any], execution.history)["queried_pages"])
                execution.read_history(response, phase)
                status = (cast(dict[str, Any], execution.history).get("last_query_feedback") or {}).get("status")
                if status in {"already_visible", "no_recorded_result", "invalid_request"}:
                    exhausted.add(key)
                found = (
                    status == "visible"
                    and len(cast(dict[str, Any], execution.history)["queried_pages"]) > before
                    and bool(cast(dict[str, Any], execution.history)["queried_pages"][-1]["page"]["records"])
                )
                no_progress = 0 if found else no_progress + 1
                if no_progress >= 4:
                    execution.event("consultation_inquiry_no_progress", source="chart", physician_call=call)
                    stop = "no_new_information"
        elif action == "ask" and interviewing:
            question = lookup_key(response)
            if question in asked:
                execution.event(
                    "consultation_inquiry_no_progress",
                    physician_call=call,
                    source="previously_answered_patient_question",
                )
                stop = "no_new_information"
            else:
                execution.activity("doctor", "diagnostic")
                answer = execution.ask_patient("doctor", response["question"], "consultation")
                asked.add(question)
                facts = set(answer["expressed_fact_ids"])
                no_progress = 0 if facts - elicited else no_progress + 1
                elicited.update(facts)
                turn += 1
                if no_progress >= 4:
                    execution.event("consultation_inquiry_no_progress", source="patient", physician_call=call)
                    stop = "no_new_information"
                elif not execution.continuous and turn >= execution.runner.limits["consultation_turns"]:
                    stop = "interaction_limit"
        else:
            raise WorkflowFailure("unexpected physician response in the consultation: " + str(action))
        if stop is None:
            continue
        if interviewing:
            end_interview(execution, stop, call)
            interviewing, no_progress, exhausted = False, 0, set()
        else:
            require_diagnosis = True


def record_diagnosis(execution: _Execution, response: dict[str, Any]) -> dict[str, Any]:
    """Save the physician's diagnoses through the existing consultation record and number the problems.

    Only the diagnoses that OpenHIS records become problems that a medication can cite. A names-only run
    keeps a secondary diagnosis without a hospital code as text in the consultation record
    (complete_consultation), so it is not a problem.
    """
    recorded = execution.complete_consultation(
        {**response, "action": "consultation_complete", "prescription": {"items": []}}
    )
    if not any(
        e.get("event") == "business_operation"
        and e.get("operation") == "consultation.save"
        and (e.get("response") or {}).get("readback_verified") is True
        for e in execution.events
    ):
        raise WorkflowFailure("OpenHIS holds no record of the physician diagnosis.")
    diagnoses = cast(dict[str, Any], execution.consultation_record).get("diagnoses") or []
    if execution.diagnosis_catalogue:
        diagnoses = [row for row in diagnoses if all_mapped([row], execution.diagnosis_catalogue)]
    problems = problem_list(diagnoses)
    if not problems:
        raise WorkflowFailure("The physician recorded no diagnosis.")
    execution.result["artifacts"]["recorded_problems"] = problems
    execution.event(
        "diagnosis_recorded",
        policy=POLICY,
        problems_hash=digest(problems),
        problem_ids=[p["problem_id"] for p in problems],
        physician_call=execution.calls[-1]["sequence"],
    )
    return recorded


def _with_allergy_history(execution, content):
    """Carry the released allergy history into a saved note version, as emergency-v1 does."""
    if execution.history.get("ed_allergy_updates"):
        opening = next(
            (
                row
                for table in execution.ed_review.get("presentation", {}).get("results", [])
                if table["section"] == "allergy_record"
                for row in emergency.table_records(table)
            ),
            execution.history["initial_view"].get("allergy_record"),
        )
        content["ed_allergy_history"] = {
            "opening": deepcopy(opening),
            "updates": deepcopy(execution.history["ed_allergy_updates"]),
        }
    else:
        content.pop("ed_allergy_history", None)
    return content


def document_soa(
    execution: _Execution,
    condition: TaskCondition,
    transcript: list[dict[str, Any]],
    consultation: dict[str, Any],
    *,
    cited: bool = False,
) -> None:
    """Step 4: draft the S, O and A sections under the documentation condition; the physician confirms them."""
    from twinhospital.linked.scenario_design import DOCUMENTATION_SOURCE_VERSION

    ex = execution
    artifacts = ex.result["artifacts"]
    ex.activity_stage = "documentation"
    transcript = deepcopy(transcript)
    ex.verify_physician_transcript(transcript)
    sequences = [row.get("sequence") for row in transcript]
    if any(type(n) is not int for n in sequences) or sequences != sorted(cast(set[int], set(sequences))):
        raise WorkflowFailure("transcript sequences must be unique and increasing")
    problems = artifacts["recorded_problems"]
    note_id = ex.prefix + ":note"
    versions = artifacts.setdefault("note_versions", [])
    manual = condition.workflow == "manual_documentation"
    verify_facts = ex.runner.verify_document_facts and not cited
    clinician_facts = (
        document_facts.source_facts(
            {
                "transcript": transcript,
                "handoff": ex.handoff,
                "hospital_history": ex.history,
                "current_encounter_measurements": ex.current_measurement_panel,
                "ed_results": ex.ed_results,
                "consultation": consultation,
            },
            ex.patient_statement_facts,
        )
        if verify_facts
        else []
    )
    ex.soa_clinician_facts = clinician_facts
    dictation = {
        "transcript": deepcopy(transcript),
        "allowed_source_scope": {"source_sequences": sequences},
        "hospital_history": deepcopy(ex.history),
        "handoff": deepcopy(ex.handoff),
        "current_encounter_measurements": deepcopy(ex.current_measurement_panel),
        "ed_results": deepcopy(ex.ed_results),
        "consultation": deepcopy(consultation),
        "recorded_problems": deepcopy(problems),
    }
    brief = addendum = None
    if condition.workflow == "brief_to_note":
        ex.activity("doctor", "brief_documentation")
        brief = ex.respond(
            "doctor",
            {
                "action": "write_brief",
                **dictation,
                **(document_facts.dictation_input(clinician_facts) if verify_facts else {}),
            },
            phase="documentation_brief",
        )["content"]
        artifacts["clinical_brief"] = deepcopy(brief)
    elif condition.workflow == "postvisit":
        addendum = ex.respond(
            "doctor",
            {
                "action": "dictate_addendum",
                **dictation,
                **(document_facts.dictation_input(clinician_facts, addendum=True) if verify_facts else {}),
            },
            phase="documentation_addendum",
        )["content"]
        if addendum["items"] if cited else addendum["text"].strip():
            ex.activity("doctor", "note_supplementation")
        artifacts["clinical_addendum"] = deepcopy(addendum)
    artifacts["documentation_source_policy"] = {
        "version": DOCUMENTATION_SOURCE_VERSION,
        "workflow": condition.workflow,
        "transcription": "assumed_accurate_text",
        "physician_summary": brief is not None,
        "physician_addendum": addendum is not None,
        "full_dialogue_to_ai": not manual and brief is None,
        "note_sections": "subjective_objective_assessment_before_prescribing",
    }
    stop = len(transcript)
    source = {
        "transcript": transcript,
        "hospital_history": deepcopy(ex.history),
        "handoff": deepcopy(ex.handoff),
        "current_encounter_measurements": deepcopy(ex.current_measurement_panel),
        "ed_results": deepcopy(ex.ed_results),
        "is_final_prefix": True,
        "allowed_source_scope": {
            "source_sequences": sequences,
            "consultation_available": bool(consultation),
            "review_standard": "subjective_objective_assessment",
            "future_information_required": False,
        },
        "clinical_addendum": deepcopy(addendum),
        "consultation": deepcopy(consultation),
        "recorded_problems": deepcopy(problems),
    }
    role = "doctor" if manual else "scribe"
    if manual:
        ex.activity(role, "documentation")
    writing_source = deepcopy(source)
    if not manual:
        # The AI writer reads the chart that the C1 physician writer reads, with post_signature_review on as well;
        # the documentation conditions differ in how the consultation reaches the drafter (decided 2026-12-09).
        writing_source.update(consultation=None, handoff=None)
        writing_source["allowed_source_scope"]["consultation_available"] = False
    if brief is not None:
        # The scribe sees the brief, not the dialogue. It may cite the dialogue turns that the brief cites, as
        # sources inherited through the brief; any other turn is rejected (clinical._response_shape_errors).
        inherited = [n for n in dict.fromkeys(brief.get("source_sequences") or []) if type(n) is int and n in sequences]
        writing_source.update(
            transcript=[], clinical_brief=deepcopy(brief), input_mode="physician_dictation_and_clinical_records"
        )
        writing_source["allowed_source_scope"].update(
            source_sequences=inherited,
            full_transcript_available=False,
            source_sequences_inherited_from="clinical_brief",
        )
    elif addendum is not None:
        writing_source["input_mode"] = "encounter_transcript_and_physician_addendum"
        writing_source["allowed_source_scope"]["full_transcript_available"] = True
    writer_facts = []
    if verify_facts:
        # Every writer receives the recorded problems, so they are indexed as Assessment facts for an AI
        # writer too, whose input has no consultation.
        indexed = writing_source if manual else {**writing_source, "consultation": {"diagnoses": problems}}
        writer_facts = document_facts.drafting_facts(indexed, clinician_facts, ex.patient_statement_facts)
        writing_source.update(note_fact_input(writer_facts))
        source.update(note_fact_input(clinician_facts))
    content = ex.respond(
        role,
        {"action": "document", **writing_source, "previous_draft": None},
        phase=f"documentation_draft_{stop}",
        family=condition.model_family,
    )["content"]
    version = 0

    def save(new_content, author, reason, visible_dialogue):
        nonlocal version
        if cited and "items" not in new_content:
            from twinhospital.linked.note_fields import note_content
            from twinhospital.linked.v4_responses import evidence_ids

            obs = ex.calls[-1]["observation"]
            new_content = note_content(new_content, problems, evidence_ids(obs), obs.get("output_limits"))
        new_content = _with_allergy_history(ex, deepcopy(new_content))
        operation = "note.save" if version == 0 else "note.revise"
        state = ex.perform(
            operation,
            {
                "note_id": note_id,
                "content": new_content,
                "expected_version": version,
                "parent_version": version or None,
            },
            author,
        )
        if state.get("version") != version + 1:
            raise WorkflowFailure("note version read-back mismatch")
        version += 1
        versions.append(
            {
                "version": version,
                "content": deepcopy(new_content),
                "author_role": author,
                **({"author_call": ex.calls[-1]["sequence"]} if cited else {}),
                "source_sequences": [row["sequence"] for row in visible_dialogue],
                "reason": reason,
            }
        )
        return new_content

    content = save(content, role, "initial_draft", writing_source["transcript"])
    first_version = deepcopy(versions[-1])
    if not manual and ex.post_signature_review:
        versions[-1]["origin"] = "AI generated for treating physician review"
    accepted = False
    unchanged = None
    for review_index in ex.work_steps("max_note_revisions", scope=stop):
        ex.activity("doctor", "note_review")
        review = ex.respond(
            "doctor",
            {
                "action": "finalize_note",
                **source,
                "content": content,
                "version": version,
                "remaining_note_revisions": ex.work_limit("max_note_revisions", review_index, scope=stop)
                - review_index,
                "current_note_identity": {"version": version, "content_hash": digest(content)},
                "review_context_policy": deepcopy(ex.result["note_review_policy"]["context_policy"]),
                "previous_review_index": [
                    {
                        key: deepcopy(r[key])
                        for key in ("reviewed_version", "content_hash", "source_sequences", "is_final_prefix")
                    }
                    for r in ex.note_review_history
                ],
                **({"previous_revision_unchanged": unchanged} if unchanged else {}),
            },
            phase=f"note_review_{stop}_{review_index}",
        )
        unchanged = None
        record = {
            "reviewed_version": version,
            "content_hash": digest(content),
            "source_sequences": sequences,
            "is_final_prefix": True,
            "decision": review.get("decision"),
            "reason": review.get("reason"),
            "finalized": review.get("finalized"),
        }
        ex.note_review_history.append(deepcopy(record))
        artifacts.setdefault("note_reviews", []).append(
            {**record, "response": deepcopy(review), "revision_saved": False}
        )
        if review.get("decision") == "accept":
            accepted = True
            break
        if review.get("decision") in {"reject", "revise"}:
            ex.event(
                "note_returned_for_revision",
                role="doctor",
                version=version,
                content_hash=digest(content),
                review_hash=digest(review),
            )
        if review.get("decision") == "reject" and ex.continuous:
            ex.activity("doctor", "note_rework")
            revised = ex.respond(
                "doctor",
                {
                    "action": "document",
                    **source,
                    "previous_draft": deepcopy(content),
                    "revision_request": deepcopy(review),
                },
                phase=f"note_rewrite_{stop}_{review_index}",
            )
            content = save(revised["content"], "doctor", "physician_rewrite_after_rejection", transcript)
            continue
        if review.get("decision") != "revise" or (not cited and not isinstance(review.get("content"), dict)):
            raise WorkflowFailure("physician rejected note or returned an invalid review")
        if (
            not ex.continuous
            and review_index >= ex.runner.limits["max_note_revisions"]
            and review.get("finalized") is not True
        ):
            break
        ex.activity("doctor", "note_rework")
        if cited:
            from twinhospital.linked.v4_responses import reviewed_note

            obs = ex.calls[-1]["observation"]
            edited = reviewed_note(obs, review["changes"], problems)
        else:
            edited = review["content"]
        if not cited or _with_allergy_history(ex, deepcopy(edited)) != content:
            content = save(edited, "doctor", "physician_revision", transcript)
            artifacts["note_reviews"][-1]["revision_saved"] = True
        elif review.get("finalized") is not True:
            from twinhospital.linked.v4_responses import UNCHANGED_REVISION

            # Without this notice the next review repeats the same input and, often, the same edit.
            unchanged = {"version": version, "instruction": UNCHANGED_REVISION}
        if review.get("finalized") is True:
            accepted = True
            ex.event(
                "physician_corrected_note_finalized",
                version=version,
                content_hash=digest(content),
                source="explicit_physician_finalization",
            )
            break
    if not accepted:
        raise WorkflowFailure("note review limit exhausted without acceptance")
    ex.note_state = {"version": version, "content": deepcopy(content)}
    artifacts["confirmed_soa_note"] = {"note_id": note_id, "version": version, "content": deepcopy(content)}
    ex.event(
        "soa_note_confirmed",
        policy=POLICY,
        version=version,
        content_hash=digest(content),
        physician_call=ex.calls[-1]["sequence"],
    )
    if verify_facts:
        artifacts["soap_fact_verification"] = {
            "policy": document_facts.POLICY,
            "draft": document_facts.score_soap(
                first_version["content"],
                writer_facts,
                version=first_version["version"],
                medication_ids=[],
                disposition=None,
            ),
            "confirmed": document_facts.score_soap(
                content, clinician_facts, version=version, medication_ids=[], disposition=None
            ),
        }


def lock_note(execution: _Execution) -> None:
    """Step 7: the system writes the Plan from the approved order and the signed disposition; the note is locked."""
    from twinhospital.linked.medication_names import verified_medication_names

    ex = execution
    artifacts = ex.result["artifacts"]
    run = {**ex.result, "calls": ex.calls, "events": ex.events}
    order = verified_medication_names(run, str(ex.context["patient_id"]), str(ex.context["encounter_id"]))
    artifacts["ed_note_approved_order"] = deepcopy(order)
    confirmed = artifacts["confirmed_soa_note"]
    content = _with_allergy_history(
        ex,
        locked_content(
            confirmed["content"],
            artifacts["prescribing_problems"],
            artifacts["approved_medication_rationales"],
            order,
            artifacts["ed_disposition"],
        ),
    )
    version = cast(dict[str, Any], ex.note_state)["version"]
    if version != confirmed["version"]:
        raise WorkflowFailure("The note changed after its confirmation.")
    state = ex.perform(
        "note.revise",
        {"note_id": confirmed["note_id"], "content": content, "expected_version": version, "parent_version": version},
        "doctor",
    )
    if state.get("version") != version + 1:
        raise WorkflowFailure("note version read-back mismatch")
    version += 1
    artifacts["note_versions"].append(
        {
            "version": version,
            "content": deepcopy(content),
            "author_role": "system",
            "source_sequences": [],
            "reason": "plan_from_approved_order_and_disposition",
        }
    )
    ex.note_state = {"version": version, "content": deepcopy(content)}
    ex.event(
        "soap_plan_written",
        policy=POLICY,
        version=version,
        content_hash=digest(content),
        order_id=order["order_id"],
        disposition=artifacts["ed_disposition"]["code"],
    )
    # Signing the note is documentation work, as in emergency-v1, although it follows the prescribing.
    ex.activity_stage = "documentation"
    ex.activity("doctor", "attestation")
    state = ex.perform("note.attest", {"note_id": confirmed["note_id"], "version": version}, "doctor")
    if state.get("status") != "locked":
        raise WorkflowFailure("note attestation not confirmed")
    artifacts["attested_note"] = {
        "note_id": confirmed["note_id"],
        "version": version,
        "content": deepcopy(content),
        "status": "locked",
    }
    if ex.runner.verify_document_facts:
        try:
            persisted = document_facts.locked_note_body({"events": ex.events})
        except (WorkflowFailure, KeyError, IndexError, ValueError, TypeError) as exc:
            # A malformed locked readback is a technical failure, as in close_ed_encounter, so it gets a fresh attempt.
            raise TechnicalWorkflowFailure("openhis_readback_mismatch", str(exc)) from exc
        if ex.design == emergency.DESIGN_V4:
            require(persisted == content, "The locked note differs from the saved cited note.")
            return
        audit = artifacts["soap_fact_verification"]
        audit["signed"] = document_facts.score_soap(
            persisted,
            getattr(ex, "soa_clinician_facts", []),
            version=version,
            medication_ids=order["medication_names"],
            disposition=artifacts["ed_disposition"]["code"],
            exact_names=True,
        )
        audit["signed_matches"] = persisted == content


# Closure -----------------------------------------------------------------------------------------------


def verified_disposition(run: dict[str, Any], order: dict[str, Any], patient: str, encounter: str) -> dict[str, Any]:
    """The disposition signed with the approved names, stored as its own locked OpenHIS record."""
    artifacts = run["artifacts"]
    approved = artifacts["medication_name_versions"][-1]
    signed = approved.get("disposition") or {}
    require(
        signed == artifacts.get("ed_disposition")
        and signed.get("code") in DISPOSITIONS
        and isinstance(signed.get("reason"), str)
        and bool(signed["reason"].strip())
        and approved["version_id"] == order["order_id"],
        "the disposition differs from the approved signature",
    )
    response = receipt(run, ed_destination.OPERATION)
    data, doc = response["data"], response["readback"]
    signers = {str(row.get("authoredById") or "") for row in receipt(run, "order.attest")["readback"]}
    require(len(signers) == 1 and "" not in signers, "issued medication rows lack a common physician")
    signer = signers.pop()
    require(
        str(doc.get("patientId")) == patient
        and str(doc.get("encounterId")) == encounter
        and doc.get("status") == "LOCKED"
        and doc.get("documentTypeCode") == ed_destination.FORM_TYPE
        and doc.get("id") is not None
        and str(doc["id"]) == str(data.get("document_id"))
        and document_body(doc) == {"code": signed["code"], "order_id": order["order_id"], "physician_id": signer}
        and data.get("code") == signed["code"],
        "native ED disposition differs from the signed disposition",
    )
    positions = {
        name: [
            e["sequence"]
            for e in run["events"]
            if e.get("event") == "business_operation" and e.get("operation") == name
        ]
        for name in ("order.attest", ed_destination.OPERATION, "note.attest")
    }
    require(
        len(positions[ed_destination.OPERATION]) == 1
        and positions["order.attest"]
        and positions["note.attest"]
        and positions["order.attest"][-1] < positions[ed_destination.OPERATION][0] < positions["note.attest"][-1],
        "the disposition record must follow the issued order and precede the note lock",
    )
    return {
        "code": signed["code"],
        "document_id": str(doc["id"]),
        "order_id": order["order_id"],
        "physician_id": signer,
    }


def locked_note_check(run: dict[str, Any], order: dict[str, Any] | None = None) -> dict[str, Any]:
    """Compare the locked note with the recorded diagnoses, the confirmed note and the signed plan."""
    artifacts = run["artifacts"]
    body = emergency.stored_note_body(receipt(run, "note.attest")["readback"])
    if order is None:
        order = artifacts["ed_note_approved_order"]
    expected = locked_content(
        artifacts["confirmed_soa_note"]["content"],
        artifacts["prescribing_problems"],
        artifacts["approved_medication_rationales"],
        cast(dict[str, Any], order),
        artifacts["ed_disposition"],
    )
    locked = emergency.soap_sections(body.get("text"), preserve_text=True)
    confirmed = emergency.soap_sections(artifacts["confirmed_soa_note"]["content"]["text"], preserve_text=True)
    lines = "\n".join(problem_line(problem) for problem in artifacts["recorded_problems"])

    def status(condition):
        return "match" if condition else "conflict"

    # The released allergy history is checked against its own record by emergency.signed_note.
    fields_written = [key for key in expected if key != "ed_allergy_history"]
    # The Plan is compared as a whole with its deterministic composition. A pattern search for order and
    # disposition lines could misread a sentence of the physician's disposition reason.
    return {
        "subjective_objective_assessment": status(
            bool(locked)
            and bool(confirmed)
            and all(locked[name] == confirmed[name] for name in ("Subjective", "Objective", "Assessment"))
        ),
        "assessment_problems": status(
            bool(locked)
            and (
                all(problem_line(p) in locked["Assessment"].splitlines() for p in artifacts["recorded_problems"])
                if run.get("scenario_design") == emergency.DESIGN_V4
                else locked["Assessment"].startswith(lines)
            )
        ),
        "plan": status(
            body.get("text") == expected["text"] and all(body.get(key) == expected[key] for key in fields_written)
        ),
    }


def verified_closure(run: dict[str, Any]) -> dict[str, Any]:
    from twinhospital.linked.medication_names import ENDPOINT, verified_medication_names

    patient, encounter = emergency.registered_encounter(run)
    order = verified_medication_names(run, patient, encounter)
    note = emergency.signed_note(run, patient, encounter, approved_order=order)
    disposition = verified_disposition(run, order, patient, encounter)
    check = locked_note_check(run, order)
    require(
        all(value == "match" for value in check.values()),
        "locked note differs from the recorded diagnoses, the confirmed note or the signed plan",
    )
    return {
        "endpoint": ENDPOINT,
        "patient_id": patient,
        "encounter_id": encounter,
        **order,
        **note,
        "disposition_record": disposition,
        "record_check": check,
    }


# Execution checks ----------------------------------------------------------------------------------------


def _contains_key(value, key):
    if isinstance(value, dict):
        return key in value or any(_contains_key(item, key) for item in value.values())
    if isinstance(value, list):
        return any(_contains_key(item, key) for item in value)
    return False


def _mentions(items, needles):
    """True when any reference occurs anywhere in the serialized items."""
    needles = [needle for needle in needles if needle]
    if not needles:
        return False
    for item in items:
        text = json.dumps(item, ensure_ascii=False, sort_keys=True)
        if any(needle in text for needle in needles):
            return True
    return False


def execution_checks(run: dict[str, Any]) -> dict[str, bool]:
    """Checks 1-6 and 8-11 of study/SOAP_WORKFLOW.md. Missing evidence fails a check.

    Every call is scanned, including calls whose response failed validation: their inputs reached a model.
    """
    events = run.get("events", [])
    artifacts = run.get("artifacts", {})
    calls = run.get("calls", [])
    positions = {e["call_sequence"]: e["sequence"] for e in events if e.get("event") == "role_call"}
    by_sequence = {call["sequence"]: call for call in calls}

    def position(call):
        return positions[call["sequence"]]

    def actions(*names):
        return [c for c in calls if c.get("observation", {}).get("action") in names]

    def operations(name):
        return [
            e
            for e in events
            if e.get("event") == "business_operation"
            and e.get("operation") == name
            and e.get("response", {}).get("readback_verified") is True
        ]

    prescribing = actions(*PRESCRIBING_ACTIONS)
    setting = run.get("prescribing_diagnosis")

    def record_before_prescribing():
        # The chain: the diagnosis call, its save, the writer, the first note save, the confirmation and
        # then the first prescribing call.
        first = min(position(c) for c in prescribing)
        diagnoses = [
            c
            for c in actions("record_diagnosis")
            if c.get("status") == "completed" and c["response"].get("action") == "assessment_complete"
        ]
        writers = [
            c
            for c in calls
            if c.get("status") == "completed" and str(c.get("phase")).startswith("documentation_draft_")
        ]
        saved = operations("consultation.save")
        confirmed = [e for e in events if e.get("event") == "soa_note_confirmed"]
        note = artifacts["confirmed_soa_note"]
        stored = sorted(
            (e for e in operations("note.save") + operations("note.revise") if e["sequence"] < first),
            key=lambda e: e["sequence"],
        )
        return (
            len(diagnoses) == len(saved) == len(writers) == 1
            and bool(stored)
            and position(diagnoses[0]) < saved[0]["sequence"] < position(writers[0]) < stored[0]["sequence"]
            and stored[0]["operation"] == "note.save"
            and len(confirmed) == 1
            and stored[-1]["sequence"] < confirmed[0]["sequence"] < first
            and confirmed[0]["version"] == note["version"]
            and confirmed[0]["content_hash"] == digest(note["content"])
            and len(stored) == note["version"]
            and any(
                e["payload_hash"]
                == digest(
                    {
                        "note_id": note["note_id"],
                        "content": note["content"],
                        "expected_version": note["version"] - 1,
                        "parent_version": note["version"] - 1 or None,
                    }
                )
                for e in stored
            )
        )

    def prescribing_inputs_follow_setting():
        record = {
            "recorded_problems": artifacts["recorded_problems"],
            "confirmed_note": {
                "version": artifacts["confirmed_soa_note"]["version"],
                "text": artifacts["confirmed_soa_note"]["content"]["text"],
            },
            "record_hashes": record_hashes(artifacts),
        }
        targeted = {c["sequence"] for c in prescribing} if setting == "assigned" else set()
        # Every call is scanned: only the prescribing inputs of the assigned setting hold the target.
        return (
            setting in PRESCRIBING_DIAGNOSES
            and bool(prescribing)
            and all(c["observation"].get("prescribing_record") == record for c in prescribing)
            and all(
                _contains_key(c.get("observation"), "ed_prescribing_target") == (c["sequence"] in targeted)
                for c in calls
            )
        )

    def signed_lines_cite_problems():
        allowed = (
            [ASSIGNED_PROBLEM_ID]
            if setting == "assigned"
            else [p["problem_id"] for p in artifacts["recorded_problems"]]
        )
        versions = artifacts["medication_name_versions"]
        signatures = [by_sequence[v["physician_call"]]["response"] for v in versions]
        return (
            [p["problem_id"] for p in artifacts["prescribing_problems"]] == allowed
            and bool(versions)
            and all(row["problem_id"] in allowed for v in versions for row in v["medication_rationales"])
            and all(row.get("problem_id") in allowed for s in signatures for row in s["medications"])
        )

    def disposition_signed_with_names():
        versions = artifacts["medication_name_versions"]
        final = versions[-1]
        signatures = {e["version_id"]: e for e in events if e.get("event") == "medication_names_signed"}
        approvals = [
            e
            for e in events
            if e.get("event") == "medication_names_reviewed"
            and e.get("version_id") == final["version_id"]
            and e.get("decision") == "approve"
        ]
        signed = by_sequence[final["physician_call"]]["response"].get("disposition") or {}
        # Each version carries the disposition its physician signed to the signature record and the pharmacist.
        carried = all(
            isinstance(v.get("disposition"), dict)
            and by_sequence[v["physician_call"]]["response"].get("disposition")
            == v["disposition"]
            == signatures[v["version_id"]].get("disposition")
            == by_sequence[v["pharmacist_call"]]["observation"].get("signed_disposition")
            for v in versions
        )
        saves, issued = operations("order.save"), operations("order.attest")
        recorded, locks = operations(ed_destination.OPERATION), operations("note.attest")
        # The approval, then the order for the approved version, then its disposition, before the lock.
        return (
            carried
            and final["review"]["decision"] == "approve"
            and len(approvals) == 1
            and signed.get("code") in DISPOSITIONS
            and isinstance(signed.get("reason"), str)
            and bool(signed["reason"].strip())
            and final.get("disposition") == signed == artifacts.get("ed_disposition")
            and len(saves) == len(issued) == len(recorded) == len(locks) == 1
            and saves[0]["response"]["data"].get("order_id") == final["version_id"]
            and issued[0]["response"]["data"].get("order_id") == final["version_id"]
            and recorded[0]["payload_hash"] == digest({"order_id": final["version_id"], "code": signed["code"]})
            and recorded[0]["response"]["data"].get("code") == signed["code"]
            and approvals[0]["sequence"]
            < saves[0]["sequence"]
            < issued[0]["sequence"]
            < recorded[0]["sequence"]
            < locks[0]["sequence"]
        )

    def locked_note_matches_record():
        # The system writes the Plan into the confirmed note after the disposition, and that version is locked.
        confirmed, locked = artifacts["confirmed_soa_note"], artifacts["attested_note"]
        version = confirmed["version"] + 1
        plans = [e for e in events if e.get("event") == "soap_plan_written"]
        writes = [
            e
            for e in operations("note.revise")
            if e["payload_hash"]
            == digest(
                {
                    "note_id": confirmed["note_id"],
                    "content": locked["content"],
                    "expected_version": confirmed["version"],
                    "parent_version": confirmed["version"],
                }
            )
        ]
        recorded, locks = operations(ed_destination.OPERATION), operations("note.attest")
        return (
            all(value == "match" for value in locked_note_check(run).values())
            and locked["note_id"] == confirmed["note_id"]
            and locked["version"] == version
            and len(plans) == len(writes) == len(recorded) == len(locks) == 1
            and plans[0]["version"] == version
            and plans[0]["content_hash"] == digest(locked["content"])
            and locks[0]["payload_hash"] == digest({"note_id": confirmed["note_id"], "version": version})
            and recorded[0]["sequence"] < writes[0]["sequence"] < plans[0]["sequence"] < locks[0]["sequence"]
        )

    def closing_reports_withheld():
        # A chart page carries the record reference; other inputs may carry the source reference.
        # Any HIS page that served a withheld row appears in a business_operation event.
        projection = artifacts["physician_chart_projection"]
        sources = [ref for rows in projection["withheld_closing_rows"].values() for ref in rows]
        records = projection["withheld_record_refs"]["closing"]
        observations = [c.get("observation") for c in calls]
        return (
            not any(e.get("event") == "ed_diagnostic_directory_opened" and e.get("stage") == "closing" for e in events)
            and not _contains_key(observations, "ed_closing_reports")
            and not _mentions(observations, list(CLOSING_SECTIONS) + sources + records)
            and not _mentions(events, records)
        )

    def reassessment_released_before_diagnosis():
        released = [e for e in events if e.get("event") == "reassessment_wave_released"]
        directories = [
            e for e in events if e.get("event") == "ed_diagnostic_directory_opened" and e.get("stage") == "reassessment"
        ]
        interviews = actions("interview")
        diagnoses = actions("record_diagnosis")
        answers = [c for c in calls if c.get("role") == "patient" and c["observation"].get("action") == "answer"]
        if len(released) != 1 or not interviews or not diagnoses:
            return False
        wave = released[0]
        if run.get("scenario_design") == emergency.DESIGN_V4:
            ended = [e for e in events if e.get("event") == "interview_ended"]
            last = interviews[-1]
            if (
                len(ended) != 1
                or last.get("role") != "doctor"
                or last.get("status") != "completed"
                or not position(last) < ended[0]["sequence"] < wave["sequence"]
                or any(e.get("physician_call") != last["sequence"] for e in [*ended, wave])
                or any(
                    e.get("physician_call") != last["sequence"]
                    for e in events
                    if e.get("event") == "ed_results_released" and e.get("stage") == "reassessment"
                )
            ):
                return False
        # A case with reassessment sections opens the reassessment directory as the wave is released.
        opened = wave.get("directory_opened") is True
        start = directories[0]["sequence"] if opened and len(directories) == 1 else wave["sequence"]
        return (
            opened == bool(wave.get("sections"))
            and len(directories) == int(opened)
            and max(position(c) for c in interviews) < start <= wave["sequence"] < min(position(c) for c in diagnoses)
            and all(position(c) < start for c in answers)
        )

    def information_parity():
        # The scanned calls are the journaled ones: one record per role_call event, with its input hash.
        journal = {e["call_sequence"]: e for e in events if e.get("event") == "role_call"}
        return (
            bool(actions("record_diagnosis"))
            and len(by_sequence) == len(calls)
            and set(journal) == set(by_sequence)
            and all(journal[s]["observation_hash"] == digest(c.get("observation")) for s, c in by_sequence.items())
            and not any(_contains_key(c.get("observation"), "historical_examples") for c in calls)
            and not any(
                _contains_key(c["observation"], key)
                for c in actions("record_diagnosis")
                for key in ("clinical_guidance", "treatment_option_guide")
            )
        )

    def patient_story_withheld():
        # The patient's own words reach the physician through the interview. Only the chart copy is
        # withheld, so the search uses the row references, never the wording.
        projection = artifacts["physician_chart_projection"]
        projected = [e for e in events if e.get("event") == "physician_chart_projected"]
        imported = [
            e for e in events if e.get("event") == "business_operation" and e.get("operation") == "history.import"
        ]
        viewers = [c.get("observation") for c in calls if c.get("role") in VIEWER_ROLES]
        story = [ref for row in projection["withheld_patient_story"] for ref in row["source_refs"]]
        records = projection["withheld_record_refs"]["patient_story"]
        known = set(projection["patient_fact_refs"])
        # As in physician_chart, each withheld row shares at least one source with a patient fact.
        return (
            projection["policy"] == POLICY
            and len(projected) == len(imported) == 1
            and projected[0]["sequence"] < imported[0]["sequence"]
            and imported[0]["payload_hash"] == projection["imported_chart_hash"]
            and all(known.intersection(row["source_refs"]) for row in projection["withheld_patient_story"])
            and len(records) == len(projection["withheld_patient_story"])
            and not _mentions(viewers, story + records)
            and not _mentions(events, records)
        )

    def objective_record_shown():
        # Every input of the physician, the documentation tool and the prescribing tool after a release carries
        # its results and the triage measurements; no patient input carries them. Each block is read back with
        # history.query before its release.
        released = [e for e in events if e.get("event") == "ed_results_released"]
        stages = [e.get("stage") for e in released]
        waves = [e for e in events if e.get("event") == "reassessment_wave_released"]
        panels = [e for e in events if e.get("event") == "current_measurement_panel_read"]
        blocks = artifacts["ed_results"]
        measurements = artifacts["current_encounter_measurements"]
        # Report reading (the opening IPS before the consultation, the intake report under A2 and A3) is exempt.
        doctors = [
            c
            for c in calls
            if c.get("role") == "doctor" and (c.get("observation") or {}).get("action") not in REPORT_READING_ACTIONS
        ]
        if (
            stages not in (["presentation"], ["presentation", "reassessment"])
            or len(waves) != 1
            or (len(stages) == 2) != (waves[0].get("directory_opened") is True)
            or len(panels) != 1
            or set(blocks) != set(stages)
            or not doctors
            or not isinstance(measurements, dict)
            or any(digest(blocks[e["stage"]]) != e["content_hash"] for e in released)
            or any(
                table["section"] not in RESULT_SECTIONS[stage]
                for stage, block in blocks.items()
                for table in block["tables"]
            )
        ):
            return False
        first = min(position(c) for c in doctors)
        if not panels[0]["sequence"] < released[0]["sequence"] < first:
            return False
        if len(released) == 2 and not (
            max(position(c) for c in actions("interview"))
            < released[1]["sequence"]
            < min(position(c) for c in actions("record_diagnosis"))
        ):
            return False
        cited = run.get("scenario_design") == emergency.DESIGN_V4
        viewers = RESULT_ROLES | {"pharmacist"} if cited else RESULT_ROLES
        for call in calls:
            observation = call.get("observation") or {}
            role = call.get("role")
            if (
                cited
                and role in {"patient", "preconsult_ai"}
                and any(_contains_key(observation, key) for key in ("ed_results", "current_encounter_measurements"))
            ):
                return False
            if role not in viewers or observation.get("action") in REPORT_READING_ACTIONS:
                if call.get("role") == "patient" and _contains_key(observation, "ed_results"):
                    return False
                continue
            context = observation.get("clinical_context", observation)
            expected = {e["stage"]: blocks[e["stage"]] for e in released if e["sequence"] < position(call)}
            if (context.get("ed_results") or {}) != expected or (
                expected and context.get("current_encounter_measurements") != measurements
            ):
                return False
        return True

    checks = {
        "record_before_prescribing": record_before_prescribing,
        "prescribing_inputs_follow_setting": prescribing_inputs_follow_setting,
        "signed_lines_cite_problems": signed_lines_cite_problems,
        "disposition_signed_with_names": disposition_signed_with_names,
        "locked_note_matches_record": locked_note_matches_record,
        "closing_reports_withheld": closing_reports_withheld,
        "reassessment_released_before_diagnosis": reassessment_released_before_diagnosis,
        "information_parity": information_parity,
        "patient_story_withheld": patient_story_withheld,
        "objective_record_shown": objective_record_shown,
    }
    results = {}
    for name in CHECKS:
        try:
            results[name] = bool(checks[name]())
        except (WorkflowFailure, KeyError, IndexError, TypeError, ValueError, AttributeError):
            results[name] = False
    return results


def _cited_revision_matches(call, confirmed, problems):
    from twinhospital.linked.v4_responses import reviewed_note

    obs = call["observation"]
    expected = reviewed_note(obs, call["response"]["changes"], problems)
    return all(confirmed["content"].get(k) == v for k, v in expected.items())


def documentation_observed(run: dict[str, Any], doc: dict[str, Any], calls: list[dict[str, Any]]) -> bool:
    """The documentation condition, observed in the order of emergency-v2: S, O and A before prescribing."""
    events = run.get("events", [])
    artifacts = run.get("artifacts", {})
    positions = {e["call_sequence"]: e["sequence"] for e in events if e.get("event") == "role_call"}

    def actions(role, action):
        return [c for c in calls if c.get("role") == role and c.get("observation", {}).get("action") == action]

    writers = [
        c
        for c in actions("doctor", "document") + actions("scribe", "document")
        if c["phase"].startswith("documentation_draft_")
    ]
    briefs, addenda = actions("doctor", "write_brief"), actions("doctor", "dictate_addendum")
    expected_role = "doctor" if doc["workflow"] == "manual_documentation" else "scribe"
    try:
        problems = artifacts["recorded_problems"]
        confirmed = artifacts["confirmed_soa_note"]
        ok = (
            len(writers) == 1
            and writers[0]["role"] == expected_role
            and writers[0]["observation"].get("is_final_prefix") is True
            and writers[0].get("model_family") == doc["model_family"]
            and writers[0]["observation"].get("recorded_problems") == problems
        )
        writer = cast(dict[str, Any], writers[0] if ok else None)
        if ok and doc["workflow"] == "brief_to_note":
            brief = briefs[0]["response"].get("content") if len(briefs) == 1 else None
            ok = (
                isinstance(brief, dict)
                and not addenda
                and writer["observation"].get("transcript") == []
                and writer["observation"].get("clinical_brief") == brief == artifacts.get("clinical_brief")
                and writer["observation"].get("input_mode") == "physician_dictation_and_clinical_records"
                and briefs[0]["sequence"] < writer["sequence"]
            )
        elif ok and doc["workflow"] == "postvisit":
            observation = writer["observation"]
            addendum = addenda[0]["response"].get("content") if len(addenda) == 1 else None
            ok = (
                not briefs
                and isinstance(addendum, dict)
                and bool(observation.get("transcript"))
                and observation["transcript"]
                == addenda[0]["observation"].get("transcript")
                == run.get("stage_inputs", {}).get("documentation", {}).get("transcript")
                and observation.get("clinical_addendum") == addendum == artifacts.get("clinical_addendum")
                and observation.get("input_mode") == "encounter_transcript_and_physician_addendum"
                and addenda[0]["sequence"] < writer["sequence"]
            )
        elif ok:
            ok = not briefs and not addenda and bool(writer["observation"].get("transcript"))
        if ok and doc["workflow"] != "manual_documentation":
            ok = writer["observation"].get("consultation") is None and writer["observation"].get("handoff") is None
        if not ok:
            return False
        reviews = actions("doctor", "finalize_note")
        final = reviews[-1]
        decision = final["response"]
        accepted = (
            decision.get("decision") == "accept" and final["observation"].get("content") == confirmed["content"]
        ) or (
            decision.get("decision") == "revise"
            and decision.get("finalized") is True
            and (
                _cited_revision_matches(final, confirmed, problems)
                if run.get("scenario_design") == emergency.DESIGN_V4
                else decision.get("content")
                == {key: confirmed["content"][key] for key in ("text", "sections", "source_sequences")}
            )
        )
        confirmations = [e for e in events if e.get("event") == "soa_note_confirmed"]
        locks = [
            e["sequence"]
            for e in events
            if e.get("event") == "business_operation"
            and e.get("operation") == "note.attest"
            and e.get("response", {}).get("readback_verified") is True
        ]
        closed = [e["sequence"] for e in events if e.get("event") == "ed_encounter_closed"]
        start = (briefs or addenda or writers)[0]
        return (
            accepted
            and len(confirmations) == 1
            and len(locks) == 1
            and len(closed) == 1
            and positions[start["sequence"]]
            <= positions[writer["sequence"]]
            < positions[final["sequence"]]
            < confirmations[0]["sequence"]
            < locks[0]
            < closed[0]
            and artifacts.get("attested_note", {}).get("status") == "locked"
        )
    except (KeyError, IndexError, TypeError, ValueError, AttributeError):
        return False
