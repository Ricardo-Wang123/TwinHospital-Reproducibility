"""Retain incomplete technical attempts separately from verified ED outputs."""

from pathlib import Path

from twinhospital.linked.attempt_view import batch_assignments
from twinhospital.linked.contracts import WorkflowFailure
from twinhospital.linked.outcomes import classify, StatusClass


POLICY = {
    "version": "ed_medication_name_technical_recovery_v1",
    "maximum_fresh_retries_per_assignment": 1,
    "maximum_same_encounter_resumes_per_attempt": 3,
    "fresh_retry_scope": "documented_model_execution_failure_in_new_isolated_encounter",
    "uncertain_native_write": "halt_new_dispatch_and_retain_for_reconciliation",
    "selection": "at_most_one_verified_result_per_source_case_and_workflow",
    "reference_outcome_used_for_retry": False,
}


class TechnicalWorkflowFailure(WorkflowFailure):
    def __init__(self, reason_code, message):
        super().__init__(message)
        self.reason_code = reason_code


def fresh_retry_reason(run):
    """Recognize only explicit execution failures with no unresolved business request."""
    if run["status"] != "failed" or run.get("native_complete"):
        return None
    events = run["events"]
    if any(
        event["event"] == "business_request_outcome" and event.get("status") != "response_observed" for event in events
    ):
        return None
    if run.get("error_type") == "TechnicalWorkflowFailure":
        return run.get("technical_failure_code")
    if (
        run.get("error_type") in {"JSONDecodeError", "DuplicateJSONKeyError"}
        and len(events) >= 2
        and events[-1]["event"] == "run_failed"
        and events[-2]["event"] == "role_response_json_invalid"
        and events[-2].get("correction_scheduled") is False
    ):
        return "model_output_json_invalid"
    return None


def archive(cases: list[dict], capture: dict | None, *, batch: Path = Path(".")) -> dict:
    """Index private evidence without assigning a paper metric or a clinical verdict."""
    rows = []
    for attempts in batch_assignments(batch, {"cases": cases}):
        for item in (*attempts.prior, attempts.latest):
            record = item.record
            completed = classify(record).status_class == StatusClass.COMPLETED and not record.get("invalidated")
            if completed and not (record.get("dispatch_number", 1) > 1 or record.get("execution_signals")):
                continue
            rows.append(
                {
                    "case_id": item.case_id,
                    "profile": item.profile,
                    "selected_for_report": item is attempts.latest and completed,
                    "attempt": record,
                }
            )
    return {
        "policy": POLICY,
        "native_observation": capture,
        "native_observation_journal": "native_observation/observation_intents.jsonl",
        "dispatcher_journal": "batch_sessions.jsonl",
        "attempts": rows,
    }
