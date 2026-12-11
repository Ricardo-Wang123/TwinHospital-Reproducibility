"""Check the offline classifier against the independent registered v3 functions."""

import itertools
from typing import Any

import pytest

from twinhospital.linked import batch_recovery as recovery
from twinhospital.linked.outcomes import STATUS_RULES, classify


@pytest.mark.parametrize("status", [*STATUS_RULES, None, "unknown_historical_status"])
def test_registered_outcomes(status: str | None) -> None:
    errors = (
        None,
        "BudgetExceeded",
        "ProviderUnavailable",
        "NativeError",
        "ObservationUnknown",
        "NativeBlocked",
        "NativeTransportError",
        "NativeRejected",
        "NativeUnauthorized",
        "ClinicalDecisionIncomplete",
        "EDChecksUnresolved",
        "EncounterDeferred",
        "KeyboardInterrupt",
        "ModelCallError",
        "DataPolicyError",
        "TechnicalWorkflowFailure",
        "JSONDecodeError",
        "DuplicateJSONKeyError",
        "ResponseBoundaryError",
        "ProjectionBudgetExceeded",
        "WorkflowFailure",
        "StreamProtocolError",
        "ValueError",
        "RuntimeError",
        "OSError",
        "UnrecognizedException",
    )
    messages = (
        None,
        recovery.CONTINUATION_LOCK_REFUSAL,
        recovery.QUARANTINE_BLOCK + " (fixture)",
        "HTTP 503 on /fictional",
        "HTTP 503 on /fictional with details",
    )
    flags: tuple[dict[str, Any], ...] = (
        {},
        {"technical_failure_code": "fictional"},
        {"same_encounter_retry_limit_reached": True},
        {"fresh_retry_queued": True},
        {"fresh_retry_queued": True, "queued_retry_not_started": {}},
        {"fresh_retry_queued": True, "queued_retry_interrupted": {}, "technical_failure_code": "fictional"},
    )
    for error, message, extra in itertools.product(errors, messages, flags):
        record = {"status": status, "error_type": error, "failure_reason": message, **extra}
        code = recovery._v3_reference_technical_failure_code(record)
        for number, limit, prior in ((1, 0, 0), (1, 1, 0), (2, 1, 0), (1, 1, 1), (2, 3, 1)):
            record["attempt_number"] = number
            outcome = classify(record, limit, prior)
            reason = recovery._v3_reference_recovery_reason(record, limit, prior)
            assert outcome.technical_failure_code == code
            assert outcome.technical_failure == (status == "failed" and bool(code))
            assert outcome.recovery_reason == reason
            assert outcome.final == (reason is None)
