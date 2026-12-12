"""ED artifact measures and paired comparisons using the retained encounter records."""

from collections import Counter, defaultdict
from itertools import combinations
from math import isfinite
from statistics import fmean, median, quantiles
from typing import Any, cast

from twinhospital.linked import native_pharmacy, scenario_design
from twinhospital.linked.contracts import digest
from twinhospital.linked.emergency import DESIGN_V4, DISPOSITIONS
from twinhospital.linked.medication_names import decision_names
from twinhospital.results.summarize_paid_runs import heldout_effort_plan, matched_effort_interval

# The physician records the ED diagnosis in `assess` (emergency-v1) or in `record_diagnosis` (emergency-v2).
DIAGNOSIS_ACTIONS = frozenset({"assess", "record_diagnosis"})
DIAGNOSIS_GROUPS = {
    "ICD-9-CM": {"428": "heart_failure", "486": "pneumonia", "5990": "uti"},
    "ICD-10-CM": {"E11": "type2_diabetes", "I50": "heart_failure", "J44": "copd", "J18": "pneumonia", "N390": "uti"},
}
CODE_FAMILIES = {"428", "E11", "I50", "J44", "J18"}
ELAPSED_METRICS = (
    "registration_to_consult_seconds",
    "consultation_to_candidate_elapsed_seconds",
    "prescription_resolution_elapsed_seconds",
    "documentation_elapsed_seconds",
    "draft_to_lock_seconds",
    "registration_to_signed_note_seconds",
)
STAFF_WORK_METRICS = (
    "physician_actions",
    "pharmacist_actions",
    "patient_answers_total",
    "modeled_staff_seconds",
    "modeled_physician_seconds",
    "modeled_pharmacist_seconds",
    "modeled_patient_seconds",
    "modeled_report_reading_seconds",
    "modeled_prescribing_seconds",
    "modeled_documentation_seconds",
    "api_wall_seconds",
)
ARTIFACT_RATES = (
    "initial_diagnosis_group_match",
    "draft_signed_unchanged",
    "first_submission_exact",
    "first_signature_exact",
    "draft_note_medication_agreement",
    "draft_note_disposition_agreement",
    "signed_note_medication_agreement",
    "signed_note_disposition_agreement",
)
ACTIVITY_TYPES = {
    "report_reading": "report_reading",
    "prescription_review": "pharmacist_review",
    "prescription_revision": "physician_prescription_revision",
    "brief_documentation": "physician_summary",
    "note_supplementation": "physician_summary",
    "documentation": "note_production",
}
SENSITIVITY_FRACTION = 0.5
NOTE_WORK = {
    "brief_documentation",
    "note_supplementation",
    "documentation",
    "note_review",
    "note_rework",
    "attestation",
}


def icd_system(system):
    """Read 'ICD-10-CM' from either the short name or an HL7 system URI."""
    return system.rstrip("/").rsplit("/", 1)[-1].upper() if isinstance(system, str) else None


def diagnosis_group(code, system):
    if not isinstance(code, str) or system not in DIAGNOSIS_GROUPS:
        return None
    code = "".join(c for c in code.upper() if c.isalnum())
    return next(
        (
            group
            for pattern, group in DIAGNOSIS_GROUPS[system].items()
            if code == pattern or pattern in CODE_FAMILIES and code.startswith(pattern)
        ),
        None,
    )


def compare_initial_ed_diagnosis(run, reference):
    """Read the first completed physician assessment and score its primary code."""
    assessment = next(
        (
            call["response"]
            for call in scenario_design.completed_calls(run)
            if call.get("role") == "doctor"
            and call.get("observation", {}).get("action") in DIAGNOSIS_ACTIONS
            and call.get("response", {}).get("action") == "assessment_complete"
        ),
        None,
    )
    return score_primary_diagnosis(
        None if assessment is None else assessment.get("diagnoses"), reference, assessed=assessment is not None
    )


def score_primary_diagnosis(diagnoses, reference, *, assessed=True):
    """Score a unique primary diagnosis against the source ED diagnosis; only 'scored' enters the rates."""
    source = (reference or {}).get("ed_primary_icd") or {}
    ref_code = source.get("code")
    ref_system = f"ICD-{source.get('icd_version')}-CM"
    ref_group = diagnosis_group(ref_code, ref_system)
    if ref_group is None:
        return {"status": "missing_reference" if not ref_code else "unsupported_reference"}
    if not assessed:
        return {"status": "missing_assessment"}
    primary = (
        [item for item in diagnoses if isinstance(item, dict) and item.get("primary") is True]
        if isinstance(diagnoses, list)
        else []
    )
    if len(primary) != 1 or not isinstance(primary[0].get("code"), str) or not primary[0]["code"].strip():
        return {"status": "missing_unique_primary"}
    code = primary[0]["code"]
    system = icd_system(primary[0].get("system"))
    if system not in DIAGNOSIS_GROUPS:
        return {"status": "unsupported_system"}
    group_match = diagnosis_group(code, system) == ref_group
    same_system = system == ref_system
    return {
        "status": "scored" if same_system else "different_icd_system",
        "reference": {"code": ref_code, "system": ref_system},
        "initial_primary": {"code": code, "system": system},
        "group_match": group_match,
        "exact_code_match": (
            cast(str, code).strip().upper().replace(".", "") == cast(str, ref_code).strip().upper().replace(".", "")
        )
        if same_system
        else None,
    }


def initial_ed_diagnosis_summary(rows):
    """Count group agreement across ICD systems; keep exact-code agreement within the same system."""
    comparisons = [row["initial_ed_diagnosis"] for row in rows]
    statuses = Counter(result["status"] for result in comparisons)
    group_scored = [result for result in comparisons if result["status"] in ("scored", "different_icd_system")]
    exact_scored = [result for result in comparisons if result["status"] == "scored"]
    group_matches = sum(result["group_match"] for result in group_scored)
    exact_matches = sum(result["exact_code_match"] for result in exact_scored)
    summary = {
        "status_counts": dict(statuses),
        "scored": len(group_scored),
        "group_matches": group_matches,
        "exact_code_matches": exact_matches,
        "group_agreement": group_matches / len(group_scored) if group_scored else None,
        "exact_code_agreement": exact_matches / len(exact_scored) if exact_scored else None,
        "group_only_matches": sum(result["group_match"] and not result["exact_code_match"] for result in exact_scored),
    }
    if len(exact_scored) != len(group_scored):
        summary["exact_code_scored"] = len(exact_scored)
    return summary


def compare_ed_disposition(closure, reference):
    observed = closure["disposition"]
    expected = (reference or {}).get("disposition")
    return {
        "observed": observed,
        "reference": expected,
        "match": observed == expected if expected in DISPOSITIONS else None,
    }


def disposition_summary(rows):
    values = [row["final_disposition"]["match"] for row in rows if "final_disposition" in row]
    eligible = sum(value is not None for value in values)
    matches = sum(value is True for value in values)
    return {
        "eligible": eligible,
        "matches": matches,
        "agreement": matches / eligible if eligible else None,
        "verified_without_reference": len(values) - eligible,
    }


def not_admitted_summary(rows):
    """Safety measure for an admitted ED cohort: share of completed encounters not admitted."""
    observed = [
        row["final_disposition"]["observed"]
        for row in rows
        if row.get("final_disposition", {}).get("observed") is not None
    ]
    not_admitted = sum(code != "admit" for code in observed)
    return {
        "completed": len(observed),
        "not_admitted": not_admitted,
        "not_admitted_rate": not_admitted / len(observed) if observed else None,
        "observed_dispositions": dict(Counter(observed)),
    }


def coherence_measures(run):
    """Check whether signed medication lines cite recorded problems and cover the primary problem."""
    artifacts = run.get("artifacts") or {}
    problems = artifacts.get("prescribing_problems") or []
    rationales = artifacts.get("approved_medication_rationales") or []
    allowed = {problem["problem_id"] for problem in problems}
    primary = next(
        (problem["problem_id"] for problem in problems if problem.get("primary")),
        problems[0]["problem_id"] if problems else None,
    )
    all_bound = bool(rationales) and bool(allowed) and all(row.get("problem_id") in allowed for row in rationales)
    primary_names = list(
        dict.fromkeys(row["name"] for row in rationales if primary is not None and row.get("problem_id") == primary)
    )
    return {
        "primary_problem_id": primary,
        "all_lines_bound": all_bound,
        "primary_problem_covered": bool(primary_names),
        "primary_problem_medication_names": primary_names,
    }


def coherence_summary(rows):
    measured = [row["coherence"] for row in rows if "coherence" in row]
    bound = sum(item["all_lines_bound"] for item in measured)
    covered = sum(item["primary_problem_covered"] for item in measured)
    return {
        "eligible": len(measured),
        "all_lines_bound": bound,
        "all_lines_bound_rate": bound / len(measured) if measured else None,
        "primary_problem_covered": covered,
        "primary_problem_coverage_rate": covered / len(measured) if measured else None,
    }


def note_edit_measures(run):
    """Measure whether the physician edited the first S, O and A draft before confirming it."""
    artifacts = run.get("artifacts") or {}
    versions = artifacts.get("note_versions") or []
    confirmed = artifacts.get("confirmed_soa_note") or {}
    draft_text = (versions[0].get("content") or {}).get("text") if versions else None
    confirmed_text = (confirmed.get("content") or {}).get("text")
    if not draft_text or not confirmed_text:
        return None
    unchanged = draft_text.split() == confirmed_text.split()
    if run.get("scenario_design") == DESIGN_V4:
        draft_items = versions[0]["content"]["items"]
        unchanged = unchanged and draft_items == confirmed["content"]["items"]
    version = confirmed.get("version")
    return {
        "draft_confirmed_unchanged": unchanged,
        "note_revision_count": max(0, version - 1) if isinstance(version, int) else None,
    }


def note_edit_summary(rows):
    measured = [row["note_edits"] for row in rows if row.get("note_edits") is not None]
    unchanged = sum(item["draft_confirmed_unchanged"] for item in measured)
    revised = len(measured) - unchanged
    revisions = sum(item["note_revision_count"] for item in measured if item["note_revision_count"] is not None)
    return {
        "eligible": len(measured),
        "unchanged_drafts": unchanged,
        "unchanged_draft_rate": unchanged / len(measured) if measured else None,
        "revised_drafts": revised,
        "revised_draft_rate": revised / len(measured) if measured else None,
        "total_revisions": revisions,
    }


PAPER_WORK_METRICS = (
    "physician_actions",
    "pharmacist_actions",
    "patient_reply_turns",
    "registration_to_note_lock_seconds",
    "registration_to_consultation_seconds",
    "registration_to_first_signature_seconds",
    "first_signature_to_approved_issue_seconds",
    "approved_issue_to_note_lock_seconds",
)


def operation_kind(call):
    action = call["observation"]["action"]
    response = call.get("response") or {}
    reply = response.get("action")
    if action == "prepare_consultation":
        return "read_ips" if call["observation"].get("opening_summary") else "read_intake_report"
    if reply in ("ask", "read_history", "search_formulary"):
        return {
            "ask": "ask_question",
            "read_history": "request_chart_search",
            "search_formulary": "request_formulary_search",
        }[reply]
    if action == "finalize_note" and response.get("decision") == "revise":
        return "revise_note_at_review"
    return action


def measured_operations(run):
    """Use the original operation boundaries, retained even after continuation."""
    calls = {call["sequence"]: call for call in run["calls"]}
    completed = {call["sequence"]: call for call in scenario_design.completed_calls(run)}
    intents = {}
    operations = []
    for event in run["events"]:
        if event.get("operation") in native_pharmacy.OPERATORS:
            continue
        kind = event["event"]
        source = {"event_sequence": event["sequence"]}
        if kind == "business_request_intent":
            intents[event["request_id"]] = event
            continue
        if kind == "role_call":
            call = calls[event["call_sequence"]]
            if call["status"] == "waiting_retry" and run.get("continuation", {}).get("interruptions"):
                continue
            start, end = event.get("elapsed_start_seconds"), event.get("elapsed_end_seconds")
            role, phase, status = call["role"], call["phase"], call["status"]
            accepted = completed.get(call["sequence"])
            action = operation_kind(accepted or call)
            counted = accepted is not None and role in {"doctor", "pharmacist"}
            source.update(call_sequence=call["sequence"], request_id=call.get("request_id"))
        elif kind == "business_request_outcome":
            intent = intents.pop(event["request_id"], None)
            if not intent:
                continue
            role, phase = intent["scope"]["role"], "hospital_interface"
            action = event["operation"]
            status = (
                "verified"
                if event.get("readback_verified") is True
                else "readback_unverified"
                if event["status"] == "response_observed"
                else event["status"]
            )
            end = event["elapsed_seconds"]
            start = event.get("elapsed_start_seconds")
            if start is None and scenario_design.elapsed_seconds(run, intent, event) is not None:
                start = intent["elapsed_seconds"]
            counted = role == "doctor" and action == "note.attest" and status == "verified"
            source["request_id"] = event["request_id"]
        elif kind == "fixed_opening_question_sent":
            role, phase, status, action = event["role"], event["phase"], "completed", "ask_fixed_opening"
            start, end = event.get("elapsed_start_seconds"), event.get("elapsed_end_seconds")
            counted = True
        else:
            continue
        seconds = (
            end - start
            if event.get("clock_id") == run.get("workflow_clock_id")
            and all(type(value) in (int, float) and isfinite(cast(float, value)) for value in (start, end))
            and 0 <= cast(float, start) <= cast(float, end)
            else None
        )
        operations.append(
            {
                **source,
                "role": role,
                "stage": phase,
                "operation": action,
                "status": status,
                "counts_as_role_action": counted,
                "clock_id": event.get("clock_id"),
                "start_seconds": start,
                "end_seconds": end,
                "elapsed_seconds": seconds,
            }
        )
    interrupted = set()
    for issue in run.get("continuation", {}).get("interruptions", []):
        if "operation" not in issue:
            continue
        detail = issue["operation"]
        start, end = detail["elapsed_start_seconds"], detail["elapsed_end_seconds"]
        interrupted.add(issue["request_id"])
        operations.append(
            {
                "interruption_number": issue["number"],
                "request_id": issue["request_id"],
                "role": detail["role"],
                "stage": "continuation",
                "operation": detail["name"],
                "status": "interrupted",
                "counts_as_role_action": False,
                "clock_id": run["workflow_clock_id"],
                "execution_segment": detail["execution_segment"],
                "start_seconds": start,
                "end_seconds": end,
                "elapsed_seconds": end - start,
            }
        )
    for intent in intents.values():
        if intent["request_id"] in interrupted:
            continue
        operations.append(
            {
                "event_sequence": intent["sequence"],
                "request_id": intent["request_id"],
                "role": intent["scope"]["role"],
                "stage": "hospital_interface",
                "operation": intent["operation"],
                "status": "no_recorded_outcome",
                "counts_as_role_action": False,
                "clock_id": intent.get("clock_id"),
                "start_seconds": intent["elapsed_seconds"],
                "end_seconds": None,
                "elapsed_seconds": None,
            }
        )
    return operations


def fulfilment_table(rows):
    groups = defaultdict(list)
    for row in rows:
        if row.get("fulfilment"):
            result = row["fulfilment"]
            groups[result["design"], result["pharmacy_npc"]].append(result)
    table = []
    for (design, enabled), group in sorted(groups.items()):
        completed_rows = [r for r in group if r["status"] == "completed"]
        completed = len(completed_rows)
        # A verified dispense can coexist with missing or mismatched login evidence.
        accounts = [(r.get("checks") or {}).get("writes_use_designated_accounts") for r in completed_rows]
        verified = sum(value is True for value in accounts)
        failed = sum(value is False for value in accounts)
        table.append(
            {
                "design": design,
                "pharmacy_npc": enabled,
                "closed_encounters": len(group),
                "completed": completed,
                "completed_share": completed / len(group),
                "completed_with_verified_accounts": verified,
                "completed_with_failed_account_check": failed,
                "completed_without_account_check": completed - verified - failed,
                "verified_account_share_among_completed": verified / completed if completed else None,
                "disabled": sum(r["status"] == "disabled" for r in group),
                "not_completed_reasons": dict(Counter(r["reason"] for r in group if r["status"] == "not_completed")),
                "result_sources": dict(Counter(r["source"] for r in group)),
            }
        )
    return table


def paper_work_measures(run, closure=None):
    operations = measured_operations(run)
    actions = Counter(op["role"] for op in operations if op["counts_as_role_action"])
    events = run["events"]
    if not any(e["event"] == "fixed_opening_question_sent" for e in events):
        actions["doctor"] += any(e["event"] == "standard_consultation_opening_completed" for e in events)
    patient_turns = sum(row["speaker_role"] == "patient" for row in run["artifacts"]["transcript"])
    verified = [
        e
        for e in events
        if e["event"] == "business_operation"
        and e["response"].get("readback_verified") is True
        and e["response"].get("native_effect") is True
    ]
    registration = next((e for e in verified if e["operation"] == "registration.create"), None)
    consultation = next((e for e in verified if e["operation"] == "encounter.begin_consultation"), None)
    signature = next((e for e in events if e["event"] == "medication_names_signed"), None)
    issue = lock = None
    if closure:
        issue = next(
            e
            for e in verified
            if e["operation"] == "order.attest" and e["response"]["data"].get("order_id") == closure["order_id"]
        )
        lock = next(
            e
            for e in verified
            if e["operation"] == "note.attest"
            and str(e["response"]["data"].get("document_id")) == closure["document_id"]
        )
    boundaries = [
        (registration, lock),
        (registration, consultation),
        (registration, signature),
        (signature, issue),
        (issue, lock),
    ]
    values = dict(
        zip(
            PAPER_WORK_METRICS,
            [
                actions["doctor"],
                actions["pharmacist"],
                patient_turns,
                *(scenario_design.elapsed_seconds(run, start, end) for start, end in boundaries),
            ],
            strict=True,
        )
    )
    return values, operations


def paper_work_summary(rows):
    return {
        metric: distribution(
            [row["work_and_time"][metric] for row in rows if row.get("work_and_time", {}).get(metric) is not None]
        )
        for metric in PAPER_WORK_METRICS
    }


def distribution(values):
    if not values:
        return {"n": 0, "median": None, "q1": None, "q3": None}
    lower, _, upper = quantiles(values, n=4, method="inclusive") if len(values) > 1 else [values[0]] * 3
    return {"n": len(values), "median": median(values), "q1": lower, "q3": upper}


def operation_breakdown(rows):
    by_operation = defaultdict(list)
    for row in rows:
        for operation in row.get("operations", []):
            by_operation[(operation["role"], operation["operation"])].append(operation)
    return [
        {
            "role": role,
            "operation": action,
            "attempts": len(operations),
            "counted_actions": sum(operation["counts_as_role_action"] for operation in operations),
            "elapsed_seconds": distribution(
                [op["elapsed_seconds"] for op in operations if op["elapsed_seconds"] is not None]
            ),
        }
        for (role, action), operations in sorted(by_operation.items())
    ]


def first_submission(run):
    event = scenario_design.first_review_submission(run)
    if event is None:
        return None, None, {}
    calls = run.get("calls", [])
    # The first pharmacist request carries the exact submission-time physician transcript.
    review = next(
        (
            c
            for c in calls
            if c.get("role") == "pharmacist" and c.get("observation", {}).get("action") == "review_prescription"
        ),
        None,
    )
    observation = review["observation"] if review else {}
    candidate = observation.get("prescription") or run.get("artifacts", {}).get("original_prescription")
    if not candidate or digest(candidate) != event.get("prescription_hash"):
        return None, None, {}
    return event, candidate, observation


def first_treatment_dialogue(run):
    """Use the doctor's first position, including a decision with no medication action."""
    for event in run.get("events", []):
        if event.get("event") == "consultation_completed" and "physician_dialogue_segments" in event:
            transcript = [s for s in run.get("artifacts", {}).get("transcript", []) if s.get("phase") == "consultation"]
            return transcript[: event["physician_dialogue_segments"]]
    signed = run.get("artifacts", {}).get("ed_signed_order_history", [])
    initial = next((e for e in run.get("events", []) if e["event"] == "ed_initial_order_confirmed"), {})
    sequence = initial.get("physician_call") or (signed[0].get("physician_call") if signed else None)
    call = next((c for c in run.get("calls", []) if c["sequence"] == sequence and c["role"] == "doctor"), {})
    observation = call.get("observation") or first_submission(run)[2]
    return observation.get("clinical_context", observation).get("conversation")


def note_comparisons(run, stages=None, *, closure=None):
    if closure is None and not (
        stages and stages.get("locked_ed_note_with_disposition") and stages.get("reviewed_signed_prescription")
    ):
        return {}
    if run.get("scenario_design") in scenario_design.SOAP_DESIGNS:
        # No writer authors the Plan: the draft leaves it pending, and the system writes it from the
        # approved order and disposition. Execution check 5 (locked_note_matches_record) verifies it.
        return {}
    from twinhospital.linked.emergency import note_order_disposition_check, verified_closure
    from twinhospital.linked.medication_rationale import authored_note_text

    artifacts = run["artifacts"]
    names_only = run.get("medication_names_only") is True
    if names_only:
        verified = closure if closure is not None else verified_closure(run)
        orders, disposition = verified["medication_names"], verified["disposition"]
    else:
        orders = {item["drug_code"] for item in artifacts["final_prescription"]["items"]}
        disposition = artifacts["ed_disposition"]["code"]
    versions = artifacts.get("note_versions") or []
    first = (versions[0].get("content") or {}).get("text") if versions else None
    signed = artifacts["attested_note"]["content"]["text"]
    checks = {
        name: note_order_disposition_check(
            authored_note_text(text), orders, disposition, exact_medication_names=names_only
        )
        for name, text in [("draft", first), ("signed", signed)]
        if text
    }
    if names_only and artifacts.get("ed_note_approved_order") is not None:
        # The medication list is verified at closure as an OpenHIS field.
        for check in checks.values():
            del check["medication"]
    return checks


def medication_name_process_measures(run, closure):
    """Compute process measures from a verified ED closure with a versioned name list."""
    first = run["artifacts"]["medication_name_versions"][0]
    signature = next(
        event
        for event in run["events"]
        if event["event"] == "medication_names_signed" and event["version_id"] == first["version_id"]
    )
    queries = [
        event
        for event in run["events"]
        if event["sequence"] < signature["sequence"]
        and event["event"] == "history_lookup"
        and event.get("request", {}).get("term")
    ]
    observation = next(call["observation"] for call in run["calls"] if call["sequence"] == first["physician_call"])
    prior = set(observation.get("physician_initial_medication_names", []))
    advice = set(decision_names(observation.get("medication_name_advice") or {}) or []) - prior
    first_names = set(first["medication_names"])
    note_steps = [
        a["activity_type"]
        for a in run["activities"]
        if a["role"] == "doctor" and a["stage"] == "documentation" and a["activity_type"] in NOTE_WORK
    ]
    return {
        "presign_chart_queries": len(queries),
        "presign_queries_delivering_new_records": sum(
            bool(event.get("new_record_refs")) and event.get("accepted_into_context") is True for event in queries
        ),
        "new_ai_names": len(advice),
        "new_ai_names_in_first_signature": len(advice & first_names),
        "returned_prescription_names_changed": (
            first_names != set(closure["medication_names"]) if first["review"]["decision"] == "return" else None
        ),
        "physician_note_actions": len(note_steps),
        "physician_note_rework_actions": note_steps.count("note_rework"),
    }


def medication_name_process_summary(rows):
    """Preserve the numerators and eligible denominators for each measure."""
    measured = [row["process_measures"] for row in rows]
    returned = [
        m["returned_prescription_names_changed"]
        for m in measured
        if m["returned_prescription_names_changed"] is not None
    ]
    note_counts = {}
    for field in ("medication", "disposition"):
        paired = [
            (checks["draft"][field], checks["signed"][field])
            for row in rows
            if (checks := row["note_consistency"])
            and all(field in checks.get(stage, {}) for stage in ("draft", "signed"))
        ]
        note_counts[field] = {
            "paired_notes": len(paired),
            "draft_matches": sum(draft == "match" for draft, _ in paired),
            "signed_matches": sum(signed == "match" for _, signed in paired),
            "draft_issues": sum(draft != "match" for draft, _ in paired),
            "resolved_draft_issues": sum(draft != "match" and signed == "match" for draft, signed in paired),
        }
    return {
        "verified_closures": len(rows),
        "presign_chart_queries": sum(m["presign_chart_queries"] for m in measured),
        "presign_queries_delivering_new_records": sum(m["presign_queries_delivering_new_records"] for m in measured),
        "new_ai_names": sum(m["new_ai_names"] for m in measured),
        "new_ai_names_in_first_signature": sum(m["new_ai_names_in_first_signature"] for m in measured),
        "returned_with_verified_closure": len(returned),
        "returned_prescription_names_changed": sum(returned),
        "physician_note_actions": sum(m["physician_note_actions"] for m in measured),
        "physician_note_rework_actions": sum(m["physician_note_rework_actions"] for m in measured),
        "authored_note_fields": note_counts,
    }


def artifact_measures(run, stages, reference, group, *, note_checks=None):
    artifacts = run.get("artifacts", {})
    attempts = artifacts.get("prescribing_attempts", [])
    result: dict[str, Any] = dict.fromkeys(
        (*ARTIFACT_RATES, "physician_turns_before_first_decision", "physician_turns_after_report")
    )
    source_code = (reference or {}).get("ed_primary_icd")
    if source_code and attempts and isinstance(attempts[0].get("assessment"), dict):
        source_group = diagnosis_group(source_code["code"], "ICD-" + str(source_code["icd_version"]) + "-CM")
        if source_group is not None and source_group != group:
            raise ValueError("The held-out ED diagnosis and enrollment stratum differ.")
        # The same definition and denominator as the name-based report's initial diagnosis measure.
        scored = score_primary_diagnosis(attempts[0]["assessment"].get("diagnoses"), reference)
        if scored["status"] in ("scored", "different_icd_system"):
            result["initial_diagnosis_group_match"] = scored["group_match"]

    conversation = first_treatment_dialogue(run)
    if isinstance(conversation, list):
        conversation = [s for s in conversation if s.get("phase") == "consultation"]
        doctors = [s.get("speaker_role") == "doctor" for s in conversation]
        result["physician_turns_before_first_decision"] = sum(doctors)
        read = next((e for e in run.get("events", []) if e["event"] == "preconsult_report_read"), {})
        before = read.get("physician_dialogue_segments")
        if type(before) is int and 0 <= before <= len(conversation):
            result["physician_turns_after_report"] = sum(doctors[before:])

    versions = artifacts.get("note_versions") or []
    first = (versions[0].get("content") or {}).get("text") if versions else None
    signed = ((artifacts.get("attested_note") or {}).get("content") or {}).get("text")
    if stages.get("locked_ed_note_with_disposition") and first and signed:
        result["draft_signed_unchanged"] = first.split() == signed.split()
    if note_checks is None:
        note_checks = note_comparisons(run, stages)
    for stage, check in note_checks.items():
        for field, status in check.items():
            result[f"{stage}_note_{field}_agreement"] = (
                None if status == "unrecorded" and not run.get("ed_note_reconciliation_policy") else status == "match"
            )
    return result


def _sent_record_refs(value):
    """Identify actual chart records inside a physician observation."""
    if isinstance(value, dict):
        if isinstance(ref := value.get("record_ref"), str) and isinstance(value.get("record"), dict):
            yield ref
        for item in value.values():
            yield from _sent_record_refs(item)
    elif isinstance(value, list):
        for item in value:
            yield from _sent_record_refs(item)


def prescribing_evidence(run, physician_call):
    """Bind the released chart and advisory payload to the response that was signed."""
    calls = {call["sequence"]: call for call in run["calls"] if call["sequence"] <= physician_call}
    signed = calls[physician_call]
    boundary = next(
        event["sequence"]
        for event in run["events"]
        if event["event"] == "role_call" and event["call_sequence"] == physician_call
    )
    available, delivered, read = set(), set(), set()
    inventories, receipts, chart_searches, formulary_searches = [], [], [], []
    on_demand = bool(run.get("artifacts", {}).get("physician_opening_ips"))
    complete_inventory = not on_demand
    physician_observations = [
        call["observation"]
        for call in calls.values()
        if call["role"] == "doctor" and ("response" in call or (call.get("response_parse") or {}).get("finish_reason"))
    ]
    sent_refs = {ref for observation in physician_observations for ref in _sent_record_refs(observation)}
    visible_codes = {
        product["drug_code"] for observation in physician_observations for product in observation.get("formulary", [])
    }

    for event in run["events"]:
        if event["sequence"] >= boundary:
            break
        kind = event["event"]
        if kind == "opening_ips_read":
            call = calls.get(event["physician_call"])
            if (
                call
                and call["role"] == "doctor"
                and call.get("response", {}).get("action") == "report_read"
                and digest(call["observation"].get("opening_summary")) == event["summary_hash"]
            ):
                ref = ("opening_ips", event["summary_hash"])
                delivered.add(ref)
                read.add(ref)
                receipts.append(
                    {"event_sequence": event["sequence"], "physician_call": call["sequence"], "source": "ips"}
                )
        elif on_demand and kind == "history_lookup" and event.get("request", {}).get("term"):
            returned = set(event.get("returned_refs", []))
            shown = returned & sent_refs
            delivered.update((event["section"], ref) for ref in shown)
            chart_searches.append(
                {
                    "event_sequence": event["sequence"],
                    "section": event["section"],
                    "term": event["request"]["term"],
                    "status": event["result_status"],
                    "returned_refs": sorted(returned),
                    "delivered_refs": sorted(shown),
                    "returned_without_delivery": sorted(returned - shown),
                    "accepted_into_context": event.get("accepted_into_context", False),
                }
            )
        elif kind == "formulary_searched" and event.get("role") == "doctor":
            formulary_searches.extend(
                {"query": query, "returned_product_codes": codes}
                for query, codes in zip(event["queries"], event["returned"], strict=True)
            )
        elif kind == "ed_source_inventory_requested":
            inventories.append(event["sequence"])
            sources = event.get("sources")
            if sources is None:
                complete_inventory = False
            else:
                available.update((section, ref) for section, refs in sources.items() for ref in refs)
        elif kind in {"ed_chart_page_prepared", "ed_chart_page_reviewed", "preconsult_report_read"}:
            reviewed = kind != "ed_chart_page_prepared"
            call = calls.get(event.get("physician_call") if reviewed else event["first_call"])
            if not call or call["role"] != "doctor":
                continue
            observed = call["observation"]
            if kind == "preconsult_report_read":
                key, expected = "handoff", event["report_hash"]
                refs = {("intake_summary", expected)}
            else:
                key, expected = "tables", event["content_hash"]
                refs = {(part["section"], ref) for part in event["sources"] for ref in part["refs"]}
            response_received = "response" in call or (call.get("response_parse") or {}).get("finish_reason")
            if key not in observed or digest(observed[key]) != expected or not response_received:
                continue
            delivered.update(refs)
            if reviewed and event.get("evidence_quote") and event.get("evidence_source_call") in calls:
                read.update(refs)
                receipts.append(
                    {
                        "event_sequence": event["sequence"],
                        "physician_call": call["sequence"],
                        "evidence_source_call": event["evidence_source_call"],
                    }
                )
    return {
        "inventory_events": inventories,
        "reading_receipts": receipts,
        **({"chart_searches": chart_searches} if on_demand else {}),
        "available_rows": len(available) if complete_inventory and inventories else None,
        "delivered_rows": len(delivered),
        "read_rows": len(read),
        "available_without_delivery": sorted(available - delivered) if complete_inventory and inventories else None,
        "delivered_without_receipt": sorted(delivered - read),
        "visible_product_codes": sorted(visible_codes),
        "formulary_searches": formulary_searches,
        "advisory_prescription": signed["observation"].get("medication_advice"),
        "advisory_reason": signed["observation"].get("current_advice_reason"),
        "advisory_outstanding_checks": signed["observation"].get("current_advice_outstanding_checks"),
        "presigning_findings": signed["response"].get("check_results"),
    }


def sensitivity_components(run):
    parts = Counter()
    for entry in run.get("activities", []):
        name = ACTIVITY_TYPES.get(entry["activity_type"])
        if name and entry["role"] in ("doctor", "pharmacist"):
            parts[name] += entry["active_seconds"]
    return dict(parts)


def paired_contrasts(rows, settings, *, with_reference):
    """Match within patient and other task conditions, then weight source patients equally."""
    plan = heldout_effort_plan()
    groups = {row["case_id"]: row["group"] for row in rows}
    outputs = []
    for task, workflows in scenario_design.WORKFLOWS.items():
        blocks = defaultdict(dict)
        for row in rows:
            conditions = settings[row["config_id"]]
            other = tuple(conditions[t]["workflow"] for t in scenario_design.WORKFLOWS if t != task)
            measures = {
                **row.get("workflow_measures", {}),
                **row.get("artifact_measures", {}),
                "verified_closure": row["status"] == "completed",
                "closure_with_exact_regimen": bool(row.get("exact_drug_set")) if with_reference else None,
                "signed_course_exact": row.get("exact_drug_set"),
                "final_primary_state_agreement": row.get("final_primary_state_agreement"),
                "order_trajectory_agreement": row.get("order_trajectory_agreement"),
            }
            blocks[row["case_id"], other][conditions[task]["workflow"]] = (
                measures,
                row.get("staff_activity_seconds", {}),
            )
        metrics = (
            "physician_actions",
            "pharmacist_actions",
            "patient_answers_total",
            "modeled_staff_seconds",
            *ELAPSED_METRICS,
            "verified_closure",
            "closure_with_exact_regimen",
        )
        task_metrics = {
            "preconsult": (
                "initial_diagnosis_group_match",
                "physician_turns_before_first_decision",
                "physician_turns_after_report",
            ),
            "prescription": (
                "first_signature_exact",
                "signed_course_exact",
                "final_primary_state_agreement",
                "order_trajectory_agreement",
                "first_pharmacist_return",
            ),
            "documentation": (
                "draft_signed_unchanged",
                "note_revision_count",
                "signed_note_medication_agreement",
                "signed_note_disposition_agreement",
            ),
        }
        for comparator, condition in combinations(workflows, 2):
            pairs = [
                (case, block[comparator], block[condition])
                for (case, _), block in blocks.items()
                if comparator in block and condition in block
            ]
            if not pairs:
                continue
            estimates = {}
            for metric in (*metrics, *task_metrics[task]):
                differences = defaultdict(list)
                components = defaultdict(list)
                for case, (before, before_parts), (after, after_parts) in pairs:
                    a, b = before.get(metric), after.get(metric)
                    if a is None or b is None:
                        continue
                    differences[case].append(b - a)
                    if metric == "modeled_staff_seconds":
                        components[case].append(
                            {k: after_parts.get(k, 0) - before_parts.get(k, 0) for k in set(ACTIVITY_TYPES.values())}
                        )
                means = {case: fmean(values) for case, values in differences.items()}
                estimate = fmean(means.values()) if means else None
                matched = sum(map(len, differences.values()))
                interval = matched_effort_interval(means, groups, plan)
                estimates[metric] = {
                    "mean_difference": estimate,
                    "eligible_patients": len(means),
                    "matched_blocks": matched,
                    "missing_blocks": len(pairs) - matched,
                    **interval,
                }
                if components:
                    mean_components = {
                        k: fmean(fmean(v[k] for v in values) for values in components.values())
                        for k in sorted(set(ACTIVITY_TYPES.values()))
                    }
                    margin = SENSITIVITY_FRACTION * sum(abs(v) for v in mean_components.values())
                    low, high = cast(float, estimate) - margin, cast(float, estimate) + margin
                    estimates[metric]["weight_sensitivity"] = {
                        "multipliers": [1 - SENSITIVITY_FRACTION, 1 + SENSITIVITY_FRACTION],
                        "mean_difference_range_seconds": [low, high],
                        "direction_reverses": low < 0 < high,
                    }
            outputs.append(
                {
                    "task": task,
                    "comparator": comparator,
                    "condition": condition,
                    "planned_blocks": len(pairs),
                    "metrics": estimates,
                }
            )
    return {"bootstrap": plan["bootstrap"], "contrasts": outputs}


def _name_contrast_measures(row):
    """Numeric/binary outcomes extracted from one name-based assignment row for paired contrasts."""
    dx = row.get("initial_ed_diagnosis") or {}
    dx_group = dx.get("group_match") if dx.get("status") in ("scored", "different_icd_system") else None
    disp = (row.get("final_disposition") or {}).get("observed")
    work = row.get("work_and_time") or {}
    coherence = row.get("coherence") or {}
    edits = row.get("note_edits") or {}

    def comp_fields(comp, prefix):
        if not comp or comp.get("exact_match") is None:
            return {
                f"{prefix}_exact_match": None,
                f"{prefix}_recall": None,
                f"{prefix}_precision": None,
                f"{prefix}_has_additional": None,
            }
        return {
            f"{prefix}_exact_match": float(comp["exact_match"]),
            f"{prefix}_recall": comp.get("recall"),
            f"{prefix}_precision": comp.get("precision"),
            f"{prefix}_has_additional": float(bool(comp.get("additional"))),
        }

    primary = comp_fields(row.get("primary_problem_comparison"), "primary")
    all_signed = comp_fields(row.get("comparison"), "all_signed")
    correct = dx_group is True
    ingredient = {
        **comp_fields(row.get("primary_problem_ingredient_comparison"), "primary_ingredient"),
        **comp_fields(row.get("ingredient_comparison"), "all_signed_ingredient"),
    }
    conditioned = {
        f"{metric}_given_correct_diagnosis": ingredient[metric] if correct else None
        for metric in INGREDIENT_CONDITIONED_MEASURES
    }
    return {
        "verified_closure": float(row.get("status") == "completed"),
        "initial_diagnosis_group_match": float(dx_group) if dx_group is not None else None,
        "not_admitted": float(disp != "admit") if disp is not None else None,
        "primary_problem_covered": (
            float(coherence["primary_problem_covered"]) if "primary_problem_covered" in coherence else None
        ),
        "pharmacy_returns": row.get("pharmacy_returns"),
        "draft_confirmed_unchanged": (
            float(edits["draft_confirmed_unchanged"]) if "draft_confirmed_unchanged" in edits else None
        ),
        "note_revision_count": edits.get("note_revision_count"),
        "physician_actions": work.get("physician_actions"),
        "pharmacist_actions": work.get("pharmacist_actions"),
        "patient_reply_turns": work.get("patient_reply_turns"),
        **primary,
        **all_signed,
        "primary_exact_match_given_correct_diagnosis": primary["primary_exact_match"] if correct else None,
        "primary_recall_given_correct_diagnosis": primary["primary_recall"] if correct else None,
        "primary_precision_given_correct_diagnosis": primary["primary_precision"] if correct else None,
        "all_signed_exact_match_given_correct_diagnosis": all_signed["all_signed_exact_match"] if correct else None,
        **ingredient,
        **conditioned,
    }


INGREDIENT_CONDITIONED_MEASURES = (
    "primary_ingredient_exact_match",
    "primary_ingredient_recall",
    "primary_ingredient_precision",
    "all_signed_ingredient_exact_match",
)
INGREDIENT_CONTRAST_METRICS = (*INGREDIENT_CONDITIONED_MEASURES, "primary_ingredient_has_additional")
INGREDIENT_CORRECT_DIAGNOSIS_METRICS = tuple(
    f"{metric}_given_correct_diagnosis" for metric in INGREDIENT_CONDITIONED_MEASURES
)


def medication_name_paired_contrasts(rows, profiles):
    """Within-case paired contrasts for name-based emergency-v2 batches, holding the other two stages fixed."""
    plan = heldout_effort_plan()
    groups = {row["case_id"]: row["group"] for row in rows}
    common = (
        "verified_closure",
        "not_admitted",
        "primary_problem_covered",
        "pharmacy_returns",
        "primary_exact_match",
        "primary_recall",
        "primary_precision",
        "primary_has_additional",
        "all_signed_exact_match",
        "physician_actions",
        "pharmacist_actions",
        "patient_reply_turns",
    )
    task_metrics = {
        "preconsult": ("initial_diagnosis_group_match", *INGREDIENT_CONTRAST_METRICS),
        "prescription": (
            "primary_exact_match_given_correct_diagnosis",
            "primary_recall_given_correct_diagnosis",
            "primary_precision_given_correct_diagnosis",
            "all_signed_exact_match_given_correct_diagnosis",
            *INGREDIENT_CONTRAST_METRICS,
            *INGREDIENT_CORRECT_DIAGNOSIS_METRICS,
        ),
        "documentation": (
            "draft_confirmed_unchanged",
            "note_revision_count",
            "primary_exact_match_given_correct_diagnosis",
            "primary_recall_given_correct_diagnosis",
            "primary_precision_given_correct_diagnosis",
            "all_signed_exact_match_given_correct_diagnosis",
            *INGREDIENT_CONTRAST_METRICS,
            *INGREDIENT_CORRECT_DIAGNOSIS_METRICS,
        ),
    }
    outputs = []
    for task, workflows in scenario_design.WORKFLOWS.items():
        blocks = defaultdict(dict)
        for row in rows:
            conditions = profiles[row["config_id"]]["conditions"]
            other = tuple(conditions[t]["workflow"] for t in scenario_design.WORKFLOWS if t != task)
            blocks[row["case_id"], other][conditions[task]["workflow"]] = _name_contrast_measures(row)
        for comparator, condition in combinations(workflows, 2):
            pairs = [
                (case_id, block[comparator], block[condition])
                for (case_id, _), block in blocks.items()
                if comparator in block and condition in block
            ]
            if not pairs:
                continue
            estimates = {}
            for metric in (*common, *task_metrics[task]):
                differences = defaultdict(list)
                for case_id, before, after in pairs:
                    a, b = before.get(metric), after.get(metric)
                    if a is None or b is None:
                        continue
                    differences[case_id].append(b - a)
                means = {case_id: fmean(values) for case_id, values in differences.items()}
                estimate = fmean(means.values()) if means else None
                matched = sum(map(len, differences.values()))
                interval = matched_effort_interval(means, groups, plan)
                estimates[metric] = {
                    "mean_difference": estimate,
                    "eligible_patients": len(means),
                    "matched_blocks": matched,
                    "missing_blocks": len(pairs) - matched,
                    **interval,
                }
            outputs.append(
                {
                    "task": task,
                    "comparator": comparator,
                    "condition": condition,
                    "planned_blocks": len(pairs),
                    "metrics": estimates,
                }
            )
    return {"bootstrap": plan["bootstrap"], "contrasts": outputs}
