"""Runtime signals for clinical rework and execution issues."""

import math
from collections import Counter
from copy import deepcopy
from typing import Any, cast

from twinhospital.linked.contracts import digest

RESPONSE_FAILURES = {"role_response_json_invalid", "role_response_schema_invalid", "role_response_boundary_invalid"}
HALT_CATEGORIES = (
    "repeated_interaction",
    "model_output_format",
    "clinical_evidence_delivery",
    "prescription_encoding_or_validation",
    "model_service_interruption",
    "openhis_write_or_readback",
    "encounter_anomaly_rate",
)
HALT_CODES = {
    "repeated_formulary_lookup": HALT_CATEGORIES[0],
    "repeated_clinical_inquiry": HALT_CATEGORIES[0],
    "repeated_pharmacy_exchange": HALT_CATEGORIES[0],
    "model_output_boundary_invalid": HALT_CATEGORIES[1],
    "model_output_contract_invalid": HALT_CATEGORIES[1],
    "model_output_json_invalid": HALT_CATEGORIES[1],
    # A failed model call whose HTTP 200 response the encounter could not use, under a halt policy that
    # tells it from a failed model service (``model_call_failures`` below).
    "model_output_length_limit": HALT_CATEGORIES[1],
    "model_output_channel_invalid": HALT_CATEGORIES[1],
    "clinical_source_mismatch": HALT_CATEGORIES[2],
    "prescription_validation_failed": HALT_CATEGORIES[3],
    "model_service_interruption": HALT_CATEGORIES[4],
    "registration_readback_pending": HALT_CATEGORIES[5],
    "openhis_readback_mismatch": HALT_CATEGORIES[5],
    # Only the dispatcher's rate breaker uses this code; no run ends with it.
    "encounter_anomaly_rate": HALT_CATEGORIES[6],
}
# The halt policy is frozen in a batch's ``execution_policy['app_iii_halt_logging']``. Under
# 'first_classified_terminal_anomaly_per_session', the policy of earlier batches, the first classified
# terminal anomaly of a dispatcher session stops new dispatch. New medication-name batches freeze
# ENCOUNTER_ANOMALIES with its rule in ``execution_policy['encounter_anomaly_dispatch']``.
ENCOUNTER_ANOMALIES = "encounter_anomalies_per_assignment_v1"
# An infrastructure anomaly stops new dispatch at its first occurrence. An encounter's own anomaly is
# recorded; the attempt keeps its status and its technical retry. The rate breaker stops new dispatch when
# one reason code, or all recorded anomalies together, recur more often than a tolerated rate: with k such
# anomalies among the n attempts settled in the dispatcher session, the one-sided binomial tail
# P(X >= k | n, tolerated rate) falls below the false alarm probability. A failed model call is a model
# service interruption unless its reason code, which the run records as ``model_call_failure_code``, says
# the service answered (HTTP 200) with a response the encounter could not use.
BREAKER_RULE = "binomial_tail_v1"
ENCOUNTER_ANOMALY_RULE = {
    "halting_categories": list(HALT_CATEGORIES[4:6]),
    "recorded_categories": list(HALT_CATEGORIES[:4]),
    "model_call_failures": {
        "completion_length_limit": "model_output_length_limit",
        "reasoning_returned_when_disabled": "model_output_channel_invalid",
        "invalid_provider_content_boundary": "model_output_channel_invalid",
    },
    "rate_breaker": {
        "rule": BREAKER_RULE,
        "reason_code": "encounter_anomaly_rate",
        "denominator": "attempts_settled_in_dispatcher_session",
        "per_reason_code": {"tolerated_rate": 0.05, "false_alarm_probability": 0.001},
        "all_recorded_categories": {"tolerated_rate": 0.10, "false_alarm_probability": 0.001},
    },
}
# A tail equal to the false alarm probability does not halt: 3 anomalies in 3 attempts at a tolerated rate
# of 0.10 have a tail of exactly 0.001. The floating-point tail counts as equal within this relative margin,
# wider than its rounding error in sessions of thousands of attempts, so rounding never decides such a tie.
TIE_MARGIN = 1e-9
POLICY = {
    "version": "workflow_event_signals_v1",
    "classes": ["clinical_collaboration", "model_execution"],
    "repetition_threshold": 2,
    "classification": "observed event or suspected anomaly; clinical validity and root cause require review",
    "duration_alone_establishes_error": False,
}


def terminal_anomaly(run, model_call_failures=None):
    """Identify the observed terminal trigger before the dispatcher decides to stop.

    ``model_call_failures`` maps the reason codes of failed model calls that a halt policy counts as the
    encounter's own anomaly to their anomaly codes. Any other failed model call, including one whose run
    did not record its reason code, is a model service interruption.
    """
    from twinhospital.linked.technical_attempts import fresh_retry_reason

    if run["status"] not in {"failed", "stopped_provider"}:
        return None
    code = run.get("technical_failure_code") or fresh_retry_reason(run)
    events = run.get("events", [])
    previous = events[-2] if len(events) >= 2 and events[-1]["event"] == "run_failed" else {}
    if previous.get("event") == "ed_report_inventory_mismatch":
        code = "clinical_source_mismatch"
    elif previous.get("event") == "business_operation" and not previous["response"].get("readback_verified"):
        code = "openhis_readback_mismatch"
    elif run["status"] == "stopped_provider":
        code = "model_service_interruption"
    elif run.get("error_type") == "ModelCallError":
        code = (model_call_failures or {}).get(run.get("model_call_failure_code"), "model_service_interruption")
    if code not in HALT_CODES:
        return None
    return {
        "category": HALT_CODES[code],
        "reason_code": code,
        "run_id": run["run_id"],
        "source_event_sequence": previous.get("sequence"),
    }


def halt_policy():
    """The halt policy that a new medication-name batch freezes in its execution policy."""
    return {"app_iii_halt_logging": ENCOUNTER_ANOMALIES, "encounter_anomaly_dispatch": deepcopy(ENCOUNTER_ANOMALY_RULE)}


def settled_status(status):
    """True when a dispatched attempt ended in its session. An attempt paused for a same-encounter
    resume, an assignment that a stop left unstarted and an earlier session's interrupted attempt did not."""
    return status not in {"waiting_retry", "interrupted_requires_audit"} and not str(status).startswith("not_run_")


def binomial_tail(k, n, p):
    """P(X >= k) for X ~ Binomial(n, p), summed term by term in log space from k to n."""
    if k <= 0:
        return 1.0
    if k > n:
        return 0.0
    log_p, log_q, log_n = math.log(p), math.log1p(-p), math.lgamma(n + 1)
    terms = [log_n - math.lgamma(i + 1) - math.lgamma(n - i + 1) + i * log_p + (n - i) * log_q for i in range(k, n + 1)]
    top = max(terms)
    return min(1.0, math.exp(top) * math.fsum(math.exp(term - top) for term in terms))


def _breaker_tests(rule):
    """The two frozen tests of the rate breaker, refused unless this code applies their rule."""
    breaker = rule.get("rate_breaker") or {}
    tests = {name: breaker.get(name) or {} for name in ("per_reason_code", "all_recorded_categories")}
    if (
        breaker.get("rule") != BREAKER_RULE
        or breaker.get("reason_code") not in HALT_CODES
        or not all(
            0 < test.get("tolerated_rate", 0) < 1 and 0 < test.get("false_alarm_probability", 0) < 1
            for test in tests.values()
        )
    ):
        raise ValueError("The rate breaker must be frozen as a binomial_tail_v1 rule with rates between 0 and 1.")
    return tests


class HaltPolicy:
    """A batch's frozen halt policy and the anomaly counts of one dispatcher session.

    ``observe`` takes the terminal anomaly of a settled attempt, or None, and returns the anomaly to
    record and the halt trigger; either may be None. Under the first-anomaly policy every anomaly is a
    halt trigger and none is recorded. The dispatcher keeps only the first halt of a session.
    """

    def __init__(self, execution_policy):
        self.label = execution_policy.get("app_iii_halt_logging")
        self.rule = execution_policy.get("encounter_anomaly_dispatch") if self.label == ENCOUNTER_ANOMALIES else None
        if self.label == ENCOUNTER_ANOMALIES and not self.rule:
            raise ValueError("The per-assignment anomaly policy needs its frozen rule.")
        # Checked here, before any dispatch: an error inside ``observe`` would only invalidate an attempt.
        self.tests = _breaker_tests(self.rule) if self.rule is not None else None
        self.settled, self.counts = 0, Counter()

    @property
    def per_assignment(self):
        return self.rule is not None

    @property
    def model_call_failures(self):
        """The failed model calls that count as the encounter's own anomaly, by reason code; None under
        the first-anomaly policy, which treats every failed model call as a model service interruption."""
        return None if self.rule is None else self.rule.get("model_call_failures", {})

    def restore(self, settled, reason_codes):
        """Resume a session's counts from its journal."""
        self.settled, self.counts = settled, Counter(reason_codes)

    def settle(self, status):
        """Count an attempt that returned from dispatch in the breaker's denominator."""
        if self.rule is not None and settled_status(status):
            self.settled += 1

    def observe(self, trigger):
        if trigger is None or not self.label:
            return None, None
        if self.rule is None:
            return None, trigger
        category, code = trigger["category"], trigger["reason_code"]
        if category in self.rule["halting_categories"]:
            return None, trigger
        if category not in self.rule["recorded_categories"]:
            return None, None
        self.counts[code] += 1
        reason = self.rule["rate_breaker"]["reason_code"]
        for name, count in (
            ("per_reason_code", self.counts[code]),
            ("all_recorded_categories", sum(self.counts.values())),
        ):
            test = cast(dict[str, Any], self.tests)[name]
            tail = binomial_tail(count, self.settled, test["tolerated_rate"])
            if tail < test["false_alarm_probability"] * (1 - TIE_MARGIN):
                return trigger, {
                    "category": HALT_CODES[reason],
                    "reason_code": reason,
                    "run_id": trigger.get("run_id"),
                    "source_event_sequence": trigger.get("source_event_sequence"),
                    "breaker_rule": name,
                    "anomaly_category": category,
                    "anomaly_reason_code": code,
                    "anomaly_attempts": count,
                    "settled_attempts": self.settled,
                    "tail_probability": tail,
                    "tolerated_rate": test["tolerated_rate"],
                    "false_alarm_probability": test["false_alarm_probability"],
                }
        return trigger, None


def observe_event(event, events, artifacts):
    kind = event["event"]
    category = code = owner = None
    status = "observed"
    if kind == "prescription_reviewed" and event.get("decision") in {"defer", "reject", "flag"}:
        if event.get("return_source") == "verification":
            category, code, owner = "model_execution", "prescribing_verification_block", "adapter"
            status = "review_pending"
        else:
            category, code, owner = "clinical_collaboration", "prescription_return", "doctor"
    elif kind == "ed_checks_unresolved_after_review":
        category, code, owner = "clinical_collaboration", "prescribing_check_unresolved", "doctor"
        status = "review_pending"
    elif kind == "medication_names_reviewed" and event.get("decision") == "return":
        category, code, owner = "clinical_collaboration", "medication_name_prescription_return", "doctor"
    elif kind == "ed_report_inventory_mismatch":
        category, code, owner = "model_execution", "result_delivery_mismatch", "adapter"
        status = "review_pending"
    elif kind == "prescription_candidate_recorded" and event.get("business_validation", {}).get("status") in {
        "unmapped_product",
        "native_encoding_unavailable",
    }:
        category, code, owner = "model_execution", "order_encoding_feedback", "doctor"
        status = "review_pending"
    elif kind == "signed_order_validation_failed":
        category, code, owner = "model_execution", "order_encoding_feedback", "doctor"
        status = "review_pending"
    elif kind == "clinical_work_routed":
        category, code = "clinical_collaboration", "pending_clinical_work"
        owner = event["work"]["owner"]
    elif kind in {"clinical_work_returned_to_physician", "focused_assessment_completed"}:
        category, code, owner = "clinical_collaboration", "clinical_work_response", "doctor"
    elif kind == "note_returned_for_revision":
        category, code, owner = "clinical_collaboration", "note_revision", "doctor"
    elif kind in RESPONSE_FAILURES or kind in {
        "patient_fact_pointer_error",
        "repeated_care_request",
        "repeated_patient_question",
        "intake_summary_before_patient_answer",
    }:
        category, code, owner = "model_execution", kind, event.get("role", "doctor")
        status = "review_pending"
    elif kind == "provider_retry_queued":
        category, code, owner = "model_execution", "provider_interruption", "dispatcher"
        status = "waiting_retry"
    elif kind == "business_request_outcome" and event.get("status") != "response_observed":
        category, code, owner = "model_execution", "business_state_uncertain", "adapter"
        status = "review_pending"
    elif kind == "business_transport_recovered":
        category, code, owner = "model_execution", "business_transport_recovered", "adapter"
        status = "response_observed"
    if category is None:
        return None
    issue = {
        "issue_id": digest([event["run_id"], event.get("execution_segment", 1), event["sequence"], code])[:24],
        "run_id": event["run_id"],
        "case_id": event["case_id"],
        "config_id": event["config_id"],
        "event_class": category,
        "code": code,
        "owner": owner,
        "source_event_sequence": event["sequence"],
        "occurred_at": event["occurred_at"],
        "source_execution_segment": event.get("execution_segment", 1),
        "elapsed_seconds": event["elapsed_seconds"],
        "status": status,
        "review_status": "not_reviewed",
        "clinical_validity_inferred": False,
    }
    if kind == "clinical_work_routed":
        issue["work_id"] = event["work"]["work_id"]
    if kind == "prescription_reviewed" and "checkpoint" in event:
        issue["checkpoint"] = event["checkpoint"]
        issue["requires_review_readback"] = "required_followup" in event
    if kind == "business_request_outcome":
        issue["request_id"] = event["request_id"]
    if kind == "business_transport_recovered":
        issue.update(
            request_id=event["request_id"],
            resolved_at=event["occurred_at"],
            resolution_event_sequence=event["sequence"],
            resolution_execution_segment=event["execution_segment"],
        )
    if kind == "provider_retry_queued":
        issue.update(
            issue_id=digest([event["run_id"], "provider", event["issue"]["number"]])[:24],
            interruption_number=event["issue"]["number"],
        )
    return issue


def update_resolutions(event, issues):
    changes = []
    for issue in issues:
        if issue.get("resolved_at"):
            continue
        resolved = (
            (
                issue["code"] in {"prescription_return", "prescribing_verification_block"}
                and event["event"]
                == (
                    "ed_pharmacy_review_read_back" if issue.get("requires_review_readback") else "prescription_reviewed"
                )
                and event.get("decision") == "approve"
                and issue.get("checkpoint") == event.get("checkpoint")
            )
            or (
                issue["code"] in RESPONSE_FAILURES
                and event["event"] == "role_response_corrected"
                and issue["source_event_sequence"] in event["corrected_events"]
            )
            or (
                issue["code"] == "business_state_uncertain"
                and event["event"] == "business_request_outcome"
                and event.get("status") == "response_observed"
                and event.get("readback_verified") is True
                and issue["request_id"] == event["request_id"]
            )
            or (
                issue["code"] == "medication_name_prescription_return"
                and event["event"] == "medication_names_reviewed"
                and event.get("decision") == "approve"
            )
            or (
                issue["code"] == "pending_clinical_work"
                and event["event"] == "clinical_work_returned_to_physician"
                and issue.get("work_id") == event.get("work_id")
            )
            or (
                issue["code"] == "order_encoding_feedback"
                and event["event"] == "business_operation"
                and event.get("operation") == "order.attest"
                and event.get("response", {}).get("readback_verified")
            )
            or (
                issue["code"] == "note_revision"
                and event.get("operation") == "note.attest"
                and event["event"] == "business_operation"
                and event.get("response", {}).get("readback_verified")
            )
        )
        if resolved:
            issue.update(
                status="response_observed",
                resolved_at=event["occurred_at"],
                resolution_event_sequence=event["sequence"],
                resolution_execution_segment=event.get("execution_segment", 1),
            )
            changes.append(dict(issue))
        if event["event"] == "run_completed":
            issue["workflow_endpoint_observed"] = True
    return changes


def summarize(issues, events):
    completed = any(e["event"] == "run_completed" for e in events)
    return {
        "policy": POLICY,
        "clinical_collaboration_events": sum(i["event_class"] == "clinical_collaboration" for i in issues),
        "model_execution_signals": sum(i["event_class"] == "model_execution" for i in issues),
        "model_execution_recoveries": sum(
            i["event_class"] == "model_execution" and bool(i.get("resolved_at")) for i in issues
        ),
        "workflow_endpoint_observed": completed,
        "clinical_validity": "not_inferred_from_workflow_completion",
    }


def trace_counts(run):
    """Count signals and observed resolutions in a single attempt's retained trace."""
    keys = ("clinical_collaboration_events", "model_execution_signals", "model_execution_recoveries")
    if "workflow_issues" not in run:
        return {k: run.get("workflow_event_summary", {}).get(k, 0) for k in keys}

    events = run["events"]
    issues = {issue["issue_id"]: dict(issue) for issue in run["workflow_issues"]}
    by_sequence = {event["sequence"]: event for event in events}
    for issue in issues.values():
        if issue["code"] == "prescription_return" and (
            by_sequence.get(issue.get("source_event_sequence"), {}).get("return_source") == "verification"
        ):
            issue.update(event_class="model_execution", code="prescribing_verification_block", owner="adapter")
    by_source = {issue.get("source_event_sequence"): [] for issue in issues.values()}
    for issue in issues.values():
        if issue["code"] in RESPONSE_FAILURES and not issue.get("resolved_at"):
            by_source[issue.get("source_event_sequence")].append(issue)
    for event in events:
        if event["event"] == "role_response_corrected":
            for sequence in event["corrected_events"]:
                for issue in by_source.get(sequence, []):
                    update_resolutions(event, (issue,))
    counts = summarize(issues.values(), events)
    return {k: counts[k] for k in keys}
