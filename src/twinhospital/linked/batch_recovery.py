"""Finish an interrupted ED comparison in a new recovery batch.

A batch can end early in two ways:
- a stop: provider, budget, operator or workflow halt. The runner writes its summary.
- a runner exit: power loss, crash or kill. ``run_batch --close-interrupted`` writes the
  summary afterwards from the records on disk.

A recovery batch reruns, as new isolated encounters, only the assignments of the closed
batch that never produced a final result. The report then merges the batches.
An assignment that finished is never rerun, even one that failed, because choosing
reruns by outcome would bias the comparison. Interruptions come from the
infrastructure, not from the assignment's own result. The technical retry limit
covers the whole lineage, not each batch.

A recovery batch may run under a registered code amendment (``AMENDMENTS``). Only
the amendment's files may then differ from the source code, and the plan also reruns
every assignment whose recorded attempts the change could have altered. The rule
looks at how an attempt ran, never at its clinical result.
"""

import json
import os
import re
import shutil
from collections import Counter
from collections.abc import Callable
from datetime import UTC, datetime
from hashlib import sha256
from pathlib import Path
from typing import Any, cast

from twinhospital.linked.attempt_view import Assignment, AssignmentAttempts, IndexedAttempt, histories
from twinhospital.linked.outcomes import AttemptStatus, classify

PLAN_VERSION = "twinhospital.interrupted-assignment-recovery/1"
CLOSE_POLICY = "close_after_runner_exit_v1"
REASONS = ("not_started", "interrupted", "retry_not_finished", "amendment_rerun")
MAX_ATTEMPT_DIRECTORIES = 10

# Recorded statuses without a final result. Each comes from a batch stop or the
# infrastructure, never from the clinical work of the assignment itself.
NOT_STARTED = frozenset(
    {
        "not_run_operator_interruption",
        "not_run_provider_unavailable",
        "not_run_budget_limit",
        "not_run_submission_window",
        "not_run_workflow_halt",
        "not_run_native_reconciliation",
        "not_run_process_exit",
    }
)
INTERRUPTED = frozenset(
    {"interrupted_process_exit", "interrupted_requires_audit", "stopped_provider", "stopped_budget"}
)
SERVICE_STOPS = frozenset({"ProviderUnavailable", "BudgetExceeded"})
# An OpenHIS request that fails or goes unanswered quarantines the instance until its effect is
# reconciled. Every other attempt in flight then fails at its next write, which is never sent: that
# failure comes from the instance, not from the attempt's own work.
QUARANTINE_BLOCK = "Instance observation unresolved; no new native write dispatched"
# The message of a request that OpenHIS answered with an HTTP error status (native_his.py).
OPENHIS_REFUSAL = re.compile(r"HTTP \d{3} on /\S+")


def blocked_by_quarantine(record: dict[str, Any]) -> bool:
    """True when the attempt failed only because another request had quarantined OpenHIS."""
    return (
        record.get("status") == "failed"
        and record.get("error_type") in {"NativeError", "ObservationUnknown"}
        and str(record.get("failure_reason") or "").startswith(QUARANTINE_BLOCK)
    )


def _v3_reference_technical_failure_code(record):
    """The technical failure code of an attempt: the recorded one, or a refusal by OpenHIS."""
    if record.get("technical_failure_code"):
        return record["technical_failure_code"]
    if (
        record.get("status") == "failed"
        and record.get("error_type") == "NativeError"
        and OPENHIS_REFUSAL.fullmatch(str(record.get("failure_reason") or ""))
    ):
        return "openhis_request_refused"
    return None


# Specification fields that may differ between a batch and its recovery batch.
# Every other field, including code hashes, inputs, models and policies, must match.
VARIABLE_FIELDS = frozenset(
    {
        "batch",
        "execution_policy",
        "workflow_observation_policy",
        "linked_acceptance",
        "native_observation",
        "budget_ledger",
    }
)


def _read(path):
    return json.loads(Path(path).read_bytes())


def _report_reading_rejected(batch, attempt):
    """True when the attempt's saved run shows a physician report-reading reply that was rejected."""
    path = attempt.get("result_path")
    if not path:
        return False
    run = _read(Path(path) if Path(path).is_absolute() else Path(batch) / path)
    return any(
        event.get("event") == "role_response_schema_invalid"
        and str(event.get("phase", "")).startswith("report_reading_")
        for event in run.get("events", [])
    )


# continuation.py refuses a second holder of an encounter's dispatch lock with this message. Before the lock
# release fix, a helper process forked while the lock was held kept it after the dispatcher closed its descriptor,
# so the next step of the same encounter could be refused.
CONTINUATION_LOCK_REFUSAL = "Another dispatcher is using this encounter continuation"


def _continuation_lock_refused(batch, attempt):
    """True when the attempt failed because its encounter continuation lock was still held."""
    if attempt.get("status") != "failed":
        return False
    reason = attempt.get("failure_reason")
    if reason is None and attempt.get("result_path"):
        path = Path(attempt["result_path"])
        reason = _read(path if path.is_absolute() else Path(batch) / path).get("failure_reason")
    return CONTINUATION_LOCK_REFUSAL in str(reason or "")


def _continuation_lock_ended(batch, attempt):
    """True when an attempt ended on the continuation lock refusal: a failed run whose failure reason is the
    refusal, or a dispatch that raised it before the attempt saved a run. run_batch records such a dispatch as a
    driver error that keeps the exception message as its failure reason and has no saved result."""
    if attempt.get("status") == "driver_error":
        return CONTINUATION_LOCK_REFUSAL in str(attempt.get("failure_reason") or "")
    return _continuation_lock_refused(batch, attempt)


RESULT_FIELDS = "v4_result_fields_v1"
RESULT_SUPPLEMENT = "v4_result_fields_supplement_v1"
RESULT_FILES = ("batch_recovery.py", "note_fields.py", "src/twinhospital/tools/batch_chains.py")
RESULT_CHANGE = (
    "For emergency-v4 Objective Results, enforce 400 characters on each typed field and count the full "
    "rendered row toward the note limit. Preserve the stored fields and citations. A registered recovery "
    "controller may run from the pinned amendment release."
)
NOTE_CUTOFF = "v4_note_item_cutoff_v1"
NOTE_CUTOFF_FILES = (*RESULT_FILES, "soap_visit.py", "v4_responses.py", "src/twinhospital/handoff/timeline.py")
NOTE_CUTOFF_CHANGE = (
    RESULT_CHANGE + " An emergency-v4 note item field that reaches the 400-character decoding limit is "
    "rejected as cut off, and its one format correction may rewrite only that field, shorter. A physician "
    "revision that leaves the note unchanged is reported in the next review."
)


def _result_overflow(batch, attempt):
    """Recognize the historical rejection from the saved call, including a rejected format repair."""
    if attempt.get("status") != "failed" or attempt.get("technical_failure_code") != "model_output_contract_invalid":
        return False
    if not attempt.get("result_path"):
        raise ValueError("Missing trace for a possible result-field rejection.")
    from twinhospital.linked import note_fields

    path = (Path(batch) / attempt["result_path"]).resolve()
    if not path.is_relative_to(Path(batch).resolve()):
        raise ValueError("Result trace outside the source batch.")
    run = _read(path)
    if run.get("scenario_design") != "emergency-v4" or run.get("status") != "failed":
        return False
    for call in run["calls"]:
        if (
            call["status"] != "invalid_schema"
            or call["observation"]["action"] != "document"
            or "The note item exceeds the character limit." not in call["response_schema_errors"]
        ):
            continue
        content = call["response"]["content"]
        for _, heading, row in note_fields.iter_items(content, call["observation"]["recorded_problems"]):
            item = {k: v.strip() if isinstance(v, str) else v for k, v in row.items()}
            if len(note_fields.item_text(heading, item)) > 400:
                # The original validator rejected the first overlong item in rendering order.
                return heading == "Results" and all(len(item[k]) <= 400 for k in note_fields.FIELDS["Results"])
    return False


# Registered changes to code that ran earlier batches of a lineage. ``files`` are the code-hash
# names that may differ. An attempt for which ``attempt_affected`` is true, in a profile whose
# preconsultation workflow is listed (every profile when None), could have run differently under the
# new code. An amendment that only changes how recorded attempts are classified, or which assignments
# are dispatched, alters no attempt.
AMENDMENTS = {
    RESULT_FIELDS: {
        "files": RESULT_FILES,
        "change": RESULT_CHANGE,
        "rerun": "Prospective recovery only. Retain all terminal outcomes and their historical retry counts.",
        "preconsult_workflows": None,
        "attempt_affected": None,
    },
    RESULT_SUPPLEMENT: {
        "files": RESULT_FILES,
        "change": RESULT_CHANGE,
        "rerun": (
            "Separate technical supplement only. Repeat terminal failures with a confirmed overlong joined "
            "Results row. Exclude completed and unfinished assignments. Never use this branch as a study tip."
        ),
        "preconsult_workflows": None,
        "attempt_affected": _result_overflow,
    },
    NOTE_CUTOFF: {
        "files": NOTE_CUTOFF_FILES,
        "change": NOTE_CUTOFF_CHANGE,
        "rerun": "Prospective recovery only. Retain all terminal outcomes and their historical retry counts.",
        "preconsult_workflows": None,
        "attempt_affected": None,
    },
    "report_reading_fact_excerpt_v1": {
        "files": ("batch_recovery.py", "emergency.py"),
        "change": (
            "A report-reading receipt that selects a delivered fact and quotes a verbatim excerpt of "
            "that fact is accepted; earlier code accepted only the whole fact value. Technical retries "
            "count across a recovery lineage."
        ),
        "rerun": (
            "Every assignment of a report-reading workflow with a physician report-reading reply "
            "rejected in any attempt of the lineage, whatever that attempt's result."
        ),
        "preconsult_workflows": ("report_before_consultation", "report_during_consultation"),
        "attempt_affected": _report_reading_rejected,
    },
    "openhis_quarantine_recovery_v1": {
        "files": ("batch_recovery.py",),
        "change": (
            "An attempt that failed only because another request had quarantined OpenHIS is an "
            "interruption, and an attempt whose OpenHIS request was refused with an HTTP error status is a "
            "technical failure; earlier code kept both as final failures. A plan counts the technical "
            "failures before a batch as that batch's own plan recorded them."
        ),
        "rerun": (
            "No attempt is altered; the usual reruns, which now include those failures, apply to the "
            "latest record of every assignment of the lineage."
        ),
        "preconsult_workflows": None,
        "attempt_affected": None,
    },
    "encounter_anomaly_dispatch_v1": {
        "files": (
            "batch_recovery.py",
            "clinical.py",
            "continuation.py",
            "provider.py",
            "run_batch.py",
            "workflow_events.py",
        ),
        "change": (
            "New batches dispatch under encounter_anomalies_per_assignment_v1. A model service or OpenHIS "
            "write or readback anomaly still halts dispatch at its first occurrence. An encounter's own "
            "anomaly is recorded instead of halting: the attempt keeps its status, and a technical failure "
            "keeps its fresh retry in the batch within the retry limit of the lineage. A model call that "
            "returned an unusable response (a completion cut at its length limit, reasoning returned when "
            "disabled, an invalid final-channel boundary) is the encounter's own anomaly; the run records "
            "the reason code of a failed model call. A rate breaker halts dispatch when a one-sided "
            "binomial test finds that one reason code, or all encounter anomalies together, recur more "
            "often than a tolerated rate among the attempts settled in a session. "
            "Earlier code halted at the first classified anomaly and counted every failed model call as a "
            "model service interruption. The encounter continuation is now written through the C JSON "
            "encoder, which writes the same text as before with less runner CPU."
        ),
        "rerun": (
            "No attempt is altered: the change decides which assignments are dispatched and records the "
            "reason code of a failed model call, never how an attempt runs. The usual reruns apply to the "
            "latest record of every assignment of the lineage."
        ),
        "preconsult_workflows": None,
        "attempt_affected": None,
    },
    "ed_continuation_journal_v1": {
        "files": ("batch_recovery.py", "continuation.py", "native_his.py", "protocol_his.py", "run_batch.py"),
        "change": (
            "New emergency-v2 encounters append durable continuation records for external requests, "
            "their outcomes and workflow events. The native and protocol adapters save their state as "
            "compact JSON. Older snapshots remain readable."
        ),
        "rerun": (
            "The storage change preserves recorded decisions, workflow conditions and completed effects. "
            "The usual recovery rules apply to the latest record of each assignment."
        ),
        "preconsult_workflows": None,
        "attempt_affected": None,
    },
    "continuation_lock_release_v1": {
        "files": ("batch_recovery.py", "continuation.py", "native_partition.py", "study_registration.py"),
        "change": (
            "An encounter continuation releases its file locks explicitly when a critical section ends. "
            "Earlier code only closed the descriptor, and a helper process forked in that window kept the "
            'lock, so the next step of the same encounter could fail with "'
            + CONTINUATION_LOCK_REFUSAL
            + '". A registered server study may run the recovery batch from a separately installed '
            "amendment release that the study registered (native_partition register-amendment), on its "
            "registered OpenHIS deployment."
        ),
        "rerun": (
            "Every assignment with an attempt that failed with that refusal reruns as a new isolated "
            "encounter. The refusal comes from the runner's file locking, never from the clinical work of the "
            "attempt. Every other recorded result stays final."
        ),
        "preconsult_workflows": None,
        "attempt_affected": _continuation_lock_refused,
    },
    # Registered for ed100_v3_srv03 but never run: its rule missed the refusals that the runner recorded as driver
    # errors. continuation_lock_release_v2 replaces it with the same code change.
    "continuation_lock_release_v2": {
        "files": ("batch_recovery.py", "continuation.py", "native_partition.py", "study_registration.py"),
        "change": (
            "An encounter continuation releases its file locks explicitly when a critical section ends. "
            "Earlier code only closed the descriptor, and a helper process forked in that window kept the "
            'lock, so the next step of the same encounter could fail with "'
            + CONTINUATION_LOCK_REFUSAL
            + '". A registered server study may run the recovery batch from a separately installed '
            "amendment release that the study registered (native_partition register-amendment), on its "
            "registered OpenHIS deployment. This amendment replaces continuation_lock_release_v1, whose rule "
            "selected only failed attempts and missed the refusals recorded as driver errors."
        ),
        "rerun": (
            "Every assignment with an attempt that ended with that refusal reruns as a new isolated encounter: "
            "a failed attempt whose failure reason, in its record or its saved run, is the refusal, or a "
            "dispatch that the runner recorded as a driver error with that failure reason before the attempt "
            "saved a run. The refusal comes from the runner's file locking, never from the clinical work of "
            "the attempt. Every other recorded result stays final."
        ),
        "preconsult_workflows": None,
        "attempt_affected": _continuation_lock_ended,
    },
}


def file_sha256(path: Path | str) -> str:
    digest = sha256()
    with open(path, "rb") as stream:
        for block in iter(lambda: stream.read(1 << 20), b""):
            digest.update(block)
    return digest.hexdigest()


def _v3_reference_recovery_reason(record, max_fresh_retries=0, prior_technical_attempts=0):
    """Why an assignment is rerun, or None when its recorded result is final.

    ``max_fresh_retries`` is the source batch's technical retry limit, and
    ``prior_technical_attempts`` counts the assignment's technical failures in earlier batches
    of the lineage. A technical failure within the limit would have been retried had the batch
    not ended first, so it has no final result.
    """
    status = record.get("status")
    if status in NOT_STARTED:
        return "not_started"
    if status == "waiting_retry":
        # A same-encounter retry that reached its limit halted the batch: a recorded outcome.
        return None if record.get("same_encounter_retry_limit_reached") else "interrupted"
    if status in INTERRUPTED or (status == "failed" and record.get("error_type") in SERVICE_STOPS):
        return "interrupted"
    if blocked_by_quarantine(record):
        return "interrupted"
    within_limit = prior_technical_attempts + record.get("attempt_number", 1) <= max_fresh_retries
    if record.get("fresh_retry_queued"):
        # The runner queued the retry by this batch's count; earlier batches can exhaust the limit.
        unfinished = "queued_retry_not_started" in record or "queued_retry_interrupted" in record
        return "retry_not_finished" if unfinished and (not prior_technical_attempts or within_limit) else None
    if _v3_reference_technical_failure_code(record) and status != "completed" and within_limit:
        return "retry_not_finished"
    return None


def recovery_reason(
    record: dict[str, Any], max_fresh_retries: int = 0, prior_technical_attempts: int = 0
) -> str | None:
    return classify(record, max_fresh_retries, prior_technical_attempts).recovery_reason


def technical_failure_code(record: dict[str, Any]) -> str | None:
    return classify(record).technical_failure_code


def _technical_failure(attempt: dict[str, Any]) -> bool:
    return classify(attempt).technical_failure


def lineage(batch: Path | str) -> list[Path]:
    """The batch directories of a recovery lineage, from its first batch to this one."""
    chain = [Path(batch).resolve()]
    while True:
        plan = (_read(chain[-1] / "specification.json").get("linked_acceptance") or {}).get("assignment_plan") or {}
        if plan.get("version") != PLAN_VERSION:
            return chain[::-1]
        if len(chain) > 1000:
            raise ValueError("The recovery lineage does not end.")
        chain.append(Path(plan["source_batch"]).resolve())


def _histories(batches: list[Path]) -> dict[Assignment, AssignmentAttempts]:
    return histories((batch, _read(batch / "batch_summary.json")) for batch in batches)


def lineage_attempts(batches: list[Path]) -> dict[Assignment, list[tuple[Path, dict]]]:
    """Every recorded attempt of each assignment, earliest first, with its batch."""
    return {
        key: [(item.batch, item.record) for item in (*attempts.prior, attempts.latest)]
        for key, attempts in _histories(batches).items()
    }


def technical_attempts_before(spec: dict[str, Any]) -> dict[tuple[str, str], int]:
    """Technical failures of each planned assignment in the batches before this one."""
    plan = (spec.get("linked_acceptance") or {}).get("assignment_plan") or {}
    if plan.get("version") != PLAN_VERSION:
        return {}
    keys = [(row["case_id"], row["profile"]) for row in plan["assignments"]]
    if all("prior_technical_attempts" in row for row in plan["assignments"]):
        return {key: row["prior_technical_attempts"] for key, row in zip(keys, plan["assignments"])}  # noqa: B905
    # A plan written before the count was recorded: count along the lineage.
    history = lineage_attempts(lineage(plan["source_batch"]))
    return {key: sum(_technical_failure(attempt) for _, attempt in history.get(key, ())) for key in keys}


def _recorded_priors(batch):
    """The earlier technical failures that a recovery batch's plan recorded per assignment, or None for a
    first batch or a plan written before the count existed."""
    plan = (_read(Path(batch) / "specification.json").get("linked_acceptance") or {}).get("assignment_plan") or {}
    if plan.get("version") != PLAN_VERSION or not all("prior_technical_attempts" in row for row in plan["assignments"]):
        return None
    return {(row["case_id"], row["profile"]): row["prior_technical_attempts"] for row in plan["assignments"]}


def _saved_result(directory):
    """The one saved result of an attempt directory, or None if it saved none."""
    found = list(Path(directory).glob("runs/*/run.json"))
    if len(found) > 1:
        raise ValueError(f"Ambiguous attempt directory: {directory}")
    return found[0] if found else None


def _attempt_directories(case_root, label, attempt_label):
    return [
        attempt_label(label, number)
        for number in range(1, MAX_ATTEMPT_DIRECTORIES + 1)
        if (case_root / attempt_label(label, number)).is_dir()
    ]


def close_records(
    batch_root: Path,
    units: Any,
    config_ids: dict[str, str],
    attempt_label: Callable[..., Any],
    settle: Callable[..., Any],
) -> dict[str, Any]:
    """Give every planned assignment of an exited runner a final record.

    ``units`` lists the planned (case_id, profile) pairs. A pair with no record and no attempt
    directory never started. An attempt that saved its result before the runner exited, but was
    not yet indexed, gets the record ``settle(case_id, profile, attempt_number, run_path)`` builds
    from that result, as dispatch would have. A pair with an attempt directory but no saved
    result was in flight when the runner exited; its hospital effects are unknown, so it is
    retained and never continued.
    """
    root = Path(batch_root)
    indices = {}
    for case_id, label in units:
        if case_id not in indices:
            path = root / case_id / "attempts.json"
            indices[case_id] = _read(path) if path.exists() else {"case_id": case_id, "attempts": {}}
        attempts = indices[case_id]["attempts"]
        record = attempts.get(label)
        if record is None:
            started = _attempt_directories(root / case_id, label, attempt_label)
            saved = _saved_result(root / case_id / attempt_label(label, 1)) if started else None
            if saved is not None:
                attempts[label] = settle(case_id, label, 1, saved)
            else:
                attempts[label] = (
                    {
                        "status": AttemptStatus.INTERRUPTED_PROCESS_EXIT.value,
                        "config_id": config_ids[label],
                        "attempt_dirs": started,
                        "native_effects_started": None,
                        "model_requests_sent": None,
                        "close_policy": CLOSE_POLICY,
                    }
                    if started
                    else {
                        "status": AttemptStatus.NOT_RUN_PROCESS_EXIT.value,
                        "config_id": config_ids[label],
                        "native_effects_started": False,
                        "model_requests_sent": False,
                        "close_policy": CLOSE_POLICY,
                    }
                )
        elif record.get("fresh_retry_queued") and "queued_retry_not_started" not in record:
            number = record.get("attempt_number", 1) + 1
            directory = root / case_id / attempt_label(label, number)
            saved = _saved_result(directory) if directory.is_dir() else None
            if saved is not None:
                # Keep the earlier attempt as dispatch does when a fresh retry finishes.
                indices[case_id].setdefault("prior_attempts", {}).setdefault(label, []).append(record)
                attempts[label] = settle(case_id, label, number, saved)
            elif directory.is_dir():
                record["queued_retry_interrupted"] = {
                    "attempt_number": number,
                    "attempt_dir": attempt_label(label, number),
                }
            else:
                record["queued_retry_not_started"] = {
                    "status": AttemptStatus.NOT_RUN_PROCESS_EXIT.value,
                    "native_effects_started": False,
                    "model_requests_sent": False,
                }
    return indices


def unfinished_session(journal: Path) -> str | None:
    """The last dispatcher session that started and never finished, or None."""
    started, finished = [], set()
    if Path(journal).is_file():
        with open(journal) as stream:
            for line in stream:
                event = json.loads(line)
                if event["event"] == "batch_session_started":
                    started.append(event["session_id"])
                elif event["event"] == "batch_session_finished":
                    finished.add(event["session_id"])
    open_sessions = [session for session in started if session not in finished]
    return open_sessions[-1] if open_sessions else None


def planned_pairs(spec: dict[str, Any]) -> list[tuple[str, str]]:
    design = spec.get("linked_acceptance") or {}
    if not design.get("profiles") or design.get("independent_crossed"):
        raise ValueError("Recovery applies to linked comparisons, not held-out or single-condition batches.")
    rows = (design.get("assignment_plan") or {}).get("assignments")
    pairs = (
        [(row["case_id"], row["profile"]) for row in rows]
        if rows
        else [(case["case_id"], profile["label"]) for case in spec["cases"] for profile in design["profiles"]]
    )
    if len(pairs) != design["planned_unique_encounters"] or len(set(pairs)) != len(pairs):
        raise ValueError("The batch summary does not match its planned assignments.")
    return pairs


def _amendment_scope(
    batch: Path, spec: dict, name: str, release: Path | None
) -> tuple[dict, list[Path], dict[Assignment, AssignmentAttempts], dict[Assignment, int]]:
    """The declared amendment, the lineage, each assignment's attempts along it with whether the
    change could have altered them, and the assignments it could have altered."""
    rule = AMENDMENTS.get(name)
    if rule is None:
        raise ValueError(f"Unknown code amendment: {name}")
    from twinhospital.linked.run_batch import code_fingerprint

    source = spec.get("code_hashes") or {}
    current = code_fingerprint() if release is None else code_fingerprint(release)
    changed = {key for key in set(source) | set(current) if source.get(key) != current.get(key)}
    if not changed:
        raise ValueError("The code still matches the source batch; there is no amendment to declare.")
    if not changed <= set(rule["files"]):
        raise ValueError(
            "The code differs from the source batch beyond the amendment: "
            + ", ".join(sorted(changed - set(rule["files"])))
        )
    workflows, altered = rule["preconsult_workflows"], rule["attempt_affected"]
    readers = {
        profile["label"]
        for profile in spec["linked_acceptance"]["profiles"]
        if workflows is None or ((profile.get("conditions") or {}).get("preconsult") or {}).get("workflow") in workflows
    }
    batches = lineage(batch)
    history = _histories(batches)
    affected = {}
    if altered is not None:
        for key, attempts in history.items():
            if key[1] in readers:
                for index, item in enumerate((*attempts.prior, attempts.latest)):
                    if altered(item.batch, item.record):
                        affected.setdefault(key, index)
    declared = {
        "id": name,
        "change": rule["change"],
        "rerun": rule["rerun"],
        "files": list(rule["files"]),
        "source_code_hashes": {key: source.get(key) for key in rule["files"]},
        "code_hashes": {key: current.get(key) for key in rule["files"]},
        "lineage_batches": len(batches),
    }
    return declared, batches, history, affected


def continued_amendment(spec: dict, release: Path | None = None) -> dict | None:
    """The code amendment that a recovery of this batch continues under, or None.

    A batch that ran under a declared amendment passes the declaration on to its own recovery, which runs the
    same amended code. The runner, a registered study and the merged report then still see the code the
    comparison was planned under. Recovering it with other code is refused.
    """
    declared = ((spec.get("linked_acceptance") or {}).get("assignment_plan") or {}).get("code_amendment")
    if declared is None:
        return None
    from twinhospital.linked.run_batch import code_fingerprint

    current = code_fingerprint() if release is None else code_fingerprint(release)
    if any(current.get(key) != declared["code_hashes"].get(key) for key in declared["files"]):
        raise ValueError(
            f"The batch ran under code amendment {declared['id']}; recover it with the code of that amendment."
        )
    return declared


def build_plan(batch: Path, amendment: str | None = None) -> dict:
    """Plan a recovery batch from a closed batch: rerun only assignments without a final result.

    With ``amendment``, the recovery batch runs under that registered code change. The plan then
    covers the whole comparison: each assignment's latest record anywhere in the lineage, and every
    assignment whose attempts the change could have altered is rerun.
    """
    return _plan(batch, amendment, allow_empty=False, release=None)


def preview_assignments(batch: Path, amendment: str | None = None, release: Path | None = None) -> list[dict]:
    """Apply the same planner, including code checks, to a possibly finished tip."""
    return _plan(batch, amendment, allow_empty=True, release=release)["assignments"]


def _plan(batch: Path, amendment: str | None, *, allow_empty: bool, release: Path | None) -> dict:
    batch = Path(batch).resolve()
    spec_path, summary_path = batch / "specification.json", batch / "batch_summary.json"
    if not summary_path.is_file():
        raise ValueError("The batch has no summary. If its runner exited, close it first.")
    spec, summary = _read(spec_path), _read(summary_path)
    if amendment in (RESULT_FIELDS, RESULT_SUPPLEMENT, NOTE_CUTOFF) and spec.get("scenario_design") != "emergency-v4":
        raise ValueError("The emergency-v4 note amendments apply only to emergency-v4.")
    if spec.get("mode") != "linked-acceptance" or not spec.get("medication_names_only"):
        raise ValueError("Recovery batches apply to ED medication-name comparisons.")
    observation = summary.get("native_observation")
    if observation is not None and observation.get("status") != "closed":
        raise ValueError("The batch left OpenHIS writes unresolved. Reconcile them before recovery.")
    profiles = {profile["label"]: profile for profile in spec["linked_acceptance"]["profiles"]}
    groups = {case["case_id"]: case["group"] for case in spec["cases"]}
    retries = ((spec.get("execution_policy") or {}).get("technical_attempt_recovery") or {}).get(
        "maximum_fresh_retries_per_assignment", 0
    )
    if amendment is None:
        declared, affected, pairs = continued_amendment(spec, release), {}, planned_pairs(spec)
        before = technical_attempts_before(spec)
        history = histories([(batch, summary)])
    else:
        declared, batches, history, affected = _amendment_scope(batch, spec, amendment, release)
        pairs = planned_pairs(_read(batches[0] / "specification.json"))
    unfinished = set()
    if amendment == RESULT_SUPPLEMENT:
        unfinished = {(r["case_id"], r["profile"]) for r in preview_assignments(batch)}
    recorded = {}

    def failures_before(key: Assignment, entries: tuple[IndexedAttempt, ...], index: int) -> int:
        """Technical failures of an assignment before its attempt ``entries[index]``. For the batches
        before that attempt's batch, the count its own plan recorded, which an earlier amendment may
        have reduced; counted along the lineage when the plan recorded none."""
        where = entries[index].batch
        if where not in recorded:
            recorded[where] = _recorded_priors(where)
        prior = (recorded[where] or {}).get(key)
        if prior is None:
            return sum(_technical_failure(item.record) for item in entries[:index])
        return prior + sum(_technical_failure(item.record) for item in entries[:index] if item.batch == where)

    rows, kept, overrun = [], Counter(), 0
    for case_id, label in pairs:
        key = (case_id, label)
        attempts = history.get(key)
        if attempts is None:
            raise ValueError("The batch summary lacks a planned assignment.")
        latest, record = attempts.latest.batch, attempts.latest.record
        entries = (*attempts.prior, attempts.latest)
        if amendment == RESULT_SUPPLEMENT and (
            key in unfinished
            or record["status"] != "failed"
            or key not in affected
            or not _result_overflow(latest, record)
        ):
            if key not in unfinished:
                kept[record["status"]] += 1
            continue
        if key in affected:
            # The new code reruns it from its first altered attempt; earlier failures still count.
            reason = "amendment_rerun"
            prior = failures_before(key, entries, affected[key])
        else:
            earlier = (
                # The retry-count branch initializes the prior-attempt map.
                before.get(key, 0)  # pyright: ignore[reportPossiblyUnboundVariable]
                if amendment is None
                else failures_before(
                    key, entries, next(index for index, item in enumerate(entries) if item.batch == latest)
                )
            )
            reason = recovery_reason(record, retries, earlier)
            prior = earlier + sum(_technical_failure(item.record) for item in entries if item.batch == latest)
            if reason is None and amendment is not None and record.get("status") == "completed" and prior > retries:
                overrun += 1
        if reason is None:
            kept[record["status"]] += 1
            continue
        rows.append(
            {
                "case_id": case_id,
                "profile": label,
                "group": groups[case_id],
                "config_id": profiles[label]["config_id"],
                "source_status": record["status"],
                "recovery_reason": reason,
                "prior_technical_attempts": prior,
            }
        )
    if overrun:
        raise ValueError(
            f"{overrun} assignments outside the amendment completed only after more technical "
            f"retries than the limit of {retries}. Decide how to count them before planning."
        )
    if not rows and not allow_empty:
        raise ValueError("Every planned assignment already has a final result; nothing to recover.")
    intake = batch / "intake_reports"
    reports = {path.name: file_sha256(path) for path in sorted(intake.glob("*.json"))} if intake.is_dir() else {}
    return {
        "version": PLAN_VERSION,
        "created_at": datetime.now(UTC).isoformat(),
        "source_batch": str(batch),
        "source_batch_name": spec["batch"],
        "source_specification_sha256": file_sha256(spec_path),
        "source_summary_sha256": file_sha256(summary_path),
        "scenario_design": spec["scenario_design"],
        "source_case_count": len(spec["cases"]),
        "source_planned_assignments": len(pairs),
        "kept_final_statuses": dict(kept),
        **({"supplement_only": True, "excluded_unfinished": len(unfinished)} if amendment == RESULT_SUPPLEMENT else {}),
        "rerun_reasons": dict(Counter(row["recovery_reason"] for row in rows)),
        "selected_case_count": len({row["case_id"] for row in rows}),
        "planned_assignments": len(rows),
        "shared_intake_reports": reports,
        **({"code_amendment": declared} if declared else {}),
        "assignments": rows,
    }


def is_recovery(spec: dict[str, Any]) -> bool:
    return ((spec.get("linked_acceptance") or {}).get("assignment_plan") or {}).get("version") == PLAN_VERSION


def source_specification(plan: dict[str, Any]) -> dict[str, Any]:
    """The source batch's specification, unchanged since the plan was made."""
    source = Path(plan["source_batch"])
    if (
        file_sha256(source / "specification.json") != plan["source_specification_sha256"]
        or file_sha256(source / "batch_summary.json") != plan["source_summary_sha256"]
    ):
        raise ValueError("The source batch changed after its recovery plan was made.")
    return _read(source / "specification.json")


def planned_code_hashes(spec: dict[str, Any]) -> dict[str, Any]:
    """The code a batch's comparison was planned under: its code hashes, with the files of a declared code
    amendment at their source hashes. Parts of one comparison compare on these when only some parts reran
    assignments under the amendment."""
    hashes = dict(spec.get("code_hashes") or {})
    declared = ((spec.get("linked_acceptance") or {}).get("assignment_plan") or {}).get("code_amendment")
    if declared is None:
        return hashes
    rule = AMENDMENTS.get(declared.get("id"))
    if (
        rule is None
        or declared.get("files") != list(rule["files"])
        or any(hashes.get(key) != declared["code_hashes"].get(key) for key in rule["files"])
    ):
        raise ValueError("The code amendment of a batch disagrees with its registered rule or with its code.")
    for key in rule["files"]:
        if declared["source_code_hashes"].get(key) is None:
            hashes.pop(key, None)
        else:
            hashes[key] = declared["source_code_hashes"][key]
    return hashes


def declared_amendment(source: dict[str, Any], current: dict[str, Any]) -> bool:
    """True when the code differs from the source only as the current plan's registered amendment declares."""
    declared = cast(
        dict[str, Any], ((current.get("linked_acceptance") or {}).get("assignment_plan") or {}).get("code_amendment")
    )
    rule = AMENDMENTS.get(cast(str, (declared or {}).get("id")))
    if rule is None or declared.get("files") != list(rule["files"]):
        return False
    old, new = source.get("code_hashes") or {}, current.get("code_hashes") or {}
    changed = {key for key in set(old) | set(new) if old.get(key) != new.get(key)}
    return changed <= set(rule["files"]) and all(
        old.get(key) == declared["source_code_hashes"].get(key) and new.get(key) == declared["code_hashes"].get(key)
        for key in rule["files"]
    )


def require_same_setup(source: dict[str, Any], current: dict[str, Any]) -> None:
    """Refuse to pool batches that differ in anything but name, timing window and ledger.

    The code may differ only as a registered amendment in the current batch's plan declares.
    """
    differing = sorted(
        key for key in (set(source) | set(current)) - VARIABLE_FIELDS if source.get(key) != current.get(key)
    )
    if "code_hashes" in differing and declared_amendment(source, current):
        differing.remove("code_hashes")
    if source["linked_acceptance"]["profiles"] != current["linked_acceptance"]["profiles"]:
        differing.append("linked_acceptance.profiles")
    observed = [
        {key: value for key, value in (spec.get("native_observation") or {}).items() if key != "workflow_policy_hash"}
        for spec in (source, current)
    ]
    if observed[0] != observed[1]:
        differing.append("native_observation")
    if differing:
        raise ValueError("A recovery batch must repeat its source setup exactly. Differs in: " + ", ".join(differing))


def seed_intake_reports(plan: dict[str, Any], batch_root: Path) -> int:
    """Copy the source batch's frozen intake reports, so a case's workflows keep one shared report."""
    reports = plan.get("shared_intake_reports") or {}
    source = Path(plan["source_batch"]) / "intake_reports"
    target = Path(batch_root) / "intake_reports"
    for name, digest in sorted(reports.items()):
        if Path(name).name != name or not name.endswith(".json"):
            raise ValueError("Invalid intake report name in the recovery plan.")
        destination = target / name
        if destination.exists():
            if file_sha256(destination) != digest:
                raise ValueError("A seeded intake report differs from the source batch.")
            continue
        if file_sha256(source / name) != digest:
            raise ValueError("A source intake report changed after the recovery plan was made.")
        target.mkdir(mode=0o700, parents=True, exist_ok=True)
        temporary = destination.with_suffix(".seeding")
        shutil.copyfile(source / name, temporary)
        os.chmod(temporary, 0o600)
        os.replace(temporary, destination)
    return len(reports)


def merge_rows(
    earlier: dict[tuple[str, str], dict[str, Any]],
    current: dict[tuple[str, str], dict[str, Any]],
    plan: dict[str, Any],
    batch_name: str,
) -> dict[tuple[str, str], dict[str, Any]]:
    """Replace each rerun assignment's source row with its row from the recovery batch."""
    if plan.get("supplement_only") or (plan.get("code_amendment") or {}).get("id") == RESULT_SUPPLEMENT:
        raise ValueError("Supplemental result-field repeats cannot replace primary study rows.")
    if len(current) != len(plan["assignments"]):
        raise ValueError("The recovery batch rows differ from its plan.")
    merged = dict(earlier)
    for row in plan["assignments"]:
        key = (row["case_id"], row["config_id"])
        if key not in merged or key not in current:
            raise ValueError("A recovery assignment falls outside the source comparison.")
        if merged[key]["status"] != row["source_status"]:
            raise ValueError("A source assignment changed after its recovery plan was made.")
        merged[key] = {**current[key], "recovered_in_batch": batch_name, "source_status": row["source_status"]}
    return merged


def merge_halt_counts(earlier: dict[str, Any], current: dict[str, Any]) -> dict[str, Any]:
    """Sum workflow halts across batches. Each batch keeps its own dispatch counts."""
    batches = [*earlier.get("by_batch", [earlier]), current]
    statuses = {row.get("status") for row in batches}
    merged = {
        "status": "observed"
        if statuses == {"observed"}
        else next(status for status in (row.get("status") for row in batches) if status != "observed"),
        "by_batch": batches,
        "counts": None,
    }
    if merged["status"] == "observed":
        merged["counts"] = {
            category: {key: sum(row["counts"][category][key] for row in batches) for key in current["counts"][category]}
            for category in current["counts"]
        }
    return merged


def merge_anomaly_counts(earlier: dict[str, Any], current: dict[str, Any]) -> dict[str, Any]:
    """Sum the per-assignment anomalies that batches recorded. A batch under the first-anomaly halt policy
    recorded none: the sum then covers the other batches and names that batch."""
    batches = [*earlier.get("by_batch", [earlier]), current]
    unrecorded = [row.get("batch") for row in batches if row.get("status") == "not_recorded_by_policy"]
    recorded = [row for row in batches if row.get("status") == "observed"]
    merged = {"by_batch": batches, "batches_without_anomaly_recording": unrecorded, "counts": None}
    failed = next(
        (row["status"] for row in batches if row.get("status") not in {"observed", "not_recorded_by_policy"}), None
    )
    if failed or not recorded:
        return {"status": failed or "not_recorded_by_policy", **merged}
    shape = {category: set(codes) for category, codes in recorded[-1]["counts"].items()}
    if any({category: set(codes) for category, codes in row["counts"].items()} != shape for row in recorded):
        raise ValueError("Batches recorded anomalies under different halt rules.")
    merged["counts"] = {
        category: {code: sum(row["counts"][category][code] for row in recorded) for code in codes}
        for category, codes in recorded[-1]["counts"].items()
    }
    return {"status": "partially_recorded" if unrecorded else "observed", **merged}


def recovery_summary(earlier: dict[str, Any] | None, plan: dict[str, Any], batch_name: str) -> dict[str, Any]:
    """Lineage of a merged report: the batches, what each recovery batch reran and any code amendment."""
    chain = earlier or {"version": PLAN_VERSION, "batches": [plan["source_batch_name"]], "recoveries": []}
    amendment = plan.get("code_amendment")
    return {
        **chain,
        "batches": [*chain["batches"], batch_name],
        "recoveries": [
            *chain["recoveries"],
            {
                "batch": batch_name,
                "source_batch": plan["source_batch_name"],
                "rerun_assignments": plan["planned_assignments"],
                "rerun_reasons": plan["rerun_reasons"],
                "source_statuses": dict(Counter(row["source_status"] for row in plan["assignments"])),
                "seeded_intake_reports": len(plan.get("shared_intake_reports") or {}),
                **(
                    {"code_amendment": {key: amendment[key] for key in ("id", "change", "rerun", "files")}}
                    if amendment
                    else {}
                ),
            },
        ],
    }
