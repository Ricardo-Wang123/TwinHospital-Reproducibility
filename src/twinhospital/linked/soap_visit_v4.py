"""The emergency-v4 visit uses the SOAP encounter engine with item-level evidence."""

from __future__ import annotations

from copy import deepcopy
from typing import TYPE_CHECKING

from twinhospital.linked import evidence_ledger, fulfilment, note_fields, soap_visit, v4_responses, v4_wording
from twinhospital.linked.contracts import ClinicalDecisionIncomplete
from twinhospital.linked.simulation_scope import POLICY as SIMULATION_SCOPE_POLICY

SHARED_WORDING = {
    "PRESCRIBING_TASK": soap_visit.PRESCRIBING_TASK,
    "CLINICAL_DECISIONS": SIMULATION_SCOPE_POLICY["clinical_decisions"],
}

if TYPE_CHECKING:
    from twinhospital.linked.clinical import _Execution


def run_visit(execution, conditions):
    soap_visit.run_visit(execution, conditions, cited=True)
    fulfilment.after_closure(execution)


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
    if v4_wording.applies(role, action, v4_responses.INSTRUCTIONS):
        v4_wording.observation(obs, SHARED_WORDING)
    if action == "resolve_diagnosis_coding" and role == "doctor" and ex.ed_results:
        obs["ed_results"] = deepcopy(ex.ed_results)
        obs["current_encounter_measurements"] = deepcopy(ex.current_measurement_panel)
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
        if obs.get(field) is not None or (role == "doctor" and draft):
            call = next(
                (c for c in reversed(ex.calls) if c["observation"]["action"] == request and c["status"] == "completed"),
                None,
            )
            if call:
                dictations.append((prefix, field, call["response"]["content"]["items"], call["evidence_ledger"]))
    confirmed = None
    if "prescribing_record" in obs:
        context = obs["clinical_context"]
        if "consultation" in context and context["consultation"] == obs.get("consultation"):
            del context["consultation"]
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
        confirmed=confirmed,
        mixed=evidence_ledger.mixed_unknown_turns(ex.calls, ex.events),
    )
    obs["evidence"] = deepcopy(table["entries"])
    instructions = v4_responses.INSTRUCTIONS[action]
    if action in ("propose_medication_names", "sign_medication_names"):
        fields = "name:string,problem_id:string,cites:[id]"
        signature = ""
        if action == "sign_medication_names":
            fields += ",reason:string"
            signature = ',disposition:{code:"admit"|"discharge",reason:string}'
        shape = f"Return {{action:'{action}',medications:[{{{fields}}}]{signature},reason:string}}. "
        shape += "Use exact catalogue names and search the formulary when needed. "
        if action == "propose_medication_names" and "physician_initial_medication_names" in obs:
            shape += (
                "Review the physician selection in physician_initial_medications and its reason in "
                "physician_initial_reason on your own assessment: keep, drop or replace names, and say why. "
            )
        if action == "sign_medication_names":
            shape += "Address any pharmacist return. Review a specific chart record when that action is available. "
        extra = obs["required_response"]["shape_description"].replace(soap_visit.CONTRACTS[action], shape)
        instructions = extra + "\n" + instructions
    elif action == "document":
        instructions += "\n" + v4_responses.MODES[obs.get("input_mode", "manual")]
    elif action == "finalize_note":
        if not review_cites <= {entry["id"] for entry in table["entries"]}:
            raise ValueError("A cited source is missing from the physician's review evidence.")
        obs["review_items"] = [
            {
                "id": item["id"],
                "heading": heading,
                "text": note_fields.item_text(heading, item),
                "cites": list(item["cites"]),
            }
            for _, heading, item in note_fields.iter_items(obs["content"]["items"], problems)
        ]
        if obs.get("allergy_updates_to_review"):
            instructions += "\nBefore signing, acknowledge the released allergy updates in reviewed_allergy_updates."
    obs["required_response"]["shape_description"] = v4_responses.INTRO + "\n\n" + instructions
    return table
