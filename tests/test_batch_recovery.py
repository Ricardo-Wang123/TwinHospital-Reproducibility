"""Interrupted ED comparisons close cleanly and rerun only assignments without a final result."""

import fcntl
import json
from argparse import Namespace
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any, cast

import pytest

from twinhospital.handoff.run import RunConfig, plan_recovery
from twinhospital.linked import batch_recovery
from twinhospital.linked.assignment_repeat import VERSION as REPEAT_VERSION
from twinhospital.linked.assignment_repeat import freeze
from twinhospital.linked.campaign import validate_window
from twinhospital.linked.contracts import linked_config_id
from twinhospital.linked.emergency import WINDOW_CONSTRAINTS, WINDOW_END
from twinhospital.linked.linked_acceptance import linked_profiles
from twinhospital.linked.native_his import isolated_port
from twinhospital.linked.run_batch import close_interrupted_batch
from twinhospital.linked.scenario_design import EMERGENCY_V3
from twinhospital.paths import CONFIG_DIR, REPOSITORY_ROOT

MODELS = {"tool_a": "fixture-tool"}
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


@pytest.mark.parametrize(
    ("record", "reason"),
    [
        ({"status": "not_run_process_exit"}, "not_started"),
        ({"status": "not_run_provider_unavailable"}, "not_started"),
        ({"status": "interrupted_process_exit"}, "interrupted"),
        ({"status": "waiting_retry"}, "interrupted"),
        ({"status": "stopped_provider"}, "interrupted"),
        ({"status": "failed", "error_type": "ProviderUnavailable"}, "interrupted"),
        ({"status": "failed", "fresh_retry_queued": True, "queued_retry_not_started": {}}, "retry_not_finished"),
        ({"status": "waiting_retry", "same_encounter_retry_limit_reached": True}, None),
        ({"status": "completed"}, None),
        ({"status": "completed", "invalidated": True}, None),
        ({"status": "failed", "error_type": "WorkflowFailure"}, None),
        ({"status": "incomplete_clinical_decision"}, None),
        ({"status": "driver_error"}, None),
    ],
)
def test_only_assignments_without_a_final_result_are_rerun(record, reason):
    assert batch_recovery.recovery_reason(record) == reason


def test_closing_an_exited_runner_records_every_planned_assignment(tmp_path):
    batch = exited_batch(tmp_path)
    close(tmp_path)
    summary = json.loads((batch / "batch_summary.json").read_text())
    records = {
        (case["case_id"], label): record for case in summary["cases"] for label, record in case["attempts"].items()
    }
    assert set(records) == set(PAIRS)
    assert records["fixture-a", "P1"]["status"] == "completed"
    assert records["fixture-a", "P2"]["status"] == "interrupted_process_exit"
    assert records["fixture-a", "P2"]["native_effects_started"] is None
    assert records["fixture-b", "P1"] == {
        "status": "not_run_process_exit",
        "config_id": "c1",
        "native_effects_started": False,
        "model_requests_sent": False,
        "close_policy": batch_recovery.CLOSE_POLICY,
    }
    assert records["fixture-b", "P2"]["queued_retry_interrupted"]["attempt_dir"] == "P2__retry_2"
    assert summary["acceptance_progression_stop"]["case_id"] == "fixture-a"
    finished = json.loads((batch / "batch_sessions.jsonl").read_text().splitlines()[-1])
    assert finished["event"] == "batch_session_finished" and finished["closed_after_runner_exit"] is True
    assert batch_recovery.unfinished_session(batch / "batch_sessions.jsonl") is None
    with pytest.raises(ValueError, match="without a closing summary"):
        close(tmp_path)


def test_a_technical_failure_cut_short_by_the_batch_end_is_rerun():
    record = {"status": "failed", "technical_failure_code": "model_service_interruption", "attempt_number": 1}
    assert batch_recovery.recovery_reason(record, 1) == "retry_not_finished"
    assert batch_recovery.recovery_reason({**record, "attempt_number": 2}, 1) is None
    assert batch_recovery.recovery_reason(record, 0) is None


def test_earlier_batches_use_up_the_technical_retry_limit():
    record = {"status": "failed", "technical_failure_code": "model_output_contract_invalid", "attempt_number": 1}
    assert batch_recovery.recovery_reason(record, 1, prior_technical_attempts=1) is None
    queued = {**record, "fresh_retry_queued": True, "queued_retry_not_started": {}}
    assert batch_recovery.recovery_reason(queued, 1) == "retry_not_finished"
    assert batch_recovery.recovery_reason(queued, 1, prior_technical_attempts=1) is None
    assert batch_recovery.recovery_reason({"status": "not_run_workflow_halt"}, 1, prior_technical_attempts=5) == (
        "not_started"
    )


READING = [
    {"label": "P1", "config_id": "c1", "conditions": {"preconsult": {"workflow": "direct_consultation"}}},
    {"label": "P2", "config_id": "c2", "conditions": {"preconsult": {"workflow": "report_before_consultation"}}},
    {"label": "P3", "config_id": "c3", "conditions": {"preconsult": {"workflow": "report_during_consultation"}}},
]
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


def test_journal_amendment_retains_finals_and_preserves_unfinished_work(tmp_path, monkeypatch):
    from twinhospital.linked import run_batch

    amendment = "ed_continuation_journal_v1"
    files = set(batch_recovery.AMENDMENTS[amendment]["files"])
    assert files == {"batch_recovery.py", "continuation.py", "native_his.py", "protocol_his.py", "run_batch.py"}
    old = dict.fromkeys(files, "1" * 64)
    new = dict.fromkeys(files, "2" * 64)
    source = closed_batch(
        tmp_path,
        "source",
        {
            ("fixture-a", "P1"): {"status": "completed", "config_id": "c1"},
            ("fixture-a", "P2"): {"status": "failed", "config_id": "c2", "error_type": "ModelCallError"},
            ("fixture-b", "P1"): {**TECHNICAL, "config_id": "c1"},
            ("fixture-b", "P2"): {"status": "not_run_operator_interruption", "config_id": "c2"},
        },
        code=old,
    )
    before = batch_recovery.build_plan(source)
    monkeypatch.setattr(run_batch, "code_fingerprint", lambda: new)
    amended = batch_recovery.build_plan(source, amendment=amendment)
    assert amended["kept_final_statuses"] == before["kept_final_statuses"] == {"completed": 1, "failed": 1}
    assert amended["assignments"] == before["assignments"]
    assert len(amended["assignments"]) == 2
    assert amended["code_amendment"]["code_hashes"] == new

    monkeypatch.setattr(run_batch, "code_fingerprint", lambda: {**new, "soap_visit.py": "3" * 64})
    with pytest.raises(ValueError, match="beyond the amendment"):
        batch_recovery.build_plan(source, amendment=amendment)


def test_the_retry_limit_counts_technical_failures_along_the_lineage(tmp_path):
    done = {"status": "completed", "attempt_number": 1}
    halted = {"status": "not_run_workflow_halt", "config_id": "c1"}
    source = closed_batch(
        tmp_path,
        "source",
        {
            ("fixture-a", "P1"): {**TECHNICAL, "config_id": "c1"},
            ("fixture-a", "P2"): {**done, "config_id": "c2"},
            ("fixture-b", "P1"): halted,
            ("fixture-b", "P2"): {**done, "config_id": "c2"},
        },
    )
    plan = batch_recovery.build_plan(source)
    assert {
        (row["case_id"], row["profile"]): (row["recovery_reason"], row["prior_technical_attempts"])
        for row in plan["assignments"]
    } == {("fixture-a", "P1"): ("retry_not_finished", 1), ("fixture-b", "P1"): ("not_started", 0)}
    # The rerun was the one retry: its technical failure is final. The unstarted assignment is rerun again.
    again = {("fixture-a", "P1"): {**TECHNICAL, "config_id": "c1"}, ("fixture-b", "P1"): halted}
    follow = batch_recovery.build_plan(closed_batch(tmp_path, "source-r1", again, plan=plan))
    assert [(row["case_id"], row["profile"], row["recovery_reason"]) for row in follow["assignments"]] == [
        ("fixture-b", "P1", "not_started")
    ]
    assert follow["kept_final_statuses"] == {"failed": 1}
    # A plan written before the count was recorded gets it from the lineage.
    legacy = {
        **plan,
        "assignments": [
            {key: value for key, value in row.items() if key != "prior_technical_attempts"}
            for row in plan["assignments"]
        ],
    }
    old = closed_batch(tmp_path, "legacy-r1", again, plan=legacy)
    assert batch_recovery.technical_attempts_before(json.loads((old / "specification.json").read_text())) == {
        ("fixture-a", "P1"): 1,
        ("fixture-b", "P1"): 0,
    }
    assert [row["profile"] for row in batch_recovery.build_plan(old)["assignments"]] == ["P1"]
    assert [batch.name for batch in batch_recovery.lineage(old)] == ["source", "legacy-r1"]


def test_an_amendment_reruns_the_assignments_the_change_could_have_altered(tmp_path, monkeypatch):
    from twinhospital.linked import run_batch

    old = {"batch_recovery.py": "1" * 64, "emergency.py": "2" * 64, "run_batch.py": "3" * 64}
    new = {**old, "batch_recovery.py": "4" * 64, "emergency.py": "5" * 64}
    amendment = "report_reading_fact_excerpt_v1"

    def saved(name, *phases):
        path = tmp_path / "runs" / name / "run.json"
        write(path, {"events": [{"event": "role_response_schema_invalid", "phase": phase} for phase in phases]})
        return str(path)

    rejected = saved("rejected", "report_reading_before_consultation")
    clean = saved("clean", "consultation")
    other = {**TECHNICAL, "technical_failure_code": "prescription_validation_failed", "result_path": clean}
    records = {
        ("fixture-a", "P1"): {"status": "completed", "config_id": "c1"},
        ("fixture-a", "P2"): {"status": "completed", "config_id": "c2", "result_path": rejected},
        ("fixture-a", "P3"): {"status": "completed", "config_id": "c3", "result_path": clean},
        ("fixture-b", "P1"): {"status": "not_run_workflow_halt", "config_id": "c1"},
        ("fixture-b", "P2"): {**TECHNICAL, "config_id": "c2", "attempt_number": 2, "result_path": rejected},
        ("fixture-b", "P3"): {"status": "completed", "config_id": "c3", "attempt_number": 2, "result_path": clean},
    }
    prior = {("fixture-b", "P2"): [{**other, "config_id": "c2"}], ("fixture-b", "P3"): [{**other, "config_id": "c3"}]}
    source = closed_batch(tmp_path, "source", records, profiles=READING, code=old, prior=prior)
    monkeypatch.setattr(run_batch, "code_fingerprint", lambda: new)
    plan = batch_recovery.build_plan(source, amendment=amendment)
    assert {
        (row["case_id"], row["profile"]): (row["recovery_reason"], row["prior_technical_attempts"])
        for row in plan["assignments"]
    } == {
        ("fixture-a", "P2"): ("amendment_rerun", 0),
        ("fixture-b", "P1"): ("not_started", 0),
        ("fixture-b", "P2"): ("amendment_rerun", 1),
    }
    assert plan["kept_final_statuses"] == {"completed": 3}
    declared = plan["code_amendment"]
    assert declared["source_code_hashes"] == {"batch_recovery.py": "1" * 64, "emergency.py": "2" * 64}
    assert declared["code_hashes"] == {"batch_recovery.py": "4" * 64, "emergency.py": "5" * 64}

    # Planned from a later batch, the amendment still covers every assignment of the comparison.
    first = batch_recovery.build_plan(source)
    later_batch = closed_batch(
        tmp_path,
        "source-r1",
        {("fixture-b", "P1"): {"status": "completed", "config_id": "c1"}},
        plan=first,
        profiles=READING,
        code=old,
    )
    later = batch_recovery.build_plan(later_batch, amendment=amendment)
    assert {
        (row["case_id"], row["profile"]): (row["recovery_reason"], row["source_status"]) for row in later["assignments"]
    } == {("fixture-a", "P2"): ("amendment_rerun", "completed"), ("fixture-b", "P2"): ("amendment_rerun", "failed")}
    assert later["kept_final_statuses"] == {"completed": 4} and later["source_planned_assignments"] == 6
    assert later["code_amendment"]["lineage_batches"] == 2

    source_spec = json.loads((source / "specification.json").read_text())
    current = {
        **source_spec,
        "batch": "source-r1",
        "code_hashes": new,
        "linked_acceptance": {**source_spec["linked_acceptance"], "assignment_plan": plan},
    }
    batch_recovery.require_same_setup(source_spec, current)
    assert batch_recovery.recovery_summary(None, plan, "source-r1")["recoveries"][0]["code_amendment"]["id"] == (
        amendment
    )
    with pytest.raises(ValueError, match="code_hashes"):
        batch_recovery.require_same_setup(source_spec, {**current, "code_hashes": {**new, "run_batch.py": "6" * 64}})
    undeclared = {key: value for key, value in plan.items() if key != "code_amendment"}
    with pytest.raises(ValueError, match="code_hashes"):
        batch_recovery.require_same_setup(
            source_spec,
            {**current, "linked_acceptance": {**current["linked_acceptance"], "assignment_plan": undeclared}},
        )

    # A completion after more technical retries than the limit needs a person's decision.
    prior[("fixture-b", "P3")] = [{**other, "config_id": "c3"}] * 2
    overrun = closed_batch(tmp_path, "overrun", records, profiles=READING, code=old, prior=prior)
    with pytest.raises(ValueError, match="1 assignments outside the amendment"):
        batch_recovery.build_plan(overrun, amendment=amendment)
    monkeypatch.setattr(run_batch, "code_fingerprint", lambda: {**new, "run_batch.py": "6" * 64})
    with pytest.raises(ValueError, match="beyond the amendment: run_batch.py"):
        batch_recovery.build_plan(source, amendment=amendment)
    monkeypatch.setattr(run_batch, "code_fingerprint", lambda: old)
    with pytest.raises(ValueError, match="no amendment to declare"):
        batch_recovery.build_plan(source, amendment=amendment)
    with pytest.raises(ValueError, match="Unknown code amendment"):
        batch_recovery.build_plan(source, amendment="unregistered")


def test_closing_records_results_the_runner_saved_but_had_not_indexed(tmp_path):
    batch = exited_batch(tmp_path)
    saved_run(batch, "fixture-a", "P2", "c2")
    saved_run(batch, "fixture-b", "P2__retry_2", "c2")
    close(tmp_path)
    cases = {case["case_id"]: case for case in json.loads((batch / "batch_summary.json").read_text())["cases"]}
    first = cases["fixture-a"]["attempts"]["P2"]
    assert (first["status"], first["attempt_number"], first["indexed_by"]) == ("failed", 1, batch_recovery.CLOSE_POLICY)
    retry = cases["fixture-b"]["attempts"]["P2"]
    assert (retry["status"], retry["attempt_number"]) == ("failed", 2)
    assert cases["fixture-b"]["prior_attempts"]["P2"][0]["fresh_retry_queued"] is True
    plan = batch_recovery.build_plan(batch)
    assert [(row["case_id"], row["profile"]) for row in plan["assignments"]] == [("fixture-b", "P1")]
    assert plan["kept_final_statuses"] == {"completed": 1, "failed": 2}


def test_closing_refuses_a_saved_result_of_another_assignment(tmp_path):
    batch = exited_batch(tmp_path)
    saved_run(batch, "fixture-a", "P2", "c1")
    with pytest.raises(ValueError, match="config_id"):
        close(tmp_path)
    assert not (batch / "batch_summary.json").exists()


def test_a_saved_technical_failure_halts_and_is_retried_by_the_recovery(tmp_path):
    spec = specification()
    spec["execution_policy"] = {
        "workers": 2,
        "app_iii_halt_logging": True,
        "technical_attempt_recovery": {"maximum_fresh_retries_per_assignment": 1},
    }
    batch = exited_batch(tmp_path)
    write(batch / "specification.json", spec)
    (batch / "batch_sessions.jsonl").write_text(
        json.dumps({"event": "batch_session_started", "session_id": "session-1"}) + "\n"
    )
    saved_run(
        batch,
        "fixture-a",
        "P2",
        "c2",
        error_type="TechnicalWorkflowFailure",
        technical_failure_code="openhis_readback_mismatch",
    )
    close(tmp_path, spec)
    summary = json.loads((batch / "batch_summary.json").read_text())
    record = next(case for case in summary["cases"] if case["case_id"] == "fixture-a")["attempts"]["P2"]
    assert record["technical_failure_code"] == "openhis_readback_mismatch"
    halt = summary["acceptance_progression_stop"]
    assert (halt["profile"], halt["reason_code"], halt["recorded_after_runner_exit"]) == (
        "P2",
        "openhis_readback_mismatch",
        True,
    )
    plan = batch_recovery.build_plan(batch)
    assert {(row["case_id"], row["profile"]): row["recovery_reason"] for row in plan["assignments"]}[
        "fixture-a", "P2"
    ] == "retry_not_finished"


def test_closing_skips_a_capture_that_never_started(tmp_path, monkeypatch):
    from twinhospital.linked import batch_observation

    monkeypatch.setattr(batch_observation, "deployment_metadata", lambda *_: {"fixture": True})
    args = Namespace(capture_native=True, observation_deploy=tmp_path, observation_metadata={"fixture": True})
    assert batch_observation.close_abandoned_capture(args, tmp_path / "fixture-batch") is None


def test_a_batch_held_by_a_live_runner_is_not_closed(tmp_path):
    batch = exited_batch(tmp_path)
    with (batch / "batch.lock").open("w") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        with pytest.raises(BlockingIOError):
            close(tmp_path)
    assert not (batch / "batch_summary.json").exists()


def test_plan_reruns_unfinished_assignments_and_carries_the_intake_reports(tmp_path):
    batch = exited_batch(tmp_path)
    close(tmp_path)
    plan = batch_recovery.build_plan(batch)
    assert {(row["case_id"], row["profile"]): row["recovery_reason"] for row in plan["assignments"]} == {
        ("fixture-a", "P2"): "interrupted",
        ("fixture-b", "P1"): "not_started",
        ("fixture-b", "P2"): "retry_not_finished",
    }
    assert plan["kept_final_statuses"] == {"completed": 1}
    assert plan["planned_assignments"] == 3 and plan["selected_case_count"] == 2
    recovery = tmp_path / "recovery"
    assert batch_recovery.seed_intake_reports(plan, recovery) == 1
    assert (recovery / "intake_reports" / "frozen.json").read_bytes() == (
        batch / "intake_reports" / "frozen.json"
    ).read_bytes()
    write(batch / "intake_reports" / "frozen.json", {"report": "changed"})
    with pytest.raises(ValueError, match="changed"):
        batch_recovery.seed_intake_reports(plan, tmp_path / "another")


def test_plan_refuses_open_or_finished_batches(tmp_path):
    batch = exited_batch(tmp_path)
    with pytest.raises(ValueError, match="close it first"):
        batch_recovery.build_plan(batch)
    close(tmp_path)
    summary = json.loads((batch / "batch_summary.json").read_text())
    summary["native_observation"] = {"status": "quarantined_unresolved"}
    write(batch / "batch_summary.json", summary)
    with pytest.raises(ValueError, match="Reconcile"):
        batch_recovery.build_plan(batch)
    for case in summary["cases"]:
        for record in case["attempts"].values():
            record.clear()
            record.update(status="completed", config_id="c1")
    summary["native_observation"] = {"status": "closed"}
    write(batch / "batch_summary.json", summary)
    with pytest.raises(ValueError, match="nothing to recover"):
        batch_recovery.build_plan(batch)


def test_recovery_must_repeat_the_source_setup():
    source, current = specification(), specification("fixture-batch-r1")
    current["execution_policy"] = {"workers": 4}
    current["native_observation"] = {"source_hashes": {}, "workflow_policy_hash": "new"}
    source["native_observation"] = {"source_hashes": {}, "workflow_policy_hash": "old"}
    batch_recovery.require_same_setup(source, current)
    current["code_hashes"] = {"run_batch.py": "b" * 64}
    with pytest.raises(ValueError, match="code_hashes"):
        batch_recovery.require_same_setup(source, current)
    current = specification("fixture-batch-r1")
    current["linked_acceptance"] = {**current["linked_acceptance"], "profiles": PROFILES[:1]}
    with pytest.raises(ValueError, match="profiles"):
        batch_recovery.require_same_setup(source, current)


def test_assignment_freeze_accepts_a_recovery_plan():
    profiles, _ = linked_profiles(MODELS, factorial=True, scenario_design=EMERGENCY_V3)
    label = sorted(profiles)[0]
    row = {
        "case_id": "fixture-a",
        "profile": label,
        "group": "copd",
        "config_id": linked_config_id(profiles[label]),
        "recovery_reason": "interrupted",
    }
    plan = {
        "version": batch_recovery.PLAN_VERSION,
        "source_case_count": 2,
        "selected_case_count": 1,
        "planned_assignments": 1,
        "assignments": [row],
    }
    frozen = freeze({"profiles": []}, plan, CASES, profiles, plan_sha256="0" * 64)
    assert frozen["version"] == REPEAT_VERSION
    assert frozen["selection_scope"] == "unfinished_assignments_of_an_interrupted_batch"
    plan["assignments"] = [{**row, "recovery_reason": "clinical_failure"}]
    with pytest.raises(ValueError, match="historical attribution"):
        freeze({"profiles": []}, plan, CASES, profiles, plan_sha256="0" * 64)


def test_report_rows_replace_only_rerun_assignments():
    earlier = {
        ("fixture-a", "c1"): {"status": "completed"},
        ("fixture-a", "c2"): {"status": "interrupted_process_exit"},
    }
    plan = {
        "source_batch_name": "fixture-batch",
        "planned_assignments": 1,
        "rerun_reasons": {"interrupted": 1},
        "assignments": [{"case_id": "fixture-a", "config_id": "c2", "source_status": "interrupted_process_exit"}],
    }
    merged = batch_recovery.merge_rows(earlier, {("fixture-a", "c2"): {"status": "completed"}}, plan, "r1")
    assert merged["fixture-a", "c1"] == {"status": "completed"}
    assert merged["fixture-a", "c2"] == {
        "status": "completed",
        "recovered_in_batch": "r1",
        "source_status": "interrupted_process_exit",
    }
    earlier["fixture-a", "c2"] = {"status": "failed"}
    with pytest.raises(ValueError, match="changed"):
        batch_recovery.merge_rows(earlier, {("fixture-a", "c2"): {"status": "completed"}}, plan, "r1")
    lineage = batch_recovery.recovery_summary(None, plan, "r1")
    assert lineage["batches"] == ["fixture-batch", "r1"] and lineage["recoveries"][0]["rerun_assignments"] == 1


def test_halt_counts_add_across_batches():
    one = {"status": "observed", "counts": {"model": {"copd": 1, "uti": 0, "total": 1}}}
    two = {"status": "observed", "counts": {"model": {"copd": 0, "uti": 2, "total": 2}}}
    merged = batch_recovery.merge_halt_counts(one, two)
    assert merged["counts"] == {"model": {"copd": 1, "uti": 2, "total": 3}}
    assert (
        batch_recovery.merge_halt_counts(merged, {"status": "halt_log_incomplete", "counts": None})["status"]
        == "halt_log_incomplete"
    )


def workflow_window(workers):
    window = json.loads((CONFIG_DIR / "workflow.template.json").read_text())
    window.update(scenario_design=EMERGENCY_V3, end_boundary=WINDOW_END, constraints=list(WINDOW_CONSTRAINTS))
    window["resources"].pop("cash_settlement", None)
    window.setdefault("ed_prescribing_task", "select_and_sign_regimen")
    window["resources"]["model_endpoint"] = "http://127.0.0.1:18000/v1"
    now = datetime.now(UTC) - timedelta(hours=1)
    window["frozen_at"] = now.isoformat()
    window["submission_window"].update(opens_at=now.isoformat(), closes_at=(now + timedelta(hours=72)).isoformat())
    window["workers"] = workers
    validate_window(window, workers=workers, now=now, scenario_design=EMERGENCY_V3)
    return window


def test_recovery_configuration_reuses_inputs_and_starts_a_fresh_window(tmp_path):
    source = tmp_path / "source"
    exited_batch(source / "batches")
    close(source / "batches")
    write(source / "workflow.local.json", workflow_window(2))
    fields = {
        "mode": "comparison",
        "batch": "fixture-batch",
        "scenario_design": EMERGENCY_V3,
        "his_interface": "fhir-r4",
        "his_url": f"http://127.0.0.1:{isolated_port()}/api/app",
        "medication_names_only": True,
        "manifest": "manifest.local.json",
        "provider_config": "provider.local.json",
        "key_file": "api.key",
        "batches": "batches",
        "model_evidence": "model_calls",
        "ledger": "budget.sqlite",
        "workers": 2,
        "workflow_policy": "workflow.local.json",
        "native_fixtures": ["fixtures/products.sql"],
    }
    write(source / "run.local.json", fields)
    plan_recovery(RunConfig(source / "run.local.json"), "fixture-batch-r1", tmp_path / "recovery")
    recovery = RunConfig(tmp_path / "recovery" / "run.local.json")
    assert recovery.name == "fixture-batch-r1" and recovery.mode == "comparison"
    assert recovery.path("key_file") == (source / "api.key").resolve()
    assert recovery.path("manifest") == (source / "manifest.local.json").resolve()
    assert recovery.path("ledger") == (source / "budget.sqlite").resolve()
    assert recovery.path("launcher_state") == (tmp_path / "recovery" / "handoff_runs").resolve()
    assert recovery.batch == (tmp_path / "recovery" / "batches" / "fixture-batch-r1").resolve()
    assert recovery.fields["native_fixtures"] == [str((source / "fixtures/products.sql").resolve())]
    plan = json.loads(recovery.path("assignment_plan").read_text())
    assert plan["version"] == batch_recovery.PLAN_VERSION and plan["planned_assignments"] == 3
    window = json.loads(recovery.path("workflow_policy").read_text())
    assert (
        window["submission_window"]["opens_at"]
        > json.loads((source / "workflow.local.json").read_text())["submission_window"]["opens_at"]
    )
    with pytest.raises(ValueError, match="new safe name"):
        plan_recovery(RunConfig(source / "run.local.json"), "fixture-batch", tmp_path / "again")
    inside = REPOSITORY_ROOT / "fixture-recovery-config"
    with pytest.raises(ValueError, match="outside the checkout"):
        plan_recovery(RunConfig(source / "run.local.json"), "fixture-batch-r2", inside)
    assert not inside.exists()


def test_report_merges_a_recovery_batch_into_its_source(tmp_path, monkeypatch):
    from hashlib import sha256

    from test_medication_names import MODELS as NAME_MODELS
    from test_medication_names import catalogue
    from test_soap_visit import SoapActors, SoapHIS, soap_case
    from twinhospital.handoff.medication_name_results import write_medication_name_report
    from twinhospital.linked import assignment_repeat, run_batch
    from twinhospital.linked.clinical import LinkedEncounterRunner
    from twinhospital.linked.contracts import digest, runtime_case
    from twinhospital.linked.formulary_search import FormularyDirectory
    from twinhospital.linked.run_batch import record_batch_event
    from twinhospital.linked.workflow_events import halt_policy

    directory = FormularyDirectory(catalogue())
    case = soap_case(directory)
    bundle = tmp_path / "inputs"
    (bundle / "cases").mkdir(parents=True)
    (bundle / "formulary_directory.json").write_text(json.dumps(catalogue()))
    case_path = bundle / "cases" / "example.json"
    case_path.write_text(json.dumps(case))
    rows = [{**case, "path": str(case_path)}]
    profiles, _ = linked_profiles(NAME_MODELS["tool_models"], factorial=True, scenario_design=EMERGENCY_V3)
    finished, interrupted = sorted(profiles)[:2]
    profile_rows = [
        {
            "label": label,
            "config_id": linked_config_id(profiles[label]),
            "conditions": {task: value.to_dict() for task, value in profiles[label].items()},
        }
        for label in (finished, interrupted)
    ]

    def run(batch, label):
        runner = LinkedEncounterRunner(
            SoapActors(),
            SoapHIS(),
            medication_directory=directory,
            close_prescription_loop=True,
            medication_names_only=True,
            shared_intake_directory=batch / "intake_reports",
            output_dir=batch / "example" / label / "runs",
        )
        result = runner.run_case(case, run_id=f"{batch.name}:example:{label}", **profiles[label])
        assert result["status"] == "completed", result.get("failure_reason")
        return {
            "status": "completed",
            "config_id": result["config_id"],
            "result_path": str(next(cast(Path, runner.output_dir).glob("*/run.json"))),
        }

    def close_batch(batch, spec, attempts):
        write(batch / "specification.json", spec)
        journal = batch / "batch_sessions.jsonl"
        record_batch_event(journal, "batch_session_started", session_id=batch.name)
        record_batch_event(journal, "case_dispatched", session_id=batch.name, case_id="example")
        record_batch_event(journal, "batch_session_finished", session_id=batch.name)
        write(
            batch / "batch_summary.json",
            {"session_started_at": batch.name, "cases": [{"case_id": "example", "attempts": attempts}]},
        )

    code = {"batch_recovery.py": "1" * 64, "emergency.py": "2" * 64}
    source_spec = {
        "batch": "pilot",
        "mode": "linked-acceptance",
        "medication_names_only": True,
        "scenario_design": EMERGENCY_V3,
        "prescribing_diagnosis": "own_assessment",
        "models": NAME_MODELS,
        "code_hashes": code,
        "execution_policy": {"app_iii_halt_logging": "first_classified_terminal_anomaly_per_session"},
        "cases": [{"case_id": "example", "group": case["group"], "runtime_input_hash": digest(runtime_case(case))}],
        "linked_acceptance": {"profiles": profile_rows, "planned_unique_encounters": 2},
    }
    source = tmp_path / "pilot"
    close_batch(
        source,
        source_spec,
        {
            finished: run(source, finished),
            interrupted: {"status": "interrupted_process_exit", "config_id": linked_config_id(profiles[interrupted])},
        },
    )
    plan = batch_recovery.build_plan(source)
    plan_bytes = json.dumps(plan).encode()
    # The recovery batch records encounter anomalies; its source ran under the first-anomaly policy.
    repeat = assignment_repeat.freeze(
        source_spec["linked_acceptance"], plan, [case], profiles, plan_sha256=sha256(plan_bytes).hexdigest()
    )
    recovery_spec = {**source_spec, "batch": "pilot-r1", "execution_policy": halt_policy(), "linked_acceptance": repeat}
    recovery = tmp_path / "pilot-r1"
    close_batch(recovery, recovery_spec, {interrupted: run(recovery, interrupted)})

    report = write_medication_name_report(recovery, rows, None, tmp_path / "results")
    assert report["planned"] == 2 and report["assignment_statuses"] == {"completed": 2}
    assert report["interruption_recovery"]["batches"] == ["pilot", "pilot-r1"]
    assert report["interruption_recovery"]["recoveries"][0]["source_statuses"] == {"interrupted_process_exit": 1}
    assert report["app_iii_workflow_halts"]["status"] == "observed"
    anomalies = report["app_iii_workflow_anomalies"]
    assert (anomalies["status"], anomalies["batches_without_anomaly_recording"]) == ("partially_recorded", ["pilot"])
    assert [row["halt_policy"] for row in anomalies["by_batch"]] == [
        "first_classified_terminal_anomaly_per_session",
        "encounter_anomalies_per_assignment_v1",
    ]
    assert not any(row["total"] for row in anomalies["counts"].values())
    merged = json.loads((tmp_path / "results" / "medication_names_workflow" / "assignments.private.json").read_text())
    assert sorted(row.get("recovered_in_batch") for row in merged if "recovered_in_batch" in row) == ["pilot-r1"]

    write(recovery / "specification.json", {**recovery_spec, "models": {**NAME_MODELS, "role_model": "other"}})
    with pytest.raises(ValueError, match="Differs in: models"):
        write_medication_name_report(recovery, rows, None, tmp_path / "other")

    # An amendment planned from the recovery batch reruns an assignment that finished in the first batch.
    write(recovery / "specification.json", recovery_spec)
    monkeypatch.setitem(
        batch_recovery.AMENDMENTS,
        "fixture_amendment",
        {
            **batch_recovery.AMENDMENTS["report_reading_fact_excerpt_v1"],
            "preconsult_workflows": tuple(row["conditions"]["preconsult"]["workflow"] for row in profile_rows),
            "attempt_affected": lambda where, attempt: where.name == "pilot" and attempt["status"] == "completed",
        },
    )
    amended_code = {**code, "emergency.py": "5" * 64}
    monkeypatch.setattr(run_batch, "code_fingerprint", lambda: amended_code)
    amended = batch_recovery.build_plan(recovery, amendment="fixture_amendment")
    assert [(row["profile"], row["recovery_reason"], row["source_status"]) for row in amended["assignments"]] == [
        (finished, "amendment_rerun", "completed")
    ]
    amended_spec = {
        **source_spec,
        "batch": "pilot-r2",
        "code_hashes": amended_code,
        "linked_acceptance": assignment_repeat.freeze(
            source_spec["linked_acceptance"],
            amended,
            [case],
            profiles,
            plan_sha256=sha256(json.dumps(amended).encode()).hexdigest(),
        ),
    }
    second = tmp_path / "pilot-r2"
    close_batch(second, amended_spec, {finished: run(second, finished)})
    report = write_medication_name_report(second, rows, None, tmp_path / "amended")
    assert report["planned"] == 2 and report["assignment_statuses"] == {"completed": 2}
    assert report["interruption_recovery"]["batches"] == ["pilot", "pilot-r1", "pilot-r2"]
    assert report["interruption_recovery"]["recoveries"][1]["code_amendment"]["id"] == "fixture_amendment"
    merged = json.loads((tmp_path / "amended" / "medication_names_workflow" / "assignments.private.json").read_text())
    assert sorted(row.get("recovered_in_batch") for row in merged) == ["pilot-r1", "pilot-r2"]


BLOCKED = {
    "status": "failed",
    "error_type": "NativeError",
    "attempt_number": 1,
    "failure_reason": "Instance observation unresolved; no new native write dispatched",
}
REFUSED = {
    "status": "failed",
    "error_type": "NativeError",
    "attempt_number": 1,
    "failure_reason": "HTTP 400 on /outpatientRegistration/payRegisterFee",
}


def test_a_quarantine_interrupts_the_attempts_in_flight_and_a_refusal_is_a_technical_failure():
    assert batch_recovery.recovery_reason(BLOCKED, 1, prior_technical_attempts=5) == "interrupted"
    assert batch_recovery.technical_failure_code(BLOCKED) is None
    assert batch_recovery.technical_failure_code(REFUSED) == "openhis_request_refused"
    assert batch_recovery.recovery_reason(REFUSED, 1) == "retry_not_finished"
    assert batch_recovery.recovery_reason(REFUSED, 1, prior_technical_attempts=1) is None
    # A business rejection and any other failure keep their final result.
    assert batch_recovery.recovery_reason({**REFUSED, "failure_reason": "/document/save rejected E1: x"}, 1) is None
    assert batch_recovery.recovery_reason({**BLOCKED, "error_type": "WorkflowFailure"}, 1) is None


def test_the_quarantine_amendment_reruns_those_failures_along_the_lineage(tmp_path, monkeypatch):
    from twinhospital.linked import run_batch

    old = {"batch_recovery.py": "1" * 64, "run_batch.py": "3" * 64}
    new = {**old, "batch_recovery.py": "4" * 64}
    amendment = "openhis_quarantine_recovery_v1"
    source = closed_batch(
        tmp_path,
        "source",
        {
            ("fixture-a", "P1"): {**REFUSED, "config_id": "c1"},
            ("fixture-a", "P2"): {"status": "completed", "config_id": "c2"},
            ("fixture-b", "P1"): {**BLOCKED, "config_id": "c1"},
            ("fixture-b", "P2"): {"status": "not_run_workflow_halt", "config_id": "c2"},
        },
        code=old,
    )
    # Code without the amendment kept both failures final and reran only the unstarted assignment.
    kept_final = {
        "version": batch_recovery.PLAN_VERSION,
        "source_batch": str(source),
        "assignments": [
            {
                "case_id": "fixture-b",
                "profile": "P2",
                "config_id": "c2",
                "source_status": "not_run_workflow_halt",
                "recovery_reason": "not_started",
                "prior_technical_attempts": 0,
            }
        ],
    }
    later = closed_batch(
        tmp_path,
        "source-r1",
        {("fixture-b", "P2"): {"status": "completed", "config_id": "c2"}},
        plan=kept_final,
        code=old,
    )
    monkeypatch.setattr(run_batch, "code_fingerprint", lambda: new)
    plan = batch_recovery.build_plan(later, amendment=amendment)
    assert {
        (row["case_id"], row["profile"]): (row["recovery_reason"], row["prior_technical_attempts"])
        for row in plan["assignments"]
    } == {("fixture-a", "P1"): ("retry_not_finished", 1), ("fixture-b", "P1"): ("interrupted", 0)}
    assert plan["kept_final_statuses"] == {"completed": 2}
    assert plan["code_amendment"]["files"] == ["batch_recovery.py"]
    later_spec = json.loads((later / "specification.json").read_text())
    batch_recovery.require_same_setup(
        later_spec,
        {
            **later_spec,
            "batch": "source-r2",
            "code_hashes": new,
            "linked_acceptance": {**later_spec["linked_acceptance"], "assignment_plan": plan},
        },
    )


def test_a_later_amendment_keeps_the_retry_count_an_earlier_amendment_recorded(tmp_path, monkeypatch):
    from twinhospital.linked import run_batch

    original = {"batch_recovery.py": "1" * 64, "emergency.py": "2" * 64, "run_batch.py": "3" * 64}
    excerpt = {**original, "batch_recovery.py": "4" * 64, "emergency.py": "5" * 64}
    quarantine = {**excerpt, "batch_recovery.py": "6" * 64}
    path = tmp_path / "runs" / "rejected" / "run.json"
    write(path, {"events": [{"event": "role_response_schema_invalid", "phase": "report_reading_before_consultation"}]})
    rejected = {**TECHNICAL, "config_id": "c2", "result_path": str(path)}
    halted = {"status": "not_run_workflow_halt", "config_id": "c2"}
    source = closed_batch(
        tmp_path,
        "source",
        {
            ("fixture-a", "P1"): {"status": "completed", "config_id": "c1"},
            ("fixture-a", "P2"): {**rejected, "attempt_number": 2},
            ("fixture-b", "P1"): {"status": "completed", "config_id": "c1"},
            ("fixture-b", "P2"): halted,
        },
        profiles=READING[:2],
        code=original,
        prior={("fixture-a", "P2"): [rejected]},
    )
    monkeypatch.setattr(run_batch, "code_fingerprint", lambda: excerpt)
    first = batch_recovery.build_plan(source, amendment="report_reading_fact_excerpt_v1")
    assert {(row["case_id"], row["profile"]): row["prior_technical_attempts"] for row in first["assignments"]} == {
        ("fixture-a", "P2"): 0,
        ("fixture-b", "P2"): 0,
    }
    # The rerun completed; the other assignment was cut off by a halt again.
    rerun = closed_batch(
        tmp_path,
        "source-r1",
        {("fixture-a", "P2"): {"status": "completed", "config_id": "c2"}, ("fixture-b", "P2"): halted},
        plan=first,
        profiles=READING[:2],
        code=excerpt,
    )
    monkeypatch.setattr(run_batch, "code_fingerprint", lambda: quarantine)
    second = batch_recovery.build_plan(rerun, amendment="openhis_quarantine_recovery_v1")
    # The two rejected report readings do not count again: the completion is within the limit.
    assert [(row["case_id"], row["profile"], row["recovery_reason"]) for row in second["assignments"]] == [
        ("fixture-b", "P2", "not_started")
    ]
    assert second["kept_final_statuses"] == {"completed": 3}


class QuarantinedDB:
    """An OpenHIS observation database that one failed request left quarantined."""

    def __init__(self, deployment_dir, session):
        self.deployment_dir = deployment_dir
        self.state = {"session_id": session, "request_id": "request_bad", "quarantined": True}
        self.window, self.rows, self.ended = [], {"adm_patient": []}, None

    def control(self):
        return dict(self.state)

    def request_events(self, session, request):
        return [row for row in self.window if row["request_window_id"] == request]

    def snapshot(self, scope):
        return json.loads(json.dumps(self.rows))

    def sql(self, text):
        assert "quarantined=false" in text and "status='active'" in text
        self.state.update(request_id=None, quarantined=False)
        return ""

    def coverage(self):
        return {"fixture": "coverage"}

    def events(self, session):
        return []

    def end(self, session, unresolved=False):
        self.ended = (session, unresolved)
        self.state["session_id"] = None


def quarantined_batch(tmp_path):
    """A closed batch whose refused registration quarantined OpenHIS, with the instance it ran on."""
    from twinhospital.linked.batch_observation import deployment_metadata

    deploy = tmp_path / "deploy"
    for name in ("manage.py", "compose.yaml", "observation-v1.sql"):
        write(deploy / name, {"fixture": name})
    (deploy / "runtime").mkdir()
    batch = closed_batch(
        tmp_path,
        "held",
        {
            ("fixture-a", "P1"): {**REFUSED, "config_id": "c1"},
            ("fixture-a", "P2"): {**BLOCKED, "config_id": "c2"},
            ("fixture-b", "P1"): {"status": "completed", "config_id": "c1"},
            ("fixture-b", "P2"): {"status": "completed", "config_id": "c2"},
        },
    )
    spec = json.loads((batch / "specification.json").read_text())
    spec["native_observation"] = deployment_metadata(deploy)
    write(batch / "specification.json", spec)
    summary = json.loads((batch / "batch_summary.json").read_text())
    summary["native_observation"] = {"status": "quarantined_unresolved"}
    write(batch / "batch_summary.json", summary)
    folder = batch / "native_observation"
    ended = (datetime.now(UTC) - timedelta(hours=1)).isoformat()
    journal = [
        {"event": "capture_started", "at": ended},
        {
            "event": "business_request_intent",
            "request_id": "request_ok",
            "operation": "/patient/createPatient",
            "scope": {},
            "at": ended,
        },
        {
            "event": "business_request_outcome",
            "request_id": "request_ok",
            "status": "response_and_readback_observed",
            "at": ended,
        },
        {
            "event": "business_request_intent",
            "request_id": "request_bad",
            "operation": "/outpatientRegistration/payRegisterFee",
            "scope": {"patient_id": "1"},
            "at": ended,
        },
        {
            "event": "business_request_outcome",
            "request_id": "request_bad",
            "status": "unresolved_quarantined",
            "error_type": "NativeError",
            "at": ended,
        },
    ]
    folder.mkdir()
    (folder / "observation_intents.jsonl").write_text("".join(json.dumps(row) + "\n" for row in journal))
    write(
        folder / "observation_session.json",
        {"session_id": "capture_fixture", "status": "quarantined_unresolved", "coverage": {"fixture": "coverage"}},
    )
    write(folder / "request_bad_before.json", {"adm_patient": []})
    write(folder / "request_bad_uncertain_after.json", {"adm_patient": []})
    return batch, spec, QuarantinedDB(deploy, "capture_fixture")


def test_reconciliation_releases_a_quarantine_that_left_no_native_effect(tmp_path):
    from twinhospital.handoff.native_reconcile import reconcile_batch

    batch, spec, db = quarantined_batch(tmp_path)
    with pytest.raises(ValueError, match="Reconcile"):
        batch_recovery.build_plan(batch)
    result = reconcile_batch(batch, spec, db)
    assert result == {
        "status": "closed",
        "previous_status": "quarantined_unresolved",
        "reconciled_requests": 1,
        "operations": ["/outpatientRegistration/payRegisterFee"],
    }
    assert db.state == {"session_id": None, "request_id": None, "quarantined": False}
    assert db.ended == ("capture_fixture", False)
    meta = json.loads((batch / "native_observation" / "observation_session.json").read_text())
    assert meta["status"] == "closed" and meta["end_reason"] == "reconciled_no_native_effect"
    assert meta["reconciliation"]["requests"][0]["window_rows"] == 0
    events = [
        json.loads(line)["event"]
        for line in (batch / "native_observation" / "observation_intents.jsonl").read_text().splitlines()
    ]
    assert events[-2:] == ["business_request_reconciled", "capture_ended"]
    summary = json.loads((batch / "batch_summary.json").read_text())
    assert summary["native_observation"]["status"] == "closed"
    assert summary["native_observation"]["reconciliation"]["requests"] == 1
    plan = batch_recovery.build_plan(batch)
    assert {(row["case_id"], row["profile"]): row["recovery_reason"] for row in plan["assignments"]} == {
        ("fixture-a", "P1"): "retry_not_finished",
        ("fixture-a", "P2"): "interrupted",
    }
    with pytest.raises(ValueError, match="no quarantined observation session"):
        reconcile_batch(batch, spec, db)


@pytest.mark.parametrize(
    ("change", "message"),
    [
        (lambda db, batch, spec: db.window.append({"request_window_id": "request_bad"}), "committed 1 native rows"),
        (lambda db, batch, spec: db.rows["adm_patient"].append({"id": 1}), "changed"),
        (lambda db, batch, spec: db.state.update(quarantined=False), "not quarantined by this batch"),
        (lambda db, batch, spec: db.state.update(request_id="request_other"), "does not show as unresolved"),
        (
            lambda db, batch, spec: spec["native_observation"]["source_hashes"].update({"manage.py": "0" * 64}),
            "deployment differs",
        ),
    ],
)
def test_reconciliation_leaves_the_quarantine_when_an_effect_is_not_ruled_out(tmp_path, change, message):
    from twinhospital.handoff.native_reconcile import reconcile_batch

    batch, spec, db = quarantined_batch(tmp_path)
    change(db, batch, spec)
    before = (batch / "batch_summary.json").read_bytes()
    with pytest.raises(ValueError, match=message):
        reconcile_batch(batch, spec, db)
    assert (batch / "batch_summary.json").read_bytes() == before and db.ended is None
    assert json.loads((batch / "native_observation" / "observation_session.json").read_text())["status"] == (
        "quarantined_unresolved"
    )


def test_reconciliation_waits_for_a_late_commit(tmp_path):
    from twinhospital.handoff.native_reconcile import SETTLE_SECONDS, reconcile_batch

    batch, spec, db = quarantined_batch(tmp_path)
    early = datetime.now(UTC) - timedelta(hours=1) + timedelta(seconds=SETTLE_SECONDS // 2)
    with pytest.raises(ValueError, match="wait"):
        reconcile_batch(batch, spec, db, now=early)
    assert db.state["quarantined"] is True


def test_the_lock_release_amendment_reruns_only_lock_refusals(tmp_path, monkeypatch):
    from twinhospital.linked import continuation, run_batch

    amendment = "continuation_lock_release_v1"
    files = batch_recovery.AMENDMENTS[amendment]["files"]
    assert set(files) == {"batch_recovery.py", "continuation.py", "native_partition.py", "study_registration.py"}
    # The rule matches the message the continuation actually raises.
    assert batch_recovery.CONTINUATION_LOCK_REFUSAL in Path(continuation.__file__).read_text(encoding="utf-8")
    old = {**dict.fromkeys(files, "1" * 64), "run_batch.py": "3" * 64}
    new = {**old, **dict.fromkeys(files, "2" * 64)}
    refused = tmp_path / "runs" / "refused" / "run.json"
    write(refused, {"status": "failed", "failure_reason": batch_recovery.CONTINUATION_LOCK_REFUSAL})
    other = tmp_path / "runs" / "other" / "run.json"
    write(other, {"status": "failed", "failure_reason": "The prescriber reached the lookup limit"})
    records = {
        ("fixture-a", "P1"): {"status": "completed", "config_id": "c1"},
        # The summary keeps the reason, or only the saved run does.
        ("fixture-a", "P2"): {
            "status": "failed",
            "config_id": "c2",
            "error_type": "ValueError",
            "failure_reason": batch_recovery.CONTINUATION_LOCK_REFUSAL,
        },
        ("fixture-b", "P1"): {"status": "failed", "config_id": "c1", "result_path": str(refused)},
        ("fixture-b", "P2"): {"status": "failed", "config_id": "c2", "result_path": str(other)},
    }
    source = closed_batch(tmp_path, "source", records, code=old)
    with pytest.raises(ValueError, match="nothing to recover"):
        batch_recovery.build_plan(source)
    monkeypatch.setattr(run_batch, "code_fingerprint", lambda: new)
    plan = batch_recovery.build_plan(source, amendment=amendment)
    assert {
        (row["case_id"], row["profile"]): (row["recovery_reason"], row["source_status"]) for row in plan["assignments"]
    } == {("fixture-a", "P2"): ("amendment_rerun", "failed"), ("fixture-b", "P1"): ("amendment_rerun", "failed")}
    assert plan["kept_final_statuses"] == {"completed": 1, "failed": 1}
    assert plan["code_amendment"]["source_code_hashes"] == dict.fromkeys(files, "1" * 64)

    # A part whose last batch reran under the amendment compares with a part that needed no rerun on the code
    # both were planned under.
    source_spec = json.loads((source / "specification.json").read_text())
    current = {
        **source_spec,
        "batch": "source-r1",
        "code_hashes": new,
        "linked_acceptance": {**source_spec["linked_acceptance"], "assignment_plan": plan},
    }
    batch_recovery.require_same_setup(source_spec, current)
    assert batch_recovery.planned_code_hashes(current) == old == batch_recovery.planned_code_hashes(source_spec)
    with pytest.raises(ValueError, match="disagrees"):
        batch_recovery.planned_code_hashes({**current, "code_hashes": {**new, "continuation.py": "9" * 64}})


def test_the_second_lock_release_amendment_also_reruns_refusals_recorded_as_driver_errors(tmp_path, monkeypatch):
    from twinhospital.linked import run_batch

    first, second = "continuation_lock_release_v1", "continuation_lock_release_v2"
    files = batch_recovery.AMENDMENTS[second]["files"]
    assert files == batch_recovery.AMENDMENTS[first]["files"]
    old = {**dict.fromkeys(files, "1" * 64), "run_batch.py": "3" * 64}
    new = {**old, **dict.fromkeys(files, "2" * 64)}
    refusal = batch_recovery.CONTINUATION_LOCK_REFUSAL
    refused = tmp_path / "runs" / "refused" / "run.json"
    write(refused, {"status": "failed", "failure_reason": refusal})

    def driver_error(config_id, reason, attempt=1):
        """run_batch's record of a dispatch that raised before the attempt saved a run: no result_path."""
        return {
            "status": "driver_error",
            "config_id": config_id,
            "error_type": "ValueError",
            "failure_reason": reason,
            "dispatch_number": 2,
            "attempt_number": attempt,
        }

    technical = {
        "status": "failed",
        "config_id": "c1",
        "error_type": "ModelCallError",
        "attempt_number": 1,
        "technical_failure_code": "fixture_technical_failure",
        "fresh_retry_queued": True,
    }
    records = {
        # A fresh retry after a technical failure, refused at its second dispatch.
        ("fixture-a", "P1"): driver_error("c1", refusal, attempt=2),
        ("fixture-a", "P2"): driver_error("c2", refusal),
        ("fixture-b", "P1"): {"status": "failed", "config_id": "c1", "result_path": str(refused)},
        ("fixture-b", "P2"): driver_error("c2", "Fictional dispatch fault"),
    }
    source = closed_batch(tmp_path, "source", records, code=old, prior={("fixture-a", "P1"): [technical]})
    monkeypatch.setattr(run_batch, "code_fingerprint", lambda: new)

    def planned(name):
        plan = batch_recovery.build_plan(source, amendment=name)
        return plan, {
            (row["case_id"], row["profile"]): (
                row["recovery_reason"],
                row["source_status"],
                row["prior_technical_attempts"],
            )
            for row in plan["assignments"]
        }

    # The first rule saw only the failed run.
    assert planned(first)[1] == {("fixture-b", "P1"): ("amendment_rerun", "failed", 0)}
    plan, rows = planned(second)
    assert rows == {
        ("fixture-a", "P1"): ("amendment_rerun", "driver_error", 1),
        ("fixture-a", "P2"): ("amendment_rerun", "driver_error", 0),
        ("fixture-b", "P1"): ("amendment_rerun", "failed", 0),
    }
    assert plan["kept_final_statuses"] == {"driver_error": 1}
    assert plan["code_amendment"]["id"] == second and plan["code_amendment"]["files"] == list(files)


def test_a_recovery_of_an_amendment_batch_continues_under_its_amendment(tmp_path, monkeypatch):
    from twinhospital.linked import run_batch

    amendment = "continuation_lock_release_v1"
    files = batch_recovery.AMENDMENTS[amendment]["files"]
    old = {**dict.fromkeys(files, "1" * 64), "run_batch.py": "3" * 64}
    new = {**old, **dict.fromkeys(files, "2" * 64)}
    refusal = {
        "status": "failed",
        "error_type": "ValueError",
        "failure_reason": batch_recovery.CONTINUATION_LOCK_REFUSAL,
    }
    source = closed_batch(
        tmp_path,
        "source",
        {
            ("fixture-a", "P1"): {"status": "completed", "config_id": "c1"},
            ("fixture-a", "P2"): {**refusal, "config_id": "c2"},
            ("fixture-b", "P1"): {**refusal, "config_id": "c1"},
            ("fixture-b", "P2"): {"status": "completed", "config_id": "c2"},
        },
        code=old,
    )
    monkeypatch.setattr(run_batch, "code_fingerprint", lambda: new)
    plan = batch_recovery.build_plan(source, amendment=amendment)
    # The amendment batch completes one rerun; the model service stops before the other.
    amended = closed_batch(
        tmp_path,
        "source-r1",
        {
            ("fixture-a", "P2"): {"status": "completed", "config_id": "c2"},
            ("fixture-b", "P1"): {"status": "not_run_provider_unavailable", "config_id": "c1"},
        },
        plan=plan,
        code=new,
    )
    follow = batch_recovery.build_plan(amended)
    assert [(row["case_id"], row["profile"], row["recovery_reason"]) for row in follow["assignments"]] == [
        ("fixture-b", "P1", "not_started")
    ]
    assert follow["code_amendment"] == plan["code_amendment"]
    amended_spec = json.loads((amended / "specification.json").read_text())
    current = {
        **amended_spec,
        "batch": "source-r2",
        "linked_acceptance": {**amended_spec["linked_acceptance"], "assignment_plan": follow},
    }
    batch_recovery.require_same_setup(amended_spec, current)
    assert batch_recovery.planned_code_hashes(current) == old
    assert (
        batch_recovery.recovery_summary(None, follow, "source-r2")["recoveries"][0]["code_amendment"]["id"] == amendment
    )
    # Declaring the amendment again would rescope it over reruns the amendment batch completed.
    with pytest.raises(ValueError, match="no amendment to declare"):
        batch_recovery.build_plan(amended, amendment=amendment)
    monkeypatch.setattr(run_batch, "code_fingerprint", lambda: old)
    with pytest.raises(ValueError, match="ran under code amendment"):
        batch_recovery.build_plan(amended)
