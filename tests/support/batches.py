"""Fictional batches for the test suite."""

import json
from argparse import Namespace
from typing import Any, cast

from twinhospital.linked.assignment_repeat import VERSION as REPEAT_VERSION
from twinhospital.linked.run_batch import close_interrupted_batch
from twinhospital.linked.scenario_design import EMERGENCY_V3

CASES = [{"case_id": "fixture-a", "group": "copd"}, {"case_id": "fixture-b", "group": "uti"}]


PROFILES = [{"label": "P1", "config_id": "c1"}, {"label": "P2", "config_id": "c2"}]


PAIRS = [("fixture-a", "P1"), ("fixture-a", "P2"), ("fixture-b", "P1"), ("fixture-b", "P2")]


def write(path, value):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(value), encoding="utf-8")


def specification(name="fixture-batch"):
    return {
        "batch": name,
        "mode": "linked-acceptance",
        "medication_names_only": True,
        "scenario_design": EMERGENCY_V3,
        "cases": CASES,
        "code_hashes": {"run_batch.py": "a" * 64},
        "linked_acceptance": {
            "version": REPEAT_VERSION,
            "profiles": PROFILES,
            "planned_unique_encounters": 4,
            "assignment_plan": {"assignments": [{"case_id": case, "profile": label} for case, label in PAIRS]},
        },
        "execution_policy": {"workers": 2},
        "evaluation_protocol": "fixture",
        "clinical_evaluation": "fixture",
    }


class Ledger:
    def summary(self):
        return {"provider_unavailable": False}


def exited_batch(root):
    """A batch whose runner exited: one result saved, one in flight, one unstarted, one retry in flight."""
    batch = root / "fixture-batch"
    write(batch / "specification.json", specification())
    journal = [
        {"event": "batch_session_started", "session_id": "session-1"},
        {
            "event": "workflow_halt_triggered",
            "session_id": "session-1",
            "case_id": "fixture-a",
            "config_id": "c1",
            "category": "fixture",
            "reason_code": "fixture",
        },
    ]
    (batch / "batch_sessions.jsonl").write_text("".join(json.dumps(row) + "\n" for row in journal))
    write(
        batch / "fixture-a" / "attempts.json",
        {"case_id": "fixture-a", "attempts": {"P1": {"status": "completed", "config_id": "c1"}}},
    )
    (batch / "fixture-a" / "P2").mkdir()
    write(
        batch / "fixture-b" / "attempts.json",
        {
            "case_id": "fixture-b",
            "attempts": {
                "P2": {"status": "failed", "config_id": "c2", "attempt_number": 1, "fresh_retry_queued": True}
            },
        },
    )
    (batch / "fixture-b" / "P2__retry_2").mkdir()
    (batch / "intake_reports").mkdir()
    write(batch / "intake_reports" / "frozen.json", {"report": "fixture"})
    return batch


def close(root, spec=None):
    spec = spec or specification()
    args = Namespace(
        output=root,
        batch="fixture-batch",
        close_prescription_loop=True,
        capture_native=False,
        medication_names_only=True,
    )
    close_interrupted_batch(args, spec, spec["linked_acceptance"], CASES, Ledger())


def saved_run(batch, case_id, attempt, config_id, **fields):
    """A result the runner saved before it exited, not yet indexed in attempts.json."""
    write(
        batch / case_id / attempt / "runs" / "run-1" / "run.json",
        {
            "case_id": case_id,
            "config_id": config_id,
            "run_id": f"fixture-batch:{case_id}:{attempt}",
            "status": "failed",
            "error_type": "WorkflowFailure",
            "events": [],
            **fields,
        },
    )


TECHNICAL = {
    "status": "failed",
    "error_type": "TechnicalWorkflowFailure",
    "attempt_number": 1,
    "technical_failure_code": "model_output_contract_invalid",
}


def closed_batch(root, name, records, *, plan=None, profiles=PROFILES, code=None, prior=None):
    """A closed batch, a recovery batch when ``plan`` is given, with one record per planned assignment."""
    spec = {
        "batch": name,
        "mode": "linked-acceptance",
        "medication_names_only": True,
        "scenario_design": EMERGENCY_V3,
        "cases": CASES,
        "code_hashes": code or {"run_batch.py": "a" * 64},
        "execution_policy": {"technical_attempt_recovery": {"maximum_fresh_retries_per_assignment": 1}},
        "linked_acceptance": {
            "profiles": profiles,
            "planned_unique_encounters": len(records),
            **({"assignment_plan": plan} if plan else {}),
        },
    }
    cases: dict[str, dict[str, Any]] = {}
    for (case_id, label), record in records.items():
        case = cases.setdefault(case_id, {"case_id": case_id, "attempts": {}})
        case["attempts"][label] = record
        if (case_id, label) in (prior or {}):
            case.setdefault("prior_attempts", {})[label] = cast(dict, prior)[case_id, label]
    batch = root / name
    write(batch / "specification.json", spec)
    write(batch / "batch_summary.json", {"cases": list(cases.values())})
    return batch
