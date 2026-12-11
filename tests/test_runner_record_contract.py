"""Persisted JSON contracts at the encounter, attempt index and batch summary boundaries."""

import ast
import inspect
import json
import sys
from contextlib import nullcontext
from pathlib import Path
from textwrap import dedent

import pytest

from tests.support.batches import close, exited_batch, saved_run
from tests.support.workflows import configure_v3, packed_v3_bundle, profiles_v3, run_profile
from twinhospital.handoff.run import RunConfig
from twinhospital.linked import batch_observation, batch_recovery, campaign, clinical, run_batch
from twinhospital.linked.outcomes import STATUS_RULES, AttemptStatus


def test_every_emitted_status_has_a_registered_classification() -> None:
    assert set(AttemptStatus) <= STATUS_RULES.keys()
    assert {status.value for status in AttemptStatus if STATUS_RULES[status].saved_run} == {
        "completed",
        "failed",
        "incomplete_clinical_decision",
        "stopped_provider",
        "stopped_budget",
        "waiting_retry",
    }


def test_record_writers_do_not_introduce_an_unclassified_literal() -> None:
    # Guard direct writes as well as additions to AttemptStatus. Only inspect values
    # written to the attempt/run status, since event and audit statuses have other domains.
    writers = (run_batch, campaign, batch_recovery.close_records, clinical._Execution.execute)
    for writer in writers:
        tree = ast.parse(dedent(inspect.getsource(writer)))
        values = []
        for node in ast.walk(tree):
            if writer is not clinical._Execution.execute and isinstance(node, ast.Dict):
                values.extend(
                    value
                    for key, value in zip(node.keys, node.values)  # noqa: B905
                    if isinstance(key, ast.Constant) and key.value == "status"
                )
            if writer is clinical._Execution.execute:
                if isinstance(node, ast.Assign) and any(
                    ast.unparse(target) in ("self.result['status']", "status") for target in node.targets
                ):
                    values.append(node.value)
                if isinstance(node, ast.Call) and ast.unparse(node.func) == "self.result.update":
                    values.extend(arg.value for arg in node.keywords if arg.arg == "status")
        while values:
            value = values.pop()
            if isinstance(value, ast.IfExp):
                values.extend((value.body, value.orelse))
            elif isinstance(value, ast.Constant) and isinstance(value.value, str):
                assert value.value in STATUS_RULES, (writer, value.value)


def required(row: dict, kind: type, fields: str) -> None:
    for field in fields.split():
        assert type(row[field]) is kind, field


def run_contract(row: dict) -> None:
    required(
        row,
        str,
        "schema_version case_id run_id config_id group split data_kind status started_at ended_at "
        "input_hash timing_source workflow_clock_id backend scenario_design evaluation_unit prescribing_diagnosis "
        "soap_visit_policy ed_prescribing_task ed_prescribing_schedule native_registration_class "
        "document_fact_verification_policy ed_order_indication_policy ed_treatment_review_protocol ed_pharmacy_review",
    )
    required(
        row,
        dict,
        "artifacts stage_inputs clinical_quality clock_policy current_measurement_policy "
        "simulation_scope_policy response_contract_policy diagnosis_code_policy clinical_disposition_policy "
        "prescription_followthrough_policy history_access_policy medication_name_directory note_review_policy "
        "continuation_policy conditions history_query_counts workflow_event_summary measurements",
    )
    required(
        row,
        bool,
        "native_complete workflow_complete medication_names_only ed_signed_treatment_reasons "
        "ed_final_signature_requires_active_medication",
    )
    required(row, list, "events calls activities")
    required(row, int, "call_count activity_count")
    required(row, float, "wall_seconds")
    assert row["schema_version"] == "twinhospital.linked.run/1"
    assert row["evaluation_unit"] == "complete_encounter" and row["scenario_design"] == "emergency-v3"
    assert row["prescribing_diagnosis"] in {"own_assessment", "assigned"}
    assert row["native_registration_class"] == "AMB"
    assert set(row["conditions"]) == {"preconsult", "prescription", "documentation"}
    assert row["call_count"] == len(row["calls"]) and row["activity_count"] == len(row["activities"])
    assert row["source_patient_report"] is None or isinstance(row["source_patient_report"], str)
    assert STATUS_RULES[row["status"]].saved_run


def test_completed_run_json_shape(tmp_path: Path) -> None:
    label, conditions = next(iter(profiles_v3().items()))
    run_profile(tmp_path, label, conditions)
    [path] = (tmp_path / "runs").glob("*/run.json")
    row = json.loads(path.read_bytes())
    run_contract(row)
    assert row["status"] == "completed" and row["workflow_complete"] is True
    required(row, dict, "history_coverage")
    required(row, str, "patient_id encounter_id")
    assert "fulfilment" not in row


def test_v4_records_dispensing_separately_from_attempt_status(tmp_path):
    from tests.support.cited_notes import run_cited

    run_cited(tmp_path)
    [path] = (tmp_path / "runs").glob("*/run.json")
    row = json.loads(path.read_bytes())
    assert row["status"] == "completed" and row["workflow_complete"] is True
    pharmacy = row["fulfilment"]
    required(pharmacy, str, "status order_id payment_id")
    required(pharmacy, list, "lines")
    required(pharmacy, dict, "write_accounts")
    [line] = pharmacy["lines"]
    required(
        line, str, "lotNumber statusEnum preparerPractitionerName dispensingPractitionerName dispenserPractitionerId"
    )
    assert line["quantity"] == 1 and line["statusEnum"] == "COMPLETED"


def test_runner_writes_attempt_index_and_matching_summary_rows(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    bundle, assets = packed_v3_bundle(tmp_path, monkeypatch)
    dest = tmp_path / "run"
    configure_v3(monkeypatch, bundle, assets, dest, "--quick", "--his-interface", "native", "--workers", "1")
    cfg = RunConfig(dest / "run.local.json")

    class FailedRegistration:
        def execute(self, operation: str, payload: dict, context: dict) -> dict:
            assert operation == "registration.create"
            raise RuntimeError("fictional registration failure")

    monkeypatch.setattr(run_batch, "BudgetedCamelFactory", lambda *a, **kw: object())
    monkeypatch.setattr(run_batch, "NativeOpenHISPort", lambda *a, **kw: FailedRegistration())
    monkeypatch.setattr(run_batch, "PaperProtocolPort", lambda port: port)
    monkeypatch.setattr(batch_observation, "observed_batch", lambda *a: nullcontext())
    monkeypatch.setattr(batch_observation, "capture_summary", lambda *a: {"status": "closed"})
    monkeypatch.setattr(sys, "argv", cfg.command(cfg.path("provider_config"))[2:])
    run_batch.main()

    summary = json.loads((cfg.batch / "batch_summary.json").read_bytes())
    required(summary, list, "cases")
    required(summary, dict, "execution_policy budget native_observation acceptance_progression_stop")
    required(summary, str, "batch session_started_at session_finished_at evaluation_protocol clinical_evaluation")
    required(summary, float, "elapsed_seconds")
    required(summary, bool, "stopped_budget stopped_provider external_human_review_required")
    [case] = summary["cases"]
    assert set(case) == {"case_id", "attempts"}
    required(case, str, "case_id")
    required(case, dict, "attempts")
    index = json.loads((cfg.batch / case["case_id"] / "attempts.json").read_bytes())
    assert index == case
    saved = case["attempts"][run_batch.BASELINE_LABEL]
    assert saved["status"] == "failed" and saved["error_type"] == "RuntimeError"
    assert set(saved) == {
        "status",
        "native_complete",
        "call_count",
        "config_id",
        "error_type",
        "evaluation_unit",
        "result_path",
        "dispatch_number",
        "attempt_number",
        "execution_signals",
        "failure_reason",
    }
    required(saved, str, "status config_id error_type evaluation_unit result_path failure_reason")
    required(saved, bool, "native_complete")
    required(saved, int, "call_count dispatch_number attempt_number execution_signals")
    assert saved["attempt_number"] == saved["dispatch_number"] == 1
    assert saved["evaluation_unit"] == "complete_encounter"
    row = json.loads(Path(saved["result_path"]).read_bytes())
    run_contract(row)
    required(row, dict, "continuation")
    required(row, str, "workflow_policy_hash error_type failure_reason")
    assert row["patient_id"] is row["encounter_id"] is None
    assert row["workflow_complete"] is False and row["failure_reason"] == saved["failure_reason"]
    assert len(case["attempts"]) == 3
    for label, record in case["attempts"].items():
        if label != run_batch.BASELINE_LABEL:
            assert set(record) == {
                "status",
                "config_id",
                "stop_reason",
                "native_effects_started",
                "model_requests_sent",
            }
            assert record["status"] == "not_run_workflow_halt" and record["stop_reason"] == "openhis_readback_mismatch"
            assert record["native_effects_started"] is record["model_requests_sent"] is False


def test_close_indexes_saved_retry_and_preserves_prior_attempt(tmp_path: Path) -> None:
    batch = exited_batch(tmp_path)
    saved_run(
        batch,
        "fixture-b",
        "P2__retry_2",
        "c2",
        native_complete=False,
        call_count=0,
        evaluation_unit="complete_encounter",
    )
    close(tmp_path)
    summary = json.loads((batch / "batch_summary.json").read_bytes())
    for case in summary["cases"]:
        assert case == json.loads((batch / case["case_id"] / "attempts.json").read_bytes())
    row = next(case for case in summary["cases"] if case["case_id"] == "fixture-b")
    assert set(row) == {"case_id", "attempts", "prior_attempts"}
    assert row["prior_attempts"] == {
        "P2": [{"status": "failed", "config_id": "c2", "attempt_number": 1, "fresh_retry_queued": True}]
    }
    retry = row["attempts"]["P2"]
    assert retry["indexed_by"] == "close_after_runner_exit_v1" and retry["attempt_number"] == 2
    assert retry["status"] == "failed" and retry["error_type"] == "WorkflowFailure"
    required(retry, str, "status error_type config_id evaluation_unit indexed_by result_path")
    required(retry, int, "call_count attempt_number")
    required(retry, bool, "native_complete")
