"""Interpret persisted attempt records under the registered v3 recovery rule."""
from collections.abc import Mapping
from dataclasses import dataclass
from enum import StrEnum
import re
from typing import Any


class AttemptStatus(StrEnum):
    """Wire values produced by the encounter, dispatcher and runner-exit closer."""
    RUNNING = 'running'
    COMPLETED = 'completed'
    FAILED = 'failed'
    DRIVER_ERROR = 'driver_error'
    INCOMPLETE_CLINICAL_DECISION = 'incomplete_clinical_decision'
    WAITING_RETRY = 'waiting_retry'
    STOPPED_PROVIDER = 'stopped_provider'
    STOPPED_BUDGET = 'stopped_budget'
    INTERRUPTED_REQUIRES_AUDIT = 'interrupted_requires_audit'
    INTERRUPTED_PROCESS_EXIT = 'interrupted_process_exit'
    NOT_RUN_OPERATOR_INTERRUPTION = 'not_run_operator_interruption'
    NOT_RUN_PROVIDER_UNAVAILABLE = 'not_run_provider_unavailable'
    NOT_RUN_BUDGET_LIMIT = 'not_run_budget_limit'
    NOT_RUN_SUBMISSION_WINDOW = 'not_run_submission_window'
    NOT_RUN_WORKFLOW_HALT = 'not_run_workflow_halt'
    NOT_RUN_NATIVE_RECONCILIATION = 'not_run_native_reconciliation'
    NOT_RUN_PROCESS_EXIT = 'not_run_process_exit'


class StatusClass(StrEnum):
    COMPLETED = 'completed'
    FAILED = 'failed'
    DRIVER_ERROR = 'driver_error'
    INCOMPLETE = 'incomplete_clinical_decision'
    WAITING = 'waiting_retry'
    INTERRUPTED = 'interrupted'
    NOT_STARTED = 'not_started'
    OTHER = 'other'


@dataclass(frozen=True)
class StatusRule:
    category: StatusClass
    saved_run: bool = False
    audit_visible: bool = True
    service_stop: bool = False


STATUS_RULES = {
    AttemptStatus.RUNNING: StatusRule(StatusClass.OTHER, audit_visible=False),
    AttemptStatus.COMPLETED: StatusRule(StatusClass.COMPLETED, saved_run=True),
    AttemptStatus.FAILED: StatusRule(StatusClass.FAILED, saved_run=True),
    AttemptStatus.DRIVER_ERROR: StatusRule(StatusClass.DRIVER_ERROR),
    AttemptStatus.INCOMPLETE_CLINICAL_DECISION: StatusRule(StatusClass.INCOMPLETE, saved_run=True),
    AttemptStatus.WAITING_RETRY: StatusRule(StatusClass.WAITING, saved_run=True, audit_visible=False),
    AttemptStatus.STOPPED_PROVIDER: StatusRule(StatusClass.INTERRUPTED, saved_run=True, service_stop=True),
    AttemptStatus.STOPPED_BUDGET: StatusRule(StatusClass.INTERRUPTED, saved_run=True, service_stop=True),
    AttemptStatus.INTERRUPTED_REQUIRES_AUDIT: StatusRule(StatusClass.INTERRUPTED),
    AttemptStatus.INTERRUPTED_PROCESS_EXIT: StatusRule(StatusClass.INTERRUPTED, audit_visible=False),
    AttemptStatus.NOT_RUN_OPERATOR_INTERRUPTION: StatusRule(StatusClass.NOT_STARTED),
    AttemptStatus.NOT_RUN_PROVIDER_UNAVAILABLE: StatusRule(StatusClass.NOT_STARTED),
    AttemptStatus.NOT_RUN_BUDGET_LIMIT: StatusRule(StatusClass.NOT_STARTED),
    AttemptStatus.NOT_RUN_SUBMISSION_WINDOW: StatusRule(StatusClass.NOT_STARTED),
    AttemptStatus.NOT_RUN_WORKFLOW_HALT: StatusRule(StatusClass.NOT_STARTED, audit_visible=False),
    AttemptStatus.NOT_RUN_NATIVE_RECONCILIATION: StatusRule(StatusClass.NOT_STARTED, audit_visible=False),
    AttemptStatus.NOT_RUN_PROCESS_EXIT: StatusRule(StatusClass.NOT_STARTED, audit_visible=False),
    # Historical audit labels outside the registered recovery categories.
    'not_run_missing_frozen_input': StatusRule(StatusClass.OTHER),
    'not_run_regression_gate': StatusRule(StatusClass.OTHER),
}
UNKNOWN = StatusRule(StatusClass.OTHER, audit_visible=False)
QUARANTINE_BLOCK = 'Instance observation unresolved; no new native write dispatched'
HTTP_REFUSAL = re.compile(r'HTTP \d{3} on /\S+')
SERVICE_ERRORS = frozenset({'ProviderUnavailable', 'BudgetExceeded'})


class ReasonClass(StrEnum):
    RECORDED = 'recorded'
    NOT_STARTED = 'not_started'
    INTERRUPTION = 'interruption'
    SERVICE_STOP = 'service_stop'
    QUARANTINE = 'quarantine'
    TECHNICAL = 'technical'
    QUEUED = 'queued_retry'
    WAITING = 'waiting_retry'


@dataclass(frozen=True)
class Outcome:
    status_class: StatusClass
    reason_class: ReasonClass
    technical_failure_code: str | None
    technical_failure: bool
    recovery_reason: str | None
    service_stop: bool

    @property
    def final(self) -> bool:
        return self.recovery_reason is None


def classify(record: Mapping[str, Any], max_fresh_retries: int = 0,
             prior_technical_attempts: int = 0) -> Outcome:
    rule = STATUS_RULES.get(record.get('status'), UNKNOWN)
    status = rule.category
    failed = status == StatusClass.FAILED
    error = record.get('error_type')
    service = rule.service_stop or error in SERVICE_ERRORS
    message = str(record.get('failure_reason') or '')
    code = record.get('technical_failure_code') or None
    if not code and failed and error == 'NativeError' and HTTP_REFUSAL.fullmatch(message):
        code = 'openhis_request_refused'

    reason, recover = ReasonClass.RECORDED, None
    if status == StatusClass.NOT_STARTED:
        reason, recover = ReasonClass.NOT_STARTED, 'not_started'
    elif status == StatusClass.WAITING:
        reason = ReasonClass.WAITING
        recover = None if record.get('same_encounter_retry_limit_reached') else 'interrupted'
    elif rule.service_stop or (failed and service):
        reason, recover = ReasonClass.SERVICE_STOP, 'interrupted'
    elif status == StatusClass.INTERRUPTED:
        reason, recover = ReasonClass.INTERRUPTION, 'interrupted'
    elif failed and error in {'NativeError', 'ObservationUnknown'} and message.startswith(QUARANTINE_BLOCK):
        reason, recover = ReasonClass.QUARANTINE, 'interrupted'
    else:
        within = prior_technical_attempts + record.get('attempt_number', 1) <= max_fresh_retries
        if record.get('fresh_retry_queued'):
            reason = ReasonClass.QUEUED
            unfinished = 'queued_retry_not_started' in record or 'queued_retry_interrupted' in record
            if unfinished and (not prior_technical_attempts or within):
                recover = 'retry_not_finished'
        elif code:
            reason = ReasonClass.TECHNICAL
            if status != StatusClass.COMPLETED and within:
                recover = 'retry_not_finished'
    return Outcome(status, reason, code, failed and bool(code), recover, service)
