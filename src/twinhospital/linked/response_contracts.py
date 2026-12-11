"""Role/action JSON contracts and a bounded, format-only correction policy."""

from copy import deepcopy
from typing import Any, cast

from twinhospital.linked.emergency import DESIGN_V4, SOAP_DESIGNS
from twinhospital.linked.scenario_design import EMERGENCY_V3
from twinhospital.visibility import assert_visible

PRIMARY_DIAGNOSIS_ERROR = "Return exactly one primary diagnosis and mark each diagnosis as working or confirmed."

POLICY = {
    "version": "role_action_contracts_v38_intake_followup",
    "max_schema_corrections": 1,
    "max_syntax_corrections": 1,
    "note_finalization": "same_physician_reviews_current_note_and_authorizes_signed_text",
    "lossless_structure_normalization": "reversible_role_fields_v3",
    "prescription_bearing_consultation_requires_declared_structured_diagnosis_when_catalogue_present": True,
    "eligible": "parsed_shape_or_visible_output_boundary_error_or_completed_response_JSON_syntax_or_duplicate_key_error",  # noqa: E501
    "max_invalid_response_bytes": 40000,
    "syntax_correction_requires_finish_reason": "stop",
    "syntax_and_shape_corrections_share_one_attempt": False,
    "output_boundary_uses_same_single_correction_attempt": True,
    "syntax_correction_extracts_or_selects_json_fragments": False,
    "duplicate_key_value_selected": False,
    "malformed_response_reinjected_into_role_context": False,
    "same_role_model_and_clinical_input": True,
    "clinical_reject_defer_no_rx_retried": False,
    "invalid_finalization_decision_with_empty_items": "one_format_correction_preserving_no_dispensing",
    "network_budget_truncation_or_semantic_parser_exceptions_retried_here": False,
    "automatic_clinical_field_inference": False,
}


class ResponseBoundaryError(ValueError):
    """A parsed model output failed the unchanged visible-data boundary."""

    def __init__(self, response: Any, reason: str) -> None:
        super().__init__("model output violates visible-data schema: " + reason)
        self.response = deepcopy(response)
        self.boundary_reason = reason


def assert_response_visible(value: Any) -> None:
    try:
        assert_visible(value)
    except ValueError as exc:
        raise ResponseBoundaryError(value, str(exc)) from None


ROLE_ACTIONS = {
    "patient": ("answer",),
    "preconsult_ai": ("collect",),
    "doctor": (
        "request_ed_source_inventory",
        "review_ed_chart_page",
        "reassess_ed_prescription",
        "locate_ed_prescribing_source",
        "decide_ed_disposition",
        "consult",
        "resolve_diagnosis_coding",
        "resolve_pending_care",
        "assess_pending_care",
        "locate_prior_evidence",
        "review_source_gap",
        "prepare_consultation",
        "first_intake_followup",
        "assess",
        "finalize_prescription",
        "write_brief",
        "dictate_addendum",
        "revise_prescription",
        "finalize_care_plan",
        "document",
        "finalize_note",
    ),
    "pharmacist": ("review_prescription", "reconcile_medications"),
    "rx_ai": ("draft_prescription", "advise_prescription"),
    "scribe": ("document",),
}
ROLE_ACTIONS["doctor"] += ("propose_medication_names", "sign_medication_names", "choose_ed_destination")
ROLE_ACTIONS["rx_ai"] += ("propose_medication_names",)
ROLE_ACTIONS["pharmacist"] += ("review_medication_names",)
# emergency-v2 splits the ED consultation into the interview and the diagnosis (soap_visit.py). Only the
# SOAP-ordered ED role sessions list these actions.
DESIGN_ROLE_ACTIONS: dict[str | None, dict[str, tuple[str, ...]]] = {
    design: {"doctor": ("interview", "record_diagnosis")} for design in SOAP_DESIGNS
}


def role_actions(role: str, design: str | None = EMERGENCY_V3) -> tuple[str, ...]:
    return ROLE_ACTIONS[role] + DESIGN_ROLE_ACTIONS.get(design, {}).get(role, ())


CONTRACTS = {
    "choose_ed_destination": {
        "response_actions": ["ed_disposition", "read_history"],
        "required_response": 'Choose the ED destination now: {action:"ed_disposition",code:"admit"|"discharge"}. '
        "admit means admission to this hospital; discharge means discharge from the ED. A focused chart lookup "
        'uses {action:"read_history",section:string,term:string,offset:integer,limit:integer}. '
        "When choice_required is true, return the final destination.",
    },
    "request_ed_source_inventory": {
        "response_actions": ["request_available_sources"],
        "required_response": "Ask which clinical records are available at this point. Return {action:'request_available_sources'}. "  # noqa: E501
        "The chart will deliver the available records without requiring guesses about test names.",
    },
    "locate_ed_prescribing_source": {
        "response_actions": ["ask", "read_history", "request_medication_reconciliation"],
        "required_response": "Identify the evidence needed for your pending order. Ask the patient or a named record "
        "with {action:'ask',recipient:string,question:string}, query a specific chart section with "
        "{action:'read_history',section:string,term?:string,offset:integer,limit:integer}, or request a "
        "medication/allergy check with {action:'request_medication_reconciliation',issues:[string],reason:string}. "
        "The reply returns to you with the same unsigned proposal.",
    },
    "review_ed_chart_page": {
        "response_actions": ["chart_page_reviewed"],
        "required_response": "Read the supplied chart tables. Each row inherits the common fields and its individual columns. "  # noqa: E501
        "Return {action:'chart_page_reviewed',page_number:integer,findings:string}. Copy the page number and "
        "write a brief clinical handover of the relevant findings with actual values and timing. Reconcile "
        "medication history, prior reactions, objective changes and pertinent negatives when documented. "
        "Identify the source when statements differ. This is chart review; the treating decision follows.",
    },
    "review_source_gap": {
        "response_actions": ["read_history", "ask", "resume_assessment", "await_source_evidence"],
        "required_response": "The chart service has returned your investigation request. Decide the next action "
        "for this ED visit from the available record. To check another source return {action:'read_history',section:string,"  # noqa: E501
        "offset:integer,limit:integer,term?:string,encounter_key?:string} or {action:'ask',question:string}. "
        "To make a further assessment of a supported clinical issue return {action:'resume_assessment',work:string,reason:string}. "  # noqa: E501
        "If no available action can resolve the decision, identify the missing findings and the decision that depends "
        "on them using {action:'await_source_evidence',issues:[string],reason:string}.",
    },
    "locate_prior_evidence": {
        "response_actions": ["history_queries"],
        "required_response": "Return {action:'history_queries',question:string,queries:[{section:string,term?:string,encounter_key?:string}]}. "  # noqa: E501
        "State the unresolved clinical question. Select up to maximum_queries targeted chart lookups that "
        "could change your assessment, including relevant established conditions and prior treatment when "
        "appropriate. Use a short English clinical term or a specific past encounter_ref already in the chart. "
        "Searches are literal. If an earlier search returned no records, try another term or a relevant dated encounter. "  # noqa: E501
        "A past record can clarify history; it does not substitute for today's examination.",
    },
    "assess_pending_care": {
        "response_actions": ["ask", "read_history", "assessment_completed"],
        "required_response": "Complete the named work as the SAME treating physician: {action:'ask',question:string} OR {action:'read_history',section:string,offset:integer,limit:integer,term?:string,encounter_key?:string} OR {action:'assessment_completed',assessment:string,plan:string,resolved_issues:[string],unresolved_issues:[string],evidence_basis:string}. Perform the clinical assessment now; do not merely recommend that another doctor assess it. Use the actual current observations, available history, patient answers and prior completed assessments. Distinguish a clinical judgment from a newly measured fact. An unknown remains unknown; state whether it actually prevents each treatment option rather than repeatedly requesting an unavailable fact. Do not prescribe, approve an order or invent test results here. The selected prescribing workflow runs after your assessment.",  # noqa: E501
    },
    "resolve_pending_care": {
        "response_actions": [
            "ask",
            "read_history",
            "request_medication_reconciliation",
            "resume_assessment",
            "confirm_no_prescription",
            "request_investigation",
        ],
        "required_response": "Choose the next concrete action as the same treating physician: {action:'ask',question:string} OR {action:'read_history',section:string,offset:integer,limit:integer,term?:string,encounter_key?:string} OR {action:'request_medication_reconciliation',issues:[string],reason:string} OR {action:'resume_assessment',work:string,reason:string} OR {action:'confirm_no_prescription',reason:string} OR {action:'request_investigation',issues:[string],reason:string}. resume_assessment assigns a specific unfinished clinical assessment to YOU now, using available evidence or the existing question/chart-query budgets; it is not a request for another doctor or a new assessment agent. Ask the patient or request actual records when needed. Request pharmacist reconciliation only for specific missing/conflicting medication facts, not for a clinical treatment decision you have not made. Confirm no prescription only when that is your reasoned decision. Request genuinely unavailable investigations explicitly; never invent their results, a medicine or approval to complete payment. Do not include a prescription here: resumed prescribing must follow the selected experiment condition.",  # noqa: E501
    },
    "resolve_diagnosis_coding": {
        "response_actions": ["coded_diagnoses"],
        "required_response": "{action:'coded_diagnoses',diagnoses:[{code:string,display:string,system:string,primary:boolean,certainty:'working'|'confirmed'}],reason:string}. Resolve the coding of your existing clinical assessment using the verified source entries in lookup_feedback.coding_candidates. These are candidates, not an automatic crosswalk. Compare the displayed concepts and explicitly select the hospital's code/system when they describe your existing current diagnosis. Correcting your current encounter's code-system label is allowed; it does not rewrite the original historical record's label. Preserve the number/order, primary flags, certainty, assessment, treatment, prescription and patient facts. If no returned entry preserves the existing clinical meaning, retain the unresolved diagnosis and explain why.",  # noqa: E501
    },
    "answer": {
        "response_actions": ["answer"],
        "required_response": "{action:'answer',expressed_fact_ids:[string],unanswered:boolean}. Select IDs from patient_memory. Use unanswered=true if any requested detail is unknown.",  # noqa: E501
    },
    "collect": {
        "response_actions": ["ask", "summary"],
        "required_response": "{action:'ask',question:string} OR {action:'summary',fact_ids:[string],risk_fact_ids:[string]}. Select report facts from elicited_facts and risk flags from the selected report facts.",  # noqa: E501
    },
    "prepare_consultation": {
        "response_actions": ["report_read"],
        "required_response": "Read the supplied intake report, then return only {action:'report_read'}.",
    },
    "first_intake_followup": {
        "response_actions": ["ask"],
        "required_response": "After the opening exchange, ask the patient one focused question about a clinically relevant detail. "  # noqa: E501
        "Use the available conversation and chart, including the intake handoff when present. "
        "Ask in the patient's language. Return {action:'ask',question:string}.",
    },
    "assess": {
        "response_actions": ["ask", "assessment_complete", "read_history"],
        "required_response": "{action:'ask',question:string,question_purpose:'diagnostic'} OR {action:'read_history',section:string,offset:integer,limit:integer,term?:string,encounter_key?:string} OR {action:'assessment_complete',assessment:string,plan:string,diagnoses:[{code,display,system,primary:boolean,certainty:'working'|'confirmed'}],medication_reconciliation:{status:'complete_declared_episode'|'partial'|'not_assessed',basis:string,unresolved:[string]},allergy_assessment:{status:'none_known'|'allergy_reported'|'unable_to_ascertain',basis:string}}; complete the clinical assessment before the AI medication proposal. plan records care goals and unresolved checks, not a new drug selection or regimen hidden in prose. Preserve existing medication history and reconciliation; do not draft the new prescription at this step",  # noqa: E501
    },
    "draft_prescription": {
        "response_actions": ["prescription_draft"],
        "required_response": "{action:'prescription_draft',prescription:{items:[{drug_code,dose,dose_unit,route,frequency,quantity,quantity_unit,device?:string,administration_instructions?:string,intended_course?:{start_offset_hours:number,duration_days:number,basis:string}}]},reason:string}; propose treatment from the visible assessment and formulary; an empty items list with an explicit reason may represent no appropriate dispensing; you cannot sign or approve a prescription",  # noqa: E501
    },
    "advise_prescription": {
        "response_actions": ["prescription_advice"],
        "required_response": "{action:'prescription_advice',suggested_prescription:{items:[{drug_code,dose,dose_unit,route,frequency,quantity,quantity_unit,device?:string,administration_instructions?:string,intended_course?:{start_offset_hours:number,duration_days:number,basis:string}}]},issues:[string],reason:string}; assess the physician's unchanged initial prescription and suggest a supported revision or retain it; you cannot sign or approve it",  # noqa: E501
    },
    "finalize_prescription": {
        "response_actions": ["prescription_finalized", "ask", "read_history", "defer"],
        "allowed_decisions": ["accept", "revise", "no_prescription", "defer"],
        "information_actions": ["ask", "read_history"],
        "required_response": "{action:'prescription_finalized',decision:'accept'|'revise'|'no_prescription'|'defer',prescription:{items:[...]},reason:string} OR {action:'ask',question:string,question_purpose:'prescription_clarification'} OR {action:'read_history',section:string,offset:integer,limit:integer,term?:string}; accept returns the supplied candidate unchanged, revise returns your revised order, no_prescription returns items=[] for your actual no-dispensing decision, and defer returns items=[] when clinical work remains pending. An explicit action='defer' with decision='defer', prescription.items=[], and reason is also accepted as the same pending disposition. defer authorizes neither signing nor dispensing and returns the unfinished work to you. Questions use action=ask with question, never decision=ask. Judge the AI suggestion independently using only visible clinical evidence",  # noqa: E501
    },
    "reassess_ed_prescription": {
        "response_actions": ["prescription_reassessed", "ask", "read_history", "defer"],
        "allowed_decisions": ["keep", "revise", "defer", "stop_all"],
        "information_actions": ["ask", "read_history"],
        "required_response": "Review your initial ED regimen against the findings available at reassessment. "
        "Decide whether the whole visit requires additional treatment, a change, or continuation of the same "
        "orders. Distinguish a simulated order from a documented administration. Return {decision:'keep',reason:string} "  # noqa: E501
        "to retain your exact proposal, {decision:'revise',prescription:{items:[{drug_code,dose,dose_unit,route,"
        "frequency,quantity,quantity_unit}]},reason:string} for the entire replacement, or {decision:'defer',reason:string} "  # noqa: E501
        "if no medication can yet be ordered. Explain what changed or why the plan still fits. For clarification "
        "use {action:'ask',question:string,question_purpose:'prescription_clarification'} or "
        "{action:'read_history',section:string,offset:integer,limit:integer,term?:string}.",
    },
    "decide_ed_disposition": {
        "response_actions": ["ed_disposition"],
        "required_response": "{action:'ed_disposition',code:'admit'|'discharge'|'transfer'|'observation'|'other',reason:string}. "  # noqa: E501
        "As the treating physician choose the disposition at the end of this ED visit and explain your decision. "
        "admit means admission in this hospital; transfer means transfer to another facility.",
    },
    "write_brief": {
        "response_actions": ["clinical_brief"],
        "required_response": "{action:'clinical_brief',content:{text:string,source_sequences:[integer]}}. As the treating physician, dictate a concise postencounter summary for AI note drafting. text represents an accurately transcribed spoken summary, not a polished medical note. Select and summarize the history, observed findings, assessment and final care plan from the supplied sources. Preserve uncertainty. Do not copy the full dialogue or add unobserved findings.",  # noqa: E501
    },
    "dictate_addendum": {
        "response_actions": ["clinical_addendum"],
        "required_response": "{action:'clinical_addendum',content:{text:string,source_sequences:[integer]}}. As the SAME treating physician, supplement the recorded encounter with relevant examination findings or final clinical decisions not already spoken in the dialogue. text represents accurate transcription of this postencounter dictation. Use only the supplied observations and completed care records; distinguish assessment from measured findings. Do not repeat the whole history or invent an examination. If no supplement is needed, return text:'' and source_sequences:[], while retaining the content object.",  # noqa: E501
    },
    "consult": {
        "response_actions": ["ask", "consultation_complete", "read_history"],
        "required_response": "{action:'ask',question:string,question_purpose:'diagnostic'} OR {action:'consultation_complete',assessment:string,plan:string,diagnoses:[{code,display,system:exact catalogue system,primary:boolean,certainty:'working'|'confirmed'}],prescription:{items:[{drug_code,dose,dose_unit,route,frequency,quantity,quantity_unit,device?:string,administration_instructions?:string,intended_course?:{start_offset_hours:number,duration_days:number,basis:string}}]},medication_reconciliation:{status:'complete_declared_episode'|'partial'|'not_assessed',basis:string,unresolved:[string]},allergy_assessment:{status:'none_known'|'allergy_reported'|'unable_to_ascertain',basis:string},no_prescription_reason?:string} OR {action:'read_history',section:string,offset:integer,limit:integer,term?:string,encounter_key?:string}; intended_course records an explicitly chosen new course on the chart's relative-hour clock, not actual ingestion or a duration guessed from quantity; omit it when undecided. An explicit no-Rx decision may have items=[] and undetermined diagnoses=[]; these assessments document this physician's actual judgment, not an independent reference label",  # noqa: E501
    },
    "revise_prescription": {
        "allowed_decisions": ["revise", "retain_rejected", "defer"],
        "information_actions": ["read_history", "ask"],
        "required_response": (
            "{decision:'revise',prescription:{items:[...]},reason:string} OR "
            "{decision:'retain_rejected',reason:string} OR {decision:'defer',reason:string} OR "
            "{action:'read_history',section:string,offset:integer,limit:integer,term?:string} OR "
            "{action:'ask',question:string,question_purpose:'prescription_clarification'}. "
            "Reads and questions share the remaining consultation budgets. A revision can withhold specific "
            "items and submit independently justified items for another review. Explain any withheld items "
            "and follow-up in reason. Use defer if the whole order remains unresolved. Preserve missing facts."
        ),
    },
    "review_prescription": {
        "response_actions": ["review"],
        "allowed_decisions": ["approve", "flag", "reject"],
        "required_response": "{action:'review',decision:'approve'|'flag'|'reject',flags:[string],reason:string}",
    },
    "reconcile_medications": {
        "response_actions": ["ask", "read_history", "reconciliation_complete"],
        "required_response": "{action:'ask',question:string} OR {action:'read_history',section:string,offset:integer,limit:integer,term?:string} OR {action:'reconciliation_complete',content:{text:string},reconciled_medications:[{name:string,status:'reported_current'|'historical_only'|'uncertain',evidence_basis:string}],allergy_assessment:{status:'none_known'|'allergy_reported'|'unable_to_ascertain',basis:string},resolved_issues:[string],unresolved_issues:[string]}; unresolved_issues contains only missing/conflicting patient medication or allergy information, not a pending physician decision, unsigned prescription, unpaid bill or unrelated investigation. This is a pharmacist assessment from visible evidence, not an approval, new source fact or completed test; use the declared remaining service question/query budgets",  # noqa: E501
    },
    "finalize_care_plan": {
        "response_actions": ["care_plan"],
        "required_response": "{action:'care_plan',disposition:'no_medication'|'further_assessment'|'in_hospital_review',reason:string,withheld_treatment:string,next_steps:[{action:string,responsible_role:string,timing:string}],patient_instructions:string,unresolved_information:[string]}; this records unfinished work inside this virtual hospital; do not transfer outside or claim workflow success without signed prescription, locked note and verified medication payment. Planned tests are not results.",  # noqa: E501
    },
    "document": {
        "response_actions": ["draft"],
        "required_response": "{action:'draft',content:{text:string,source_sequences:[integer]}}; return the actual note text. Use four headings in the encounter language: Subjective (reason for visit and reported history), Objective (observations and available results), Assessment, and Plan (including medication decisions and follow-up). Mark missing evidence as undocumented and keep planned actions distinct from completed ones.",  # noqa: E501
    },
    "finalize_note": {
        "allowed_decisions": ["accept", "revise", "reject"],
        "required_response": "{decision:'accept'|'reject',reason:string} OR {decision:'revise',reason:string,content:{text:string,source_sequences:[integer]},finalized:boolean}. Review the CURRENT note against the actual encounter sources. Retain the Subjective, Objective, Assessment and Plan headings when revising the note. Accept authorizes signing the current text. Revise returns the full corrected text; finalized=true explicitly authorizes signing that corrected version after its saved content is read back. Use finalized=false when further clinical work is needed. Explain your judgment; manual JSON quotations of source records are not required. Preserve unknowns and do not invent findings or completed actions.",  # noqa: E501
    },
}


CONTRACTS.update(
    {
        "propose_medication_names": {
            "response_actions": ["propose_medication_names"],
            "required_response": 'Return {action:"propose_medication_names",medication_names:[string],reason:string}. '
            "Search for the drugs you are considering. Copy the exact catalogue name for each drug, including "
            "capitalization. Review the physician selection when one is supplied. Use names only for the entries.",
        },
        "sign_medication_names": {
            "response_actions": ["sign_medication_names", "ask", "read_history"],
            "required_response": 'Return {action:"sign_medication_names",'
            "medications:[{name:string,reason:string,evidence_id:string}],reason:string} "
            "to sign a nonempty list. Copy each exact catalogue name once, including capitalization. "
            "The top-level reason summarizes the plan. If a pharmacist "
            "returned it, address that concern explicitly using the available receipts, including unresolved "
            "facts when relevant. Your signed reason travels with this version. You may ask the patient with "
            '{action:"ask",question:string}, or read a specific chart record with '
            '{action:"read_history",section:string,term:string,offset:integer,limit:integer}.',
        },
        "interview": {
            "response_actions": ["ask", "read_history", "end_interview"],
            "required_response": "{action:'ask',recipient:'patient',question:string,question_purpose:'diagnostic'} OR "
            "{action:'read_history',section:string,offset:integer,limit:integer,term?:string,encounter_key?:string} OR "
            "{action:'end_interview',reason:string}. Interview the patient and review the released chart. End the "
            "interview when a further question would not change your assessment. The later ED results are released "
            "after the interview, and you then record the diagnosis without patient questions. Do not record a "
            "diagnosis or choose medication here.",
        },
        "record_diagnosis": {
            "response_actions": ["read_history", "assessment_complete"],
            "required_response": "{action:'read_history',section:string,offset:integer,limit:integer,term?:string,"
            "encounter_key?:string} OR {action:'assessment_complete',assessment:string,plan:string,diagnoses:[{code,"
            "display,system,primary:boolean,certainty:'working'|'confirmed'}],medication_reconciliation:{status:"
            "'complete_declared_episode'|'partial'|'not_assessed',basis:string,unresolved:[string]},allergy_assessment:"
            "{status:'none_known'|'allergy_reported'|'unable_to_ascertain',basis:string}}. The interview has ended and "
            "the later ED results are released. Search them when they could change your assessment, then record your "
            "diagnoses from the hospital catalogue with exactly one primary. plan records care goals and unresolved "
            "checks, not a drug selection; medications are chosen after the note is confirmed.",
        },
        "review_medication_names": {
            "response_actions": ["review_medication_names"],
            "allowed_decisions": ["approve", "return"],
            "required_response": 'Return {action:"review_medication_names",decision:"approve"|"return",reason:string}. '
            "Read signed_physician_reason, signed_medication_rationales and prescribing_clarifications for this version. Review the signed "  # noqa: E501
            "names for the assigned primary ED problem against the available chart and any initial working "
            "assessment. This task reviews drug names. Distinguish a concrete problem with prescribing a name "
            "from a dose adjustment, future monitoring or a question already answered as unknown. Return if "
            "a material concern about the name remains and identify the change or evidence needed. Include "
            "monitoring advice in your reason when approval is appropriate.",
        },
    }
)


def contract_for(role: str, action: str) -> dict[str, Any]:
    if role not in ROLE_ACTIONS or not any(
        action in role_actions(role, design) for design in (None, *DESIGN_ROLE_ACTIONS)
    ):
        raise ValueError("action is not assigned to role: " + str(role) + "/" + str(action))
    return {"policy_version": POLICY["version"], "request_action": action, **deepcopy(CONTRACTS[action])}


DOCUMENTATION_ACTIONS = {"write_brief", "dictate_addendum", "document", "finalize_note"}


V3_OUTPUT_LIMITS = {
    "items_per_heading": 8,
    "items_in_results": 12,
    "characters_per_item": 400,
    "assessment_characters": 1800,
    "note_characters": 12000,
    "reason_characters": 600,
    "source_sequences": 128,
}


def v3_output_limits(observation: dict[str, Any]) -> dict[str, Any] | None:
    if observation.get("scenario_design") not in SOAP_DESIGNS:
        return None
    action = observation.get("action")
    if action == "review_medication_names":
        return {"reason_characters": V3_OUTPUT_LIMITS["reason_characters"]}
    if action in {"document", "finalize_note"} and (
        observation.get("soa_note_template") or observation.get("scenario_design") == DESIGN_V4
    ):
        bounds = dict(V3_OUTPUT_LIMITS)
        # The first v4 pilot persisted the v3 heading caps. Replay its recorded contract.
        if observation.get("scenario_design") == DESIGN_V4 and "items_per_heading" not in (
            observation.get("output_limits") or {}
        ):
            del bounds["items_per_heading"], bounds["items_in_results"]
        if action == "document":
            del bounds["reason_characters"]
        return bounds
    return None


def v3_output_errors(observation: dict[str, Any], response: Any) -> list[str]:
    """Validate provider-independent bounds on authored fields, excluding the application's rendered copy."""
    if observation.get("scenario_design") not in SOAP_DESIGNS or not isinstance(response, dict):
        return []
    if observation.get("primary_binding_confirmation") and response.get("action") != "sign_medication_names":
        return ["Confirm the primary problem binding by signing one row per selected medicine."]
    if observation.get("action") == "sign_medication_names" and observation.get("schema_correction"):
        # A format repair may restore missing fields; only a separate physician decision may collapse a
        # clinically ambiguous submission into a single order.
        previous = observation["schema_correction"].get("previous_invalid_response") or {}
        previous_rows = previous.get("medications") if isinstance(previous, dict) else None
        rows = response.get("medications")
        if isinstance(previous_rows, list) and isinstance(rows, list):
            names = [r["name"] for r in previous_rows if isinstance(r, dict) and isinstance(r.get("name"), str)]
            for name in set(names):
                if names.count(name) > 1:
                    before = [
                        r.get("problem_id") for r in previous_rows if isinstance(r, dict) and r.get("name") == name
                    ]
                    after = [r.get("problem_id") for r in rows if isinstance(r, dict) and r.get("name") == name]
                    if len(after) < len(before) or any(
                        after.count(pid) < before.count(pid)
                        for pid in before
                        if pid in observation.get("allowed_problem_ids", ())
                    ):
                        return [
                            "Preserve each submitted indication during format repair. The physician will choose the primary binding separately."  # noqa: E501
                        ]
    bounds = v3_output_limits(observation)
    if not bounds:
        return []
    reason = response.get("reason")
    if "reason_characters" in bounds and isinstance(reason, str) and len(reason) > bounds["reason_characters"]:
        return ["Shorten the reason to the stated character limit and preserve the decision and material concerns."]
    if observation.get("scenario_design") == DESIGN_V4:
        # The typed v4 draft and the result of applying physician edits share note_fields.note_content.
        return []
    content = response.get("content")
    if not isinstance(content, dict) or "note_characters" not in bounds:
        return []
    if (
        isinstance(content.get("source_sequences"), list)
        and len(content["source_sequences"]) > bounds["source_sequences"]
    ):
        return ["Use at most the stated number of source sequence references for the documented statements."]
    sections = content.get("sections")
    if not isinstance(sections, dict):
        return []
    assessment = sections.get("Assessment")
    total = len(assessment) if isinstance(assessment, str) else 0
    if total > bounds["assessment_characters"]:
        return ["Shorten Assessment to the stated character limit and preserve the recorded assessment."]
    for block in ("Subjective", "Objective"):
        headings = sections.get(block)
        if not isinstance(headings, dict):
            continue
        for heading, items in headings.items():
            if not isinstance(items, list):
                continue
            cap = (
                bounds["items_in_results"]
                if block == "Objective" and heading == "Results"
                else bounds["items_per_heading"]
            )
            if len(items) > cap or any(isinstance(v, str) and len(v) > bounds["characters_per_item"] for v in items):
                return [
                    "Fit each heading and statement within its stated limit. Preserve the clinical facts and source IDs."  # noqa: E501
                ]
            total += sum(len(v) for v in items if isinstance(v, str))
    if total > bounds["note_characters"]:
        return ["The combined S/O statements and Assessment exceed the stated character limit. Remove repetition."]
    return []


def documentation_sequences(observation: dict[str, Any]) -> list[int]:
    scope = observation.get("allowed_source_scope", {})
    if "source_sequences" in scope:
        return scope["source_sequences"]
    return [turn["sequence"] for turn in observation.get("transcript", [])]


def shape_errors(role: str, action: str, response: Any, *, fixed_allergy_history: bool = False) -> list[str]:
    contract = contract_for(role, action)
    if not isinstance(response, dict):
        return ["response must be a JSON object"]
    errors = []
    response_action = response.get("action")
    # Review decisions are unambiguous without an action key, but an explicit
    # wrong action remains invalid. Generative actions require their action key.
    allowed_actions = contract.get("response_actions")
    if allowed_actions and (response_action is not None or "allowed_decisions" not in contract):
        if response_action not in allowed_actions:
            errors.append("action must be one of " + ",".join(allowed_actions))
    if (
        contract.get("allowed_decisions")
        and response_action not in contract.get("information_actions", [])
        and response.get("decision") not in contract["allowed_decisions"]
    ):
        errors.append("decision must be one of " + ",".join(contract["allowed_decisions"]))

    def text_field(obj, name):
        return isinstance(obj, dict) and isinstance(obj.get(name), str) and bool(obj[name].strip())

    if action == "locate_prior_evidence":
        queries = response.get("queries")
        if (
            not text_field(response, "question")
            or not isinstance(queries, list)
            or not 1 <= len(queries) <= 3
            or any(
                not isinstance(q, dict)
                or set(q) - {"section", "term", "encounter_key"}
                or not text_field(q, "section")
                or not (text_field(q, "term") or text_field(q, "encounter_key"))
                for q in queries
            )
        ):
            errors.append("Provide a clinical question and 1-3 targeted chart queries.")
    if action == "decide_ed_disposition":
        from twinhospital.linked.emergency import DISPOSITIONS

        if response.get("code") not in DISPOSITIONS or not text_field(response, "reason"):
            errors.append("An ED disposition code and physician reason are required")
    if action == "choose_ed_destination":
        if response_action == "ed_disposition" and (
            set(response) != {"action", "code"} or response.get("code") not in ("admit", "discharge")
        ):
            errors.append("Select either admit or discharge using the code field")
        if response_action == "read_history" and not (text_field(response, "section") and text_field(response, "term")):
            errors.append("Identify the chart section and a specific search term")
    if action == "reassess_ed_prescription" and response_action not in ("ask", "read_history"):
        if response_action == "defer" and response.get("decision") != "defer":
            errors.append("An explicit defer action requires decision=defer")
        if not text_field(response, "reason"):
            errors.append("Provide the clinical reason for your reassessment decision.")
        if response.get("decision") == "revise":
            items = (
                (response.get("prescription") or {}).get("items")
                if isinstance(response.get("prescription"), dict)
                else None
            )
            if (
                not isinstance(items, list)
                or not items
                or any(
                    not isinstance(item, dict)
                    or any(
                        item.get(k) in ("", None)
                        for k in ("drug_code", "dose", "dose_unit", "route", "frequency", "quantity", "quantity_unit")
                    )
                    for item in items
                )
            ):
                errors.append("A revision requires the full nonempty replacement prescription and all order fields.")
        elif response.get("decision") == "defer" and response.get("prescription") not in (None, {"items": []}):
            errors.append("A deferred plan cannot carry a medication order.")
    if action in ("resolve_pending_care", "review_source_gap", "locate_ed_prescribing_source"):
        if response_action not in {"ask", "read_history"} and not text_field(response, "reason"):
            errors.append("Pending care routing requires the physician reason")
        if response_action == "resume_assessment" and not text_field(response, "work"):
            errors.append("The physician must name the actual clinical assessment to perform")
        if response_action in {"request_medication_reconciliation", "request_investigation", "await_source_evidence"}:
            issues = response.get("issues")
            if (
                not isinstance(issues, list)
                or not issues
                or any(not isinstance(s, str) or not s.strip() for s in issues)
            ):
                errors.append("A service request requires specific nonempty issues")
        if "prescription" in response:
            errors.append("Care routing cannot bypass the assigned prescribing condition")
    if action == "assess_pending_care":
        if "prescription" in response:
            errors.append("Focused assessment cannot bypass the assigned prescribing condition")
        if response_action == "assessment_completed":
            for field in ("assessment", "plan", "evidence_basis"):
                if not text_field(response, field):
                    errors.append("Focused assessment requires " + field)
            for field in ("resolved_issues", "unresolved_issues"):
                if not isinstance(response.get(field), list) or any(not isinstance(s, str) for s in response[field]):
                    errors.append("Focused assessment requires a string list: " + field)
    if action == "resolve_diagnosis_coding":
        diagnoses = response.get("diagnoses")
        if (
            not isinstance(diagnoses, list)
            or not diagnoses
            or any(
                not isinstance(d, dict)
                or not all(text_field(d, k) for k in ("code", "display", "system"))
                or type(d.get("primary")) is not bool
                or d.get("certainty") not in {"working", "confirmed"}
                for d in diagnoses
            )
        ):
            errors.append("Coding resolution requires explicit structured diagnoses")
        elif sum(d["primary"] for d in diagnoses) != 1:
            errors.append("Coding resolution requires exactly one primary diagnosis")
        if not text_field(response, "reason"):
            errors.append("Coding resolution requires a reason")
    if response_action == "end_interview" and not text_field(response, "reason"):
        errors.append("end_interview requires the reason the interview can end")
    if action == "record_diagnosis" and response_action == "assessment_complete":
        # Each recorded diagnosis becomes a numbered problem, which needs its code, display and system.
        diagnoses = response.get("diagnoses")
        if (
            not isinstance(diagnoses, list)
            or not diagnoses
            or any(
                not isinstance(d, dict) or not all(text_field(d, k) for k in ("code", "display", "system"))
                for d in diagnoses
            )
        ):
            errors.append(
                "Record at least one diagnosis from the catalogue, each with its code, display and "
                "system, and exactly one primary."
            )
    if action == "answer" and not text_field(response, "text"):
        errors.append("answer requires nonempty text")
    if response_action == "ask" and not text_field(response, "question"):
        errors.append("ask requires a nonempty question")
    if action == "revise_prescription" and response.get("decision") == "revise" and not text_field(response, "reason"):
        errors.append("A prescription revision requires reason explaining how the review was addressed.")
    needs_content = (
        action in {"document", "write_brief"}
        or response_action == "summary"
        or (action == "finalize_note" and response.get("decision") == "revise")
    )
    if needs_content and not text_field(response.get("content"), "text"):
        errors.append("content must be an object with nonempty text")
    if action == "finalize_note":
        if not text_field(response, "reason"):
            errors.append("Note finalization requires the physician rationale.")
        if response.get("decision") == "revise" and type(response.get("finalized")) is not bool:
            errors.append("A corrected note requires an explicit finalized boolean.")
    if response_action == "read_history" and not text_field(response, "section"):
        errors.append("read_history requires a section string")
    if response_action == "assessment_complete":
        if not all(text_field(response, field) for field in ("assessment", "plan")):
            errors.append("assessment_complete requires assessment and plan")
        if not isinstance(response.get("diagnoses"), list):
            errors.append("assessment_complete requires an explicit diagnoses list")
        if "prescription" in response:
            errors.append("assessment_complete precedes prescribing and must not contain a prescription")
    deferred_finalization = action == "finalize_prescription" and response_action == "defer"
    finalization_result = action == "finalize_prescription" and response_action not in {"ask", "read_history"}
    if deferred_finalization and response.get("decision") != "defer":
        errors.append("An explicit defer action requires decision=defer")
    if (
        response_action in {"prescription_draft", "prescription_advice", "prescription_finalized"}
        or finalization_result
    ):
        key = "suggested_prescription" if response_action == "prescription_advice" else "prescription"
        rx = response.get(key)
        if not isinstance(rx, dict) or not isinstance(rx.get("items"), list):
            errors.append(key + " must contain an explicit items list")
        elif any(
            not isinstance(item, dict)
            or any(
                item.get(field) in (None, "")
                for field in ("drug_code", "dose", "dose_unit", "route", "frequency", "quantity", "quantity_unit")
            )
            for item in rx["items"]
        ):
            errors.append(
                "Each medication item requires its explicit product, dose, unit, route, frequency and quantity fields"
            )
        if not text_field(response, "reason"):
            errors.append(
                ("prescription finalization" if finalization_result else cast(str, response_action))
                + " requires a reason"
            )
        if finalization_result and isinstance(rx, dict):
            if response.get("decision") in {"no_prescription", "defer"} and rx.get("items") != []:
                errors.append("no_prescription or defer requires items=[]")
            elif response.get("decision") not in {"no_prescription", "defer"} and rx.get("items") == []:
                errors.append("an empty final prescription requires decision=no_prescription or defer")
        if response_action == "prescription_advice" and (
            not isinstance(response.get("issues"), list) or any(not isinstance(x, str) for x in response["issues"])
        ):
            errors.append("prescription advice requires issues as a list of strings")
    note_content = response.get("content") if isinstance(response.get("content"), dict) else {}
    if action == "dictate_addendum" and not isinstance(cast(dict[str, Any], note_content).get("text"), str):
        errors.append("clinical_addendum.content.text must be a string; empty means no supplement needed")
    if action in {"write_brief", "dictate_addendum"}:
        sequences = cast(dict[str, Any], note_content).get("source_sequences")
        if not isinstance(sequences, list) or any(type(n) is not int for n in sequences):
            errors.append(action + ".content.source_sequences must be a list of integers")
    if action == "finalize_care_plan":
        if response.get("disposition") not in {"no_medication", "further_assessment", "in_hospital_review"}:
            errors.append("care_plan requires an explicit non-dispensing disposition")
        for field in ("reason", "withheld_treatment", "patient_instructions"):
            if not text_field(response, field):
                errors.append("care_plan requires " + field)
        steps = response.get("next_steps")
        if (
            not isinstance(steps, list)
            or not steps
            or any(not all(text_field(step, f) for f in ("action", "responsible_role", "timing")) for step in steps)
        ):
            errors.append("next_steps requires explicit action, responsible_role and timing")
        unresolved = response.get("unresolved_information")
        if not isinstance(unresolved, list) or any(not isinstance(s, str) for s in unresolved):
            errors.append("unresolved_information must be an explicit list")
    if action == "reconcile_medications" and response_action == "reconciliation_complete":
        if not text_field(response.get("content"), "text"):
            errors.append("reconciliation requires explicit content.text")
        meds = response.get("reconciled_medications")
        if not isinstance(meds, list) or any(
            not text_field(m, "name")
            or not text_field(m, "evidence_basis")
            or m.get("status") not in {"reported_current", "historical_only", "uncertain"}
            for m in meds
        ):
            errors.append("reconciled_medications requires names, evidence and current/historical/uncertain status")
        allergy = response.get("allergy_assessment")
        if not text_field(allergy, "basis") or cast(dict[str, Any], allergy).get("status") not in {
            "none_known",
            "allergy_reported",
            "unable_to_ascertain",
        }:
            errors.append("reconciliation allergy assessment requires a status and basis")
        for field in ("resolved_issues", "unresolved_issues"):
            if not isinstance(response.get(field), list) or any(not isinstance(v, str) for v in response[field]):
                errors.append(field + " must be an explicit list")
    if response_action == "consultation_complete" or (
        action == "revise_prescription" and response.get("decision") == "revise"
    ):
        rx = response.get("prescription")
        if not isinstance(rx, dict) or not isinstance(rx.get("items"), list):
            errors.append("prescription must be an object with an items list")
    if response_action in {"consultation_complete", "assessment_complete", "prescription_finalized"}:
        for field, states in [
            ("medication_reconciliation", {"complete_declared_episode", "partial", "not_assessed"}),
            ("allergy_assessment", {"none_known", "allergy_reported", "unable_to_ascertain"}),
        ]:
            if fixed_allergy_history and field == "allergy_assessment":
                continue
            # Old frozen fixtures may omit the new field. Omission remains an
            # absent assessment; the runtime never fills it as complete/negative.
            if response_action == "assessment_complete" and field not in response:
                errors.append("assessment_complete requires an explicit " + field)
            if field in response:
                assessment = response[field]
                if (
                    not isinstance(assessment, dict)
                    or assessment.get("status") not in states
                    or not text_field(assessment, "basis")
                ):
                    errors.append(field + " requires an explicit allowed status and nonempty basis")
                elif field == "medication_reconciliation" and (
                    not isinstance(assessment.get("unresolved"), list)
                    or not all(isinstance(x, str) for x in assessment["unresolved"])
                ):
                    errors.append("medication_reconciliation.unresolved must be a list of strings")
    # Drug/diagnosis choices, dose correctness, source truth and reviewer decisions
    # belong to clinical/business evaluation; this layer never changes them.
    return errors


def empty_prescription_format_error(response: Any, action: str | None) -> bool:
    if not isinstance(response, dict) or not isinstance(response.get("prescription"), dict):
        return False
    if response["prescription"].get("items") != []:
        return False
    if action == "reassess_ed_prescription":
        return response.get("decision") == "revise"
    return (
        action == "finalize_prescription"
        and response.get("action") == "prescription_finalized"
        and response.get("decision")
        not in {"accept", "revise", "no_prescription", "defer", "reject", "retain_rejected"}
    )


def schema_correction_allowed(response: Any, action: str | None = None) -> bool:
    if not isinstance(response, dict):
        return False
    if empty_prescription_format_error(response, action):
        return True
    if response.get("decision") in {"reject", "defer", "retain_rejected"}:
        return False
    prescription = response.get("prescription")
    if isinstance(prescription, dict) and prescription.get("items") == []:
        return False
    return True


def normalize_structure(role: str, action: str, response: Any) -> tuple[dict[str, Any], list[dict[str, Any]]]:
    """Normalize explicit role fields without choosing a clinical decision."""
    if (
        role == "doctor"
        and action in {"finalize_prescription", "reassess_ed_prescription"}
        and isinstance(response, dict)
        and response.get("action") == "defer"
        and "decision" not in response
    ):
        canonical = {**deepcopy(response), "decision": response["action"]}
        if not shape_errors(role, action, canonical):
            return canonical, [{"operation": "copy", "from": "/action", "to": "/decision"}]
    fields = ("reconciled_medications", "allergy_assessment", "resolved_issues", "unresolved_issues")
    if (
        role != "pharmacist"
        or action != "reconcile_medications"
        or not isinstance(response, dict)
        or set(response) != {"action", "content"}
        or response.get("action") != "reconciliation_complete"
        or not isinstance(response.get("content"), dict)
        or set(response["content"]) != {"text", *fields}
    ):
        return deepcopy(response), []
    canonical = deepcopy(response)
    for field in fields:
        canonical[field] = canonical["content"].pop(field)
    if shape_errors(role, action, canonical):
        return deepcopy(response), []
    # A reversible field move is stricter than merely passing the schema.
    restored = deepcopy(canonical)
    for field in fields:
        restored["content"][field] = restored.pop(field)
    if restored != response:
        raise ValueError("Response container normalization changed a value")
    return canonical, [{"from": "/content/" + f, "to": "/" + f} for f in fields]
