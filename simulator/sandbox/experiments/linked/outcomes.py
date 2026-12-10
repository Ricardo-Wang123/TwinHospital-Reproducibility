"""Interpret persisted attempt records under the registered v3 recovery rule."""
from collections.abc import Mapping
from dataclasses import dataclass
from enum import StrEnum
import re
from typing import Any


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
    'completed': StatusRule(StatusClass.COMPLETED, saved_run=True),
    'failed': StatusRule(StatusClass.FAILED, saved_run=True),
    'driver_error': StatusRule(StatusClass.DRIVER_ERROR),
    'incomplete_clinical_decision': StatusRule(StatusClass.INCOMPLETE, saved_run=True),
    'waiting_retry': StatusRule(StatusClass.WAITING, saved_run=True, audit_visible=False),
    'stopped_provider': StatusRule(StatusClass.INTERRUPTED, saved_run=True, service_stop=True),
    'stopped_budget': StatusRule(StatusClass.INTERRUPTED, saved_run=True, service_stop=True),
    'interrupted_requires_audit': StatusRule(StatusClass.INTERRUPTED),
    'interrupted_process_exit': StatusRule(StatusClass.INTERRUPTED, audit_visible=False),
    'not_run_operator_interruption': StatusRule(StatusClass.NOT_STARTED),
    'not_run_provider_unavailable': StatusRule(StatusClass.NOT_STARTED),
    'not_run_budget_limit': StatusRule(StatusClass.NOT_STARTED),
    'not_run_submission_window': StatusRule(StatusClass.NOT_STARTED),
    'not_run_workflow_halt': StatusRule(StatusClass.NOT_STARTED, audit_visible=False),
    'not_run_native_reconciliation': StatusRule(StatusClass.NOT_STARTED, audit_visible=False),
    'not_run_process_exit': StatusRule(StatusClass.NOT_STARTED, audit_visible=False),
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
