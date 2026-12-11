"""The emergency-v4 visit uses the SOAP encounter engine with item-level evidence."""

from __future__ import annotations

from copy import deepcopy
from typing import TYPE_CHECKING

from twinhospital.linked import evidence_ledger, note_fields, soap_visit, v4_responses
from twinhospital.linked.contracts import ClinicalDecisionIncomplete

if TYPE_CHECKING:
    from twinhospital.linked.clinical import _Execution


def run_visit(execution, conditions):
    soap_visit.run_visit(execution, conditions, cited=True)


def assessment_problem_id(problem_id, problems, assigned):
    if assigned and problem_id == soap_visit.ASSIGNED_PROBLEM_ID:
        return next(
            (p["problem_id"] for p in problems if (p["system"], p["code"]) == (assigned["system"], assigned["code"])),
            None,
        )
    return problem_id if any(p["problem_id"] == problem_id for p in problems) else None


def prepare_call(ex: _Execution, obs, role):
    """Construct the table after the engine has finished selecting this role's visible observation."""
    action = obs["action"]
    if action not in v4_responses.INSTRUCTIONS:
        return None
    problems = ex.result["artifacts"]["recorded_problems"]
    draft = obs.get("content") or obs.get("previous_draft") or {}
    review_cites = (
        {ref for _, _, item in note_fields.iter_items(draft["items"], problems) for ref in item["cites"]}
        if "items" in draft
        else set()
    )
    dictations = []
    for request, field, prefix in (
        ("write_brief", "clinical_brief", "BR"),
        ("dictate_addendum", "clinical_addendum", "AD"),
    ):
        if obs.get(field) is not None or (role == "doctor" and any(ref.startswith(prefix) for ref in review_cites)):
            call = next(
                (c for c in reversed(ex.calls) if c["observation"]["action"] == request and c["status"] == "completed"),
                None,
            )
            if call:
                dictations.append((prefix, field, call["response"]["content"]["items"], call["evidence_ledger"]))
    confirmed = None
    if "prescribing_record" in obs:
        if obs.get("assigned_problem") and not assessment_problem_id(
            soap_visit.ASSIGNED_PROBLEM_ID, problems, obs["assigned_problem"]
        ):
            raise ClinicalDecisionIncomplete(
                "The assigned prescribing diagnosis has no recorded Assessment in this note."
            )
        review = next(
            c
            for c in reversed(ex.calls)
            if c["observation"]["action"] == "finalize_note" and c["status"] == "completed"
        )
        content = ex.result["artifacts"]["confirmed_soa_note"]["content"]
        confirmed = content["items"], problems, review["evidence_ledger"]
    table = evidence_ledger.build_table(
        ex.evidence_index,
        obs,
        ex.patient_statement_facts,
        dictations=dictations,
        review_cites=review_cites,
        confirmed=confirmed,
    )
    obs["evidence"] = deepcopy(table["entries"])
    instructions = v4_responses.INSTRUCTIONS[action]
    if action in ("propose_medication_names", "sign_medication_names"):
        instructions = obs["required_response"]["shape_description"] + "\n" + instructions
    elif action == "document":
        instructions += "\n" + v4_responses.MODES[obs.get("input_mode", "manual")]
    elif action == "finalize_note":
        entries = {e["id"]: e for e in table["entries"]}
        obs["review_items"] = [
            {
                "id": item["id"],
                "heading": heading,
                "text": note_fields.item_text(heading, item),
                "evidence": [deepcopy(entries[ref]) for ref in item["cites"]],
            }
            for _, heading, item in note_fields.iter_items(obs["content"]["items"], problems)
        ]
        if obs.get("allergy_updates_to_review"):
            instructions += "\nBefore signing, acknowledge the released allergy updates in reviewed_allergy_updates."
    obs["required_response"]["shape_description"] = v4_responses.INTRO + "\n\n" + instructions
    return table
