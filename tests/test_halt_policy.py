"""Under the per-assignment halt policy an encounter's own anomaly is recorded and dispatch continues.
Infrastructure anomalies and the rate breaker still halt, and batches frozen under the first-anomaly
policy keep their behavior."""

import json
from fractions import Fraction
from math import comb, isclose
from threading import Event
from types import SimpleNamespace
from typing import Any, cast

import pytest

from test_batch_recovery import CASES, PROFILES, TECHNICAL, close, closed_batch, saved_run, specification, write
from twinhospital.handoff.medication_name_results import workflow_anomaly_summary, workflow_halt_summary
from twinhospital.linked import batch_recovery, continuation, run_batch, technical_attempts
from twinhospital.linked.assignment_repeat import VERSION as REPEAT_VERSION
from twinhospital.linked.linked_acceptance import BASELINE_LABEL, attempt_label
from twinhospital.linked.workflow_events import (
    ENCOUNTER_ANOMALIES,
    HALT_CATEGORIES,
    HALT_CODES,
    HaltPolicy,
    binomial_tail,
    halt_policy,
    settled_status,
    terminal_anomaly,
)

FIRST_ANOMALY = "first_classified_terminal_anomaly_per_session"
OLD = {"technical_attempt_recovery": technical_attempts.POLICY, "app_iii_halt_logging": FIRST_ANOMALY}
NEW = {"technical_attempt_recovery": technical_attempts.POLICY, **halt_policy()}
BASELINE = {"label": BASELINE_LABEL, "config_id": "fixed-config"}
SIX_CODES = [
    "repeated_formulary_lookup",
    "repeated_clinical_inquiry",
    "model_output_contract_invalid",
    "model_output_json_invalid",
    "clinical_source_mismatch",
    "prescription_validation_failed",
]


def dispatch(tmp_path, monkeypatch, outcomes, execution_policy, *, plan=None):
    """Run the dispatcher with one worker and fictional encounters.

    ``outcomes`` maps (case_id, profile) to how each attempt ends: a technical failure code, 'model:' and
    the reason code of a failed model call, or 'waiting' for a pause before a same-encounter resume. No
    code completes the attempt. With ``plan`` the batch is a recovery batch of the plan's rows.
    """
    profiles = PROFILES if plan else [BASELINE]
    config_ids = {profile["label"]: profile["config_id"] for profile in profiles}
    refs = [{"case_id": case_id, "group": "copd"} for case_id in dict.fromkeys(case for case, _ in outcomes)]
    calls = []

    def execute(ref, *, acceptance_profile, acceptance_attempt, **kwargs):
        calls.append((ref["case_id"], acceptance_profile, acceptance_attempt))
        codes = outcomes[ref["case_id"], acceptance_profile]
        code = codes[acceptance_attempt - 1] if acceptance_attempt <= len(codes) else None
        key = attempt_label(acceptance_profile, acceptance_attempt)
        path = tmp_path / ref["case_id"] / key / "run.json"
        path.parent.mkdir(parents=True, exist_ok=True)
        run = {"run_id": f"fixture:{ref['case_id']}:{key}", "status": "completed", "events": []}
        record = {"config_id": config_ids[acceptance_profile], "result_path": str(path)}
        failed = {
            "status": "failed",
            "events": [{"event": "role_response_corrected", "sequence": 1}, {"event": "run_failed", "sequence": 2}],
        }
        if code == "waiting":
            run["status"] = "waiting_retry"
            record["retry_reason"] = "registration_readback_pending"
        elif code and code.startswith("model:"):
            run.update(failed, error_type="ModelCallError", failure_reason="model call failed; request_id=fixture")
            if code != "model:":
                run["model_call_failure_code"] = code.removeprefix("model:")
        elif code:
            run.update(failed, error_type="TechnicalWorkflowFailure", technical_failure_code=code)
        path.write_text(json.dumps(run))
        return {"attempts": {key: {"status": run["status"], "error_type": run.get("error_type"), **record}}}

    queue = continuation.run_retry_queue
    monkeypatch.setattr(continuation, "run_retry_queue", lambda *a, **kw: queue(*a, retry_seconds=0, **kw))
    monkeypatch.setattr(run_batch, "execute_case_reference", execute)
    monkeypatch.setattr(run_batch, "_acceptance_progression_checks", lambda *a, **kw: {"verified": True})
    monkeypatch.setattr(run_batch, "_batch_stopped", lambda *a: False)
    acceptance = {"profiles": profiles, "factorial": False}
    spec = {"execution_policy": execution_policy}
    if plan:
        acceptance.update(version=REPEAT_VERSION, assignment_plan=plan)
        spec["linked_acceptance"] = acceptance
    log = tmp_path / "batch_sessions.jsonl"
    run_batch.record_batch_event(log, "batch_session_started", session_id="pilot")
    records, stop = run_batch.execute_continuation_schedule(
        refs,
        acceptance,
        args=SimpleNamespace(workers=1, workflow_policy_data=None),
        config={},
        mapping={},
        # The patched worker does not consult the ledger.
        ledger=None,  # pyright: ignore[reportArgumentType]
        batch_root=tmp_path,
        stop_event=Event(),
        specification=spec,
        session_log=log,
        session_id="pilot",
    )
    run_batch.record_batch_event(log, "batch_session_finished", session_id="pilot")
    events = [json.loads(line) for line in log.read_text().splitlines()]
    assignments = {(ref["case_id"], profile["config_id"]): ref for ref in refs for profile in profiles}
    report = (
        workflow_halt_summary(tmp_path, spec, assignments, {"session_started_at": "pilot"})[0],
        workflow_anomaly_summary(tmp_path, spec, assignments, {"session_started_at": "pilot"}),
    )
    return {ref["case_id"]: index for ref, index in zip(refs, records)}, stop, calls, events, report  # noqa: B905


def recorded(events):
    return [event for event in events if event["event"] == "workflow_anomaly_recorded"]


def last_records(records, label=BASELINE_LABEL):
    return {case_id: index["attempts"][label] for case_id, index in records.items()}


def test_an_encounter_anomaly_is_recorded_and_dispatch_continues(tmp_path, monkeypatch):
    outcomes = {
        ("first", BASELINE_LABEL): ["prescription_validation_failed"],
        ("second", BASELINE_LABEL): [],
        ("third", BASELINE_LABEL): [],
    }
    records, stop, calls, events, (halts, anomalies) = dispatch(tmp_path, monkeypatch, outcomes, NEW)
    assert stop is None
    # Every assignment ran, and the technical failure got its fresh retry in the same batch.
    assert calls == [
        ("first", BASELINE_LABEL, 1),
        ("second", BASELINE_LABEL, 1),
        ("third", BASELINE_LABEL, 1),
        ("first", BASELINE_LABEL, 2),
    ]
    assert {case: record["status"] for case, record in last_records(records).items()} == dict.fromkeys(
        ("first", "second", "third"), "completed"
    )
    earlier = records["first"]["prior_attempts"][BASELINE_LABEL][0]
    assert (earlier["status"], earlier["technical_failure_code"]) == ("failed", "prescription_validation_failed")
    assert [
        {key: value for key, value in event.items() if key not in {"event", "observed_at"}}
        for event in recorded(events)
    ] == [
        {
            "session_id": "pilot",
            "category": "prescription_encoding_or_validation",
            "reason_code": "prescription_validation_failed",
            "run_id": f"fixture:first:{BASELINE_LABEL}",
            "source_event_sequence": 1,
            "case_id": "first",
            "config_id": "fixed-config",
            "profile": BASELINE_LABEL,
            "attempt_number": 1,
            "dispatch_number": 1,
        }
    ]
    assert not any(event["event"] == "workflow_halt_triggered" for event in events)
    assert halts["status"] == "observed" and not any(row["total"] for row in halts["counts"].values())
    assert anomalies["status"] == "observed" and set(anomalies["counts"]) == set(HALT_CATEGORIES[:4])
    assert anomalies["counts"]["prescription_encoding_or_validation"] == {
        "prescription_validation_failed": 1,
        "total": 1,
    }
    assert sum(row["total"] for row in anomalies["counts"].values()) == 1


def test_an_openhis_anomaly_still_halts_at_its_first_occurrence(tmp_path, monkeypatch):
    code, category = "openhis_readback_mismatch", "openhis_write_or_readback"
    outcomes = {("first", BASELINE_LABEL): [code], ("next", BASELINE_LABEL): [], ("last", BASELINE_LABEL): []}
    records, stop, calls, events, (halts, anomalies) = dispatch(tmp_path, monkeypatch, outcomes, NEW)
    stop = cast(dict[str, Any], stop)
    assert calls == [("first", BASELINE_LABEL, 1)]
    assert (stop["category"], stop["reason_code"], stop["case_id"]) == (category, code, "first")
    last = last_records(records)
    assert [last[case]["status"] for case in ("next", "last")] == ["not_run_workflow_halt"] * 2
    assert last["first"]["technical_failure_code"] == code and "fresh_retry_queued" not in last["first"]
    assert batch_recovery.recovery_reason(last["first"], 1) == "retry_not_finished"
    assert not recorded(events)
    assert halts["counts"][category]["total"] == 1 and sum(row["total"] for row in halts["counts"].values()) == 1
    assert anomalies["status"] == "observed" and not any(row["total"] for row in anomalies["counts"].values())


@pytest.mark.parametrize(
    ("reason", "code"),
    [
        ("completion_length_limit", "model_output_length_limit"),
        ("reasoning_returned_when_disabled", "model_output_channel_invalid"),
        ("invalid_provider_content_boundary", "model_output_channel_invalid"),
    ],
)
def test_a_model_call_that_returned_an_unusable_response_is_the_encounters_own_anomaly(
    tmp_path, monkeypatch, reason, code
):
    outcomes = {("first", BASELINE_LABEL): [f"model:{reason}"], ("next", BASELINE_LABEL): []}
    records, stop, calls, events, (halts, anomalies) = dispatch(tmp_path, monkeypatch, outcomes, NEW)
    assert stop is None and calls == [("first", BASELINE_LABEL, 1), ("next", BASELINE_LABEL, 1)]
    assert [(event["category"], event["reason_code"], event["case_id"]) for event in recorded(events)] == [
        ("model_output_format", code, "first")
    ]
    # The failure stays final: a failed model call gets no fresh retry, and a recovery batch does not rerun it.
    first = last_records(records)["first"]
    assert (first["status"], first["error_type"]) == ("failed", "ModelCallError")
    assert "technical_failure_code" not in first and batch_recovery.recovery_reason(first, 1) is None
    assert anomalies["counts"]["model_output_format"][code] == 1
    assert not any(row["total"] for row in halts["counts"].values())


@pytest.mark.parametrize(
    "reason",
    [
        "read_timeout",
        "connect_timeout",
        "http_transport_error",
        "http_503",
        "http_200",
        "provider_response_invalid",
        "returned_model_differs_from_frozen_identity",
        "",
    ],
)
def test_any_other_failed_model_call_is_a_model_service_interruption(tmp_path, monkeypatch, reason):
    # An empty reason stands for a run whose code did not record the reason code.
    outcomes = {("first", BASELINE_LABEL): [f"model:{reason}"], ("next", BASELINE_LABEL): []}
    records, stop, calls, events, (halts, _) = dispatch(tmp_path, monkeypatch, outcomes, NEW)
    stop = cast(dict[str, Any], stop)
    assert calls == [("first", BASELINE_LABEL, 1)] and not recorded(events)
    assert (stop["category"], stop["reason_code"], stop["case_id"]) == (
        "model_service_interruption",
        "model_service_interruption",
        "first",
    )
    assert last_records(records)["next"]["status"] == "not_run_workflow_halt"
    assert batch_recovery.recovery_reason(last_records(records)["first"], 1) is None
    assert halts["counts"]["model_service_interruption"]["total"] == 1


def test_the_first_anomaly_policy_counts_every_failed_model_call_as_a_service_interruption(tmp_path, monkeypatch):
    outcomes = {("first", BASELINE_LABEL): ["model:completion_length_limit"], ("next", BASELINE_LABEL): []}
    records, stop, calls, events, _ = dispatch(tmp_path, monkeypatch, outcomes, OLD)
    stop = cast(dict[str, Any], stop)
    assert calls == [("first", BASELINE_LABEL, 1)] and not recorded(events)
    assert (stop["category"], stop["reason_code"]) == ("model_service_interruption", "model_service_interruption")
    assert last_records(records)["next"]["status"] == "not_run_workflow_halt"


def test_a_stopped_model_service_is_an_interruption_under_both_policies():
    run = {
        "run_id": "fixture-run",
        "status": "stopped_provider",
        "error_type": "ProviderUnavailable",
        "model_call_failure_code": "provider_unavailable",
        "events": [],
    }
    for failures in (None, HaltPolicy(halt_policy()).model_call_failures):
        assert cast(dict[str, Any], terminal_anomaly(run, failures))["reason_code"] == "model_service_interruption"
        assert cast(
            dict[str, Any],
            terminal_anomaly(
                {
                    **run,
                    "status": "failed",
                    "error_type": "ModelCallError",
                    "model_call_failure_code": "completion_length_limit",
                },
                failures,
            ),
        )["reason_code"] == ("model_service_interruption" if failures is None else "model_output_length_limit")
    assert HaltPolicy({"app_iii_halt_logging": FIRST_ANOMALY}).model_call_failures is None


@pytest.mark.parametrize(
    ("reply", "reason", "code"),
    [
        ("length", "completion_length_limit", "model_output_length_limit"),
        ("reasoning", "reasoning_returned_when_disabled", "model_output_channel_invalid"),
        ("model", "returned_model_differs_from_frozen_identity", "model_service_interruption"),
        ("unavailable", "http_503", "model_service_interruption"),
    ],
)
def test_the_provider_reason_code_tells_an_unusable_response_from_a_failed_service(tmp_path, reply, reason, code):
    from test_provider_profile import HTTP, profile
    from twinhospital.linked.provider import BudgetedTransport, BudgetLedger, ModelCallError

    class Replies(HTTP):
        def post(self, url, **kwargs):
            response = super().post(url, **kwargs)
            choice = response.value["choices"][0]
            if reply == "length":
                choice["finish_reason"] = "length"
            elif reply == "reasoning":
                choice["message"]["reasoning_content"] = "Fixture reasoning"
            elif reply == "model":
                response.value["model"] = "other-fixture-model"
            else:
                response.status_code, response.value = 503, {"error": {"message": "fixture unavailable"}}
            return response

    config = profile()
    transport = BudgetedTransport(
        config,
        BudgetLedger(tmp_path / "fees.sqlite", None),
        tmp_path / "calls",
        key="fictional-test-key",
        http_session=Replies(),
    )
    with pytest.raises(ModelCallError) as failure:
        transport.complete(
            [], model=config["role_model"], case_id="fiction", role="doctor", data_kind="synthetic_independent"
        )
    assert failure.value.reason_code == reason
    run = {
        "run_id": "fixture-run",
        "status": "failed",
        "error_type": "ModelCallError",
        "model_call_failure_code": failure.value.reason_code,
        "events": [],
    }
    assert (
        cast(dict[str, Any], terminal_anomaly(run, HaltPolicy(halt_policy()).model_call_failures))["reason_code"]
        == code
    )


def test_a_run_records_the_reason_code_of_the_model_call_that_ended_it(tmp_path):
    from test_medication_names import MODELS, RecordedRole, catalogue
    from twinhospital.linked.clinical import LinkedEncounterRunner
    from twinhospital.linked.formulary_search import FormularyDirectory
    from twinhospital.linked.linked_acceptance import linked_profiles
    from twinhospital.linked.provider import ModelCallError
    from twinhospital.linked.scenario_design import EMERGENCY_V3

    class Truncated(RecordedRole):
        def respond(self, observation):
            raise ModelCallError(
                "model call failed; request_id=fixture", request_id="fixture", reason_code="completion_length_limit"
            )

    from test_soap_visit import SoapActors, SoapHIS, soap_case

    class Actors(SoapActors):
        # The fixture binds the role session used in this halt case.
        def session(self, scope, role, family):  # pyright: ignore[reportIncompatibleMethodOverride]
            return Truncated(role, family)

    directory = FormularyDirectory(catalogue())
    profiles, _ = linked_profiles(MODELS["tool_models"], factorial=True, scenario_design=EMERGENCY_V3)
    runner = LinkedEncounterRunner(
        Actors(),
        SoapHIS(),
        medication_directory=directory,
        close_prescription_loop=True,
        medication_names_only=True,
        shared_intake_directory=tmp_path / "intake_reports",
        output_dir=tmp_path / "runs",
    )
    result = runner.run_case(soap_case(directory), run_id="fixture:model-call", **profiles[sorted(profiles)[0]])
    assert (result["status"], result["error_type"], result["model_call_failure_code"]) == (
        "failed",
        "ModelCallError",
        "completion_length_limit",
    )
    assert cast(dict[str, Any], terminal_anomaly(result, HaltPolicy(halt_policy()).model_call_failures))[
        "reason_code"
    ] == ("model_output_length_limit")
    assert cast(dict[str, Any], terminal_anomaly(result))["reason_code"] == "model_service_interruption"


def test_a_same_encounter_resume_at_its_limit_still_halts(tmp_path, monkeypatch):
    outcomes = {("paused", BASELINE_LABEL): ["waiting"], ("other", BASELINE_LABEL): []}
    records, stop, calls, events, _ = dispatch(tmp_path, monkeypatch, outcomes, NEW)
    stop = cast(dict[str, Any], stop)
    limit = technical_attempts.POLICY["maximum_same_encounter_resumes_per_attempt"]
    assert calls.count(("paused", BASELINE_LABEL, 1)) == limit + 1
    assert (stop["category"], stop["reason_code"], stop["dispatch_number"]) == (
        "openhis_write_or_readback",
        "registration_readback_pending",
        limit + 1,
    )
    assert last_records(records)["paused"]["same_encounter_retry_limit_reached"] is True
    assert not recorded(events)


def test_the_rate_breaker_halts_when_one_reason_code_recurs(tmp_path, monkeypatch):
    code = "prescription_validation_failed"
    outcomes = {(f"case-{n}", BASELINE_LABEL): [code] if n < 3 else [] for n in range(6)}
    records, stop, calls, events, (halts, anomalies) = dispatch(tmp_path, monkeypatch, outcomes, NEW)
    stop = cast(dict[str, Any], stop)
    assert calls == [(f"case-{n}", BASELINE_LABEL, 1) for n in range(3)]
    assert {
        key: stop[key]
        for key in (
            "category",
            "reason_code",
            "breaker_rule",
            "anomaly_category",
            "anomaly_reason_code",
            "anomaly_attempts",
            "settled_attempts",
            "run_id",
            "case_id",
            "attempt_number",
            "dispatch_number",
        )
    } == {
        "category": "encounter_anomaly_rate",
        "reason_code": "encounter_anomaly_rate",
        "breaker_rule": "per_reason_code",
        "anomaly_category": "prescription_encoding_or_validation",
        "anomaly_reason_code": code,
        "anomaly_attempts": 3,
        "settled_attempts": 3,
        "run_id": f"fixture:case-2:{BASELINE_LABEL}",
        "case_id": "case-2",
        "attempt_number": 1,
        "dispatch_number": 1,
    }
    # P(X >= 3) for X ~ Binomial(3, 0.05) is 0.05 ** 3, below the false alarm probability of 0.001.
    assert (stop["tail_probability"], stop["tolerated_rate"], stop["false_alarm_probability"]) == (
        pytest.approx(0.05**3),
        0.05,
        0.001,
    )
    last = last_records(records)
    assert [(last[f"case-{n}"]["status"], last[f"case-{n}"].get("stop_reason")) for n in range(3, 6)] == [
        ("not_run_workflow_halt", "encounter_anomaly_rate")
    ] * 3
    # The retries queued before the halt stay unstarted, and the halting attempt queues none.
    assert all("queued_retry_not_started" in last[f"case-{n}"] for n in range(2))
    assert "fresh_retry_queued" not in last["case-2"]
    assert [batch_recovery.recovery_reason(last[f"case-{n}"], 1) for n in range(6)] == (
        ["retry_not_finished"] * 3 + ["not_started"] * 3
    )
    assert len(recorded(events)) == 3
    assert [
        event["event"] for event in events if event["event"] in {"workflow_anomaly_recorded", "workflow_halt_triggered"}
    ][-2:] == ["workflow_anomaly_recorded", "workflow_halt_triggered"]
    assert halts["counts"]["encounter_anomaly_rate"] == {
        "type2_diabetes": 0,
        "heart_failure": 0,
        "copd": 1,
        "pneumonia": 0,
        "uti": 0,
        "total": 1,
    }
    assert sum(row["total"] for row in halts["counts"].values()) == 1
    assert anomalies["counts"]["prescription_encoding_or_validation"][code] == 3


def test_the_rate_breaker_halts_when_encounter_anomalies_recur_together(tmp_path, monkeypatch):
    # One completed attempt, then four failures with four different reason codes. No code recurs, but
    # 4 anomalies among 5 settled attempts are too many at a tolerated rate of 10%; 3 among 4 were not.
    outcomes = {("case-0", BASELINE_LABEL): []}
    outcomes.update({(f"case-{n}", BASELINE_LABEL): [code] for n, code in enumerate(SIX_CODES[:4], start=1)})
    outcomes["case-5", BASELINE_LABEL] = []
    records, stop, calls, events, (_, anomalies) = dispatch(tmp_path, monkeypatch, outcomes, NEW)
    stop = cast(dict[str, Any], stop)
    assert len(calls) == 5 and len(recorded(events)) == 4
    assert (
        stop["breaker_rule"],
        stop["anomaly_reason_code"],
        stop["anomaly_attempts"],
        stop["settled_attempts"],
        stop["tolerated_rate"],
        stop["false_alarm_probability"],
    ) == ("all_recorded_categories", SIX_CODES[3], 4, 5, 0.10, 0.001)
    assert stop["tail_probability"] == pytest.approx(float(exact_tail(4, 5, Fraction(1, 10))))
    assert last_records(records)["case-5"]["status"] == "not_run_workflow_halt"
    assert {category: row["total"] for category, row in anomalies["counts"].items()} == {
        "repeated_interaction": 2,
        "model_output_format": 2,
        "clinical_evidence_delivery": 0,
        "prescription_encoding_or_validation": 0,
    }


def trigger(code):
    return {"category": HALT_CODES[code], "reason_code": code, "run_id": "fixture-run", "source_event_sequence": 1}


def breaker(completed, codes):
    """The halt triggers of a session that settles ``completed`` attempts, then one failed attempt per code."""
    policy = HaltPolicy(halt_policy())
    for _ in range(completed):
        policy.settle("completed")
    halts = []
    for code in codes:
        policy.settle("failed")
        anomaly, halt = policy.observe(trigger(code))
        assert anomaly == trigger(code)
        halts.append(halt)
    return halts


def exact_tail(k, n, rate):
    """P(X >= k) for X ~ Binomial(n, rate), with ``rate`` a Fraction, summed directly in integers."""
    a, b = rate.numerator, rate.denominator
    return Fraction(sum(comb(n, i) * a**i * (b - a) ** (n - i) for i in range(max(k, 0), n + 1)), b**n)


def exact_halt(completed, codes):
    """Where the exact rule first halts ``breaker(completed, codes)``: the anomaly's index, the test, the
    anomaly count, the settled attempts and the tail; None if it never halts."""
    rule = halt_policy()["encounter_anomaly_dispatch"]["rate_breaker"]
    for index, code in enumerate(codes):
        settled = completed + index + 1
        for name, count in (
            ("per_reason_code", codes[: index + 1].count(code)),
            ("all_recorded_categories", index + 1),
        ):
            # The frozen decimal parameters as exact fractions: 0.05 is 1/20, 0.001 is 1/1000.
            rate, bound = (Fraction(repr(rule[name][key])) for key in ("tolerated_rate", "false_alarm_probability"))
            tail = exact_tail(count, settled, rate)
            if tail < bound:
                return index, name, count, settled, tail
    return None


def test_the_binomial_tail_equals_a_direct_sum():
    for rate in (Fraction(1, 20), Fraction(1, 10), Fraction(3, 10), Fraction(1, 2)):
        for n in (*range(31), 200):
            for k in range(-1, n + 2):
                assert isclose(binomial_tail(k, n, float(rate)), float(exact_tail(k, n, rate)), rel_tol=1e-9), (k, n)
    # Near the per-code bound of a long session.
    assert isclose(binomial_tail(132, 2000, 0.05), float(exact_tail(132, 2000, Fraction(1, 20))), rel_tol=1e-9)


def test_the_binomial_tail_stays_finite_in_sessions_of_thousands_of_attempts():
    n = 5000
    for rate in (0.05, 0.10):
        tails = [binomial_tail(k, n, rate) for k in range(0, n + 1, 50)]
        assert all(0.0 <= tail <= 1.0 for tail in tails)
        assert all(later <= earlier + 1e-9 for earlier, later in zip(tails, tails[1:]))  # noqa: B905
        # P(X >= k) = 1 - P(n - X >= n - k + 1), where n - X ~ Binomial(n, 1 - rate).
        for k in range(round(n * rate) - 60, round(n * rate) + 61, 10):
            assert isclose(
                binomial_tail(k, n, rate), 1 - binomial_tail(n - k + 1, n, 1 - rate), rel_tol=1e-9, abs_tol=1e-9
            )
    assert (binomial_tail(1, n, 0.05), binomial_tail(n, n, 0.05), binomial_tail(n + 1, n, 0.05)) == (1.0, 0.0, 0.0)


def test_the_rate_breaker_rule_is_frozen_with_its_parameters():
    rule = halt_policy()["encounter_anomaly_dispatch"]["rate_breaker"]
    assert rule == {
        "rule": "binomial_tail_v1",
        "reason_code": "encounter_anomaly_rate",
        "denominator": "attempts_settled_in_dispatcher_session",
        "per_reason_code": {"tolerated_rate": 0.05, "false_alarm_probability": 0.001},
        "all_recorded_categories": {"tolerated_rate": 0.10, "false_alarm_probability": 0.001},
    }
    one = "prescription_validation_failed"
    # One reason code: the first anomaly never halts. 3 anomalies halt among 4 settled attempts
    # (tail 77/160000) but not among 5 (tail 0.00116).
    assert breaker(0, [one] * 2) == [None] * 2
    halts = breaker(1, [one] * 3)
    assert halts[:2] == [None, None]
    assert {
        key: halts[2][key]
        for key in ("breaker_rule", "anomaly_attempts", "settled_attempts", "tolerated_rate", "false_alarm_probability")
    } == {
        "breaker_rule": "per_reason_code",
        "anomaly_attempts": 3,
        "settled_attempts": 4,
        "tolerated_rate": 0.05,
        "false_alarm_probability": 0.001,
    }
    assert halts[2]["tail_probability"] == pytest.approx(77 / 160000)
    assert breaker(2, [one] * 3) == [None] * 3
    # All recorded anomalies together: a tail equal to the false alarm probability does not halt. 3 anomalies
    # in 3 attempts have a tail of exactly 0.001 at a tolerated rate of 10%; 4 in 4 halt.
    assert exact_tail(3, 3, Fraction(1, 10)) == Fraction(1, 1000)
    halts = breaker(0, SIX_CODES[:4])
    assert halts[:3] == [None] * 3
    assert (halts[3]["breaker_rule"], halts[3]["anomaly_attempts"], halts[3]["settled_attempts"]) == (
        "all_recorded_categories",
        4,
        4,
    )
    # A rule that this code does not apply is refused before any dispatch.
    for name, value in (
        ("rule", "fixed_percentage_v1"),
        ("reason_code", "unknown"),
        ("per_reason_code", {"tolerated_rate": 0, "false_alarm_probability": 0.001}),
        ("all_recorded_categories", {"tolerated_rate": 0.10}),
    ):
        policy = halt_policy()
        policy["encounter_anomaly_dispatch"]["rate_breaker"][name] = value
        with pytest.raises(ValueError, match="binomial_tail_v1"):
            HaltPolicy(policy)


@pytest.mark.parametrize(
    "codes", [["prescription_validation_failed"] * 6, SIX_CODES * 2], ids=["one reason code", "six reason codes"]
)
def test_the_rate_breaker_halts_where_the_exact_tail_falls_below_its_bound(codes):
    halted = 0
    for completed in range(40):
        halts = breaker(completed, codes)
        first = next(((index, halt) for index, halt in enumerate(halts) if halt), None)
        expected = exact_halt(completed, codes)
        if expected is None:
            assert first is None, completed
            continue
        index, name, count, settled, tail = expected
        assert cast(tuple[int, dict[str, Any]], first)[0] == index, completed
        assert (
            cast(tuple[int, dict[str, Any]], first)[1]["breaker_rule"],
            cast(tuple[int, dict[str, Any]], first)[1]["anomaly_attempts"],
            cast(tuple[int, dict[str, Any]], first)[1]["settled_attempts"],
        ) == (
            name,
            count,
            settled,
        )
        assert isclose(cast(tuple[int, dict[str, Any]], first)[1]["tail_probability"], float(tail), rel_tol=1e-9)
        halted += 1
    # The sweep crosses the boundary: some sessions halt and some do not.
    assert 0 < halted < 40


def test_the_halt_policies_classify_anomalies():
    policy = HaltPolicy(halt_policy())
    assert policy.per_assignment
    for code in ("model_service_interruption", "registration_readback_pending", "openhis_readback_mismatch"):
        assert policy.observe(trigger(code)) == (None, trigger(code))
    assert policy.observe(None) == (None, None)
    assert policy.observe(trigger("encounter_anomaly_rate")) == (None, None)
    assert not policy.counts
    first = HaltPolicy({"app_iii_halt_logging": FIRST_ANOMALY})
    assert not first.per_assignment
    assert first.observe(trigger("prescription_validation_failed")) == (None, trigger("prescription_validation_failed"))
    assert HaltPolicy({}).observe(trigger("model_service_interruption")) == (None, None)
    with pytest.raises(ValueError, match="frozen rule"):
        HaltPolicy({"app_iii_halt_logging": ENCOUNTER_ANOMALIES})
    assert [
        settled_status(status)
        for status in (
            "completed",
            "failed",
            "incomplete_clinical_decision",
            "driver_error",
            "waiting_retry",
            "not_run_workflow_halt",
            "interrupted_requires_audit",
        )
    ] == [True] * 4 + [False] * 3
    # A resumed or closed batch compares its specification after a JSON round trip.
    assert json.loads(json.dumps(halt_policy())) == halt_policy()


def test_a_batch_frozen_under_the_first_anomaly_policy_halts_as_before(tmp_path, monkeypatch):
    outcomes = {("first", BASELINE_LABEL): ["prescription_validation_failed"], ("next", BASELINE_LABEL): []}
    records, stop, calls, events, (halts, anomalies) = dispatch(tmp_path, monkeypatch, outcomes, OLD)
    stop = cast(dict[str, Any], stop)
    assert calls == [("first", BASELINE_LABEL, 1)]
    assert (stop["category"], stop["reason_code"]) == (
        "prescription_encoding_or_validation",
        "prescription_validation_failed",
    )
    assert last_records(records)["next"]["status"] == "not_run_workflow_halt"
    assert not recorded(events)
    assert halts["counts"]["prescription_encoding_or_validation"]["total"] == 1
    assert anomalies == {
        "batch": None,
        "halt_policy": FIRST_ANOMALY,
        "status": "not_recorded_by_policy",
        "counts": None,
    }


@pytest.mark.parametrize(("policy", "retried"), [(NEW, ["fixture-b"]), (OLD, ["fixture-a", "fixture-b"])])
def test_a_technical_retry_in_a_recovery_batch_counts_the_lineage(tmp_path, monkeypatch, policy, retried):
    # A technical failure that neither policy classifies as an anomaly: under the first-anomaly policy the
    # retry counts only this batch's attempts, as before.
    plan = {
        "version": batch_recovery.PLAN_VERSION,
        "assignments": [
            {"case_id": "fixture-a", "profile": "P1", "prior_technical_attempts": 1},
            {"case_id": "fixture-b", "profile": "P1", "prior_technical_attempts": 0},
        ],
    }
    outcomes = {(case, "P1"): ["repeated_history_lookup"] for case in ("fixture-a", "fixture-b")}
    _, stop, calls, events, _ = dispatch(tmp_path, monkeypatch, outcomes, policy, plan=plan)
    assert stop is None and not recorded(events)
    assert [case for case, _, number in calls if number == 2] == retried


def test_the_amendment_recovers_a_first_anomaly_batch_under_the_new_policy(tmp_path, monkeypatch):
    files = ["batch_recovery.py", "clinical.py", "continuation.py", "provider.py", "run_batch.py", "workflow_events.py"]
    old = {**{name: str(number) * 64 for number, name in enumerate(files)}, "emergency.py": "9" * 64}
    new = {**old, **{name: "abcdef"[number] * 64 for number, name in enumerate(files)}}
    amendment = "encounter_anomaly_dispatch_v1"
    code = "prescription_validation_failed"
    source = closed_batch(
        tmp_path / "batches",
        "source",
        {
            ("fixture-a", "P1"): {**TECHNICAL, "config_id": "c1", "technical_failure_code": code},
            ("fixture-a", "P2"): {"status": "completed", "config_id": "c2"},
            ("fixture-b", "P1"): {"status": "not_run_workflow_halt", "config_id": "c1", "stop_reason": code},
            ("fixture-b", "P2"): {"status": "incomplete_clinical_decision", "config_id": "c2"},
        },
        code=old,
    )
    source_spec = json.loads((source / "specification.json").read_text())
    source_spec["execution_policy"]["app_iii_halt_logging"] = FIRST_ANOMALY
    write(source / "specification.json", source_spec)
    monkeypatch.setattr(run_batch, "code_fingerprint", lambda: new)
    plan = batch_recovery.build_plan(source, amendment=amendment)
    assert {
        (row["case_id"], row["profile"]): (row["recovery_reason"], row["prior_technical_attempts"])
        for row in plan["assignments"]
    } == {("fixture-a", "P1"): ("retry_not_finished", 1), ("fixture-b", "P1"): ("not_started", 0)}
    assert plan["kept_final_statuses"] == {"completed": 1, "incomplete_clinical_decision": 1}
    declared = plan["code_amendment"]
    assert declared["files"] == files
    assert (declared["source_code_hashes"], declared["code_hashes"]) == (
        {name: old[name] for name in declared["files"]},
        {name: new[name] for name in declared["files"]},
    )

    # The recovery batch freezes the new policy and otherwise repeats the source setup.
    recovery = {
        **source_spec,
        "batch": "source-r1",
        "code_hashes": new,
        "execution_policy": {**source_spec["execution_policy"], **halt_policy()},
        "linked_acceptance": {**source_spec["linked_acceptance"], "version": REPEAT_VERSION, "assignment_plan": plan},
    }
    assert recovery["execution_policy"]["app_iii_halt_logging"] == ENCOUNTER_ANOMALIES
    batch_recovery.require_same_setup(source_spec, recovery)
    undeclared = {key: value for key, value in plan.items() if key != "code_amendment"}
    with pytest.raises(ValueError, match="code_hashes"):
        batch_recovery.require_same_setup(
            source_spec,
            {**recovery, "linked_acceptance": {**recovery["linked_acceptance"], "assignment_plan": undeclared}},
        )

    # In the recovery batch both reruns fail again without a halt. Only the assignment with no technical
    # failure earlier in the lineage gets a fresh retry, so the next plan finds nothing to rerun.
    outcomes = {("fixture-a", "P1"): [code], ("fixture-b", "P1"): [code]}
    records, stop, calls, events, _ = dispatch(tmp_path, monkeypatch, outcomes, recovery["execution_policy"], plan=plan)
    assert stop is None and len(recorded(events)) == 2
    assert calls == [("fixture-a", "P1", 1), ("fixture-b", "P1", 1), ("fixture-b", "P1", 2)]
    last = last_records(records, "P1")
    rerun = closed_batch(
        tmp_path / "batches",
        "source-r1",
        {(case, "P1"): last[case] for case in last},
        plan=plan,
        code=new,
        prior={("fixture-b", "P1"): records["fixture-b"]["prior_attempts"]["P1"]},
    )
    with pytest.raises(ValueError, match="nothing to recover"):
        batch_recovery.build_plan(rerun)

    # The amendment covers no other file.
    monkeypatch.setattr(run_batch, "code_fingerprint", lambda: {**new, "emergency.py": "f" * 64})
    with pytest.raises(ValueError, match="beyond the amendment: emergency.py"):
        batch_recovery.build_plan(source, amendment=amendment)


def exited(root, journal, attempts):
    """A batch under the per-assignment policy whose runner exited during session-1."""
    spec = specification()
    spec["execution_policy"] = {"workers": 2, **NEW}
    batch = root / "fixture-batch"
    write(batch / "specification.json", spec)
    rows = [{"event": "batch_session_started"}, *journal]
    (batch / "batch_sessions.jsonl").write_text(
        "".join(json.dumps({**row, "session_id": "session-1"}) + "\n" for row in rows)
    )
    for case_id, records in attempts.items():
        write(batch / case_id / "attempts.json", {"case_id": case_id, "attempts": records})
    return batch, spec


def anomaly_event(case_id, label, config_id, code):
    return {
        "event": "workflow_anomaly_recorded",
        "category": HALT_CODES[code],
        "reason_code": code,
        "run_id": f"fixture-batch:{case_id}:{label}",
        "source_event_sequence": None,
        "case_id": case_id,
        "config_id": config_id,
        "profile": label,
        "attempt_number": 1,
        "dispatch_number": 1,
    }


def returned_event(case_id, label, status):
    return {
        "event": "case_worker_returned",
        "case_id": case_id,
        "acceptance_profile": label,
        "dispatch_number": 1,
        "attempt_number": 1,
        "status": status,
    }


ASSIGNMENTS = {(case["case_id"], profile["config_id"]): case for case in CASES for profile in PROFILES}


@pytest.mark.parametrize(
    ("failure", "code", "halts"),
    [
        (
            {"error_type": "TechnicalWorkflowFailure", "technical_failure_code": "model_output_contract_invalid"},
            "model_output_contract_invalid",
            False,
        ),
        (
            {"error_type": "TechnicalWorkflowFailure", "technical_failure_code": "openhis_readback_mismatch"},
            "openhis_readback_mismatch",
            True,
        ),
        (
            {"error_type": "ModelCallError", "model_call_failure_code": "completion_length_limit"},
            "model_output_length_limit",
            False,
        ),
        (
            {"error_type": "ModelCallError", "model_call_failure_code": "read_timeout"},
            "model_service_interruption",
            True,
        ),
    ],
)
def test_closing_records_anomalies_and_halts_only_where_the_policy_halts(tmp_path, failure, code, halts):
    validation = "prescription_validation_failed"
    # fixture-a P2 recorded its anomaly, but the runner exited before indexing its result.
    batch, spec = exited(
        tmp_path,
        [returned_event("fixture-a", "P1", "completed"), anomaly_event("fixture-a", "P2", "c2", validation)],
        {"fixture-a": {"P1": {"status": "completed", "config_id": "c1"}}},
    )
    saved_run(batch, "fixture-a", "P2", "c2", error_type="TechnicalWorkflowFailure", technical_failure_code=validation)
    saved_run(batch, "fixture-b", "P1", "c1", **failure)
    close(tmp_path, spec)
    events = [json.loads(line) for line in (batch / "batch_sessions.jsonl").read_text().splitlines()]
    assert [
        (event["case_id"], event["profile"], event["reason_code"], event.get("recorded_after_runner_exit"))
        for event in recorded(events)
    ] == [("fixture-a", "P2", validation, None)] + ([] if halts else [("fixture-b", "P1", code, True)])
    summary = json.loads((batch / "batch_summary.json").read_text())
    stop = summary["acceptance_progression_stop"]
    if halts:
        assert (stop["reason_code"], stop["case_id"], stop["profile"], stop["recorded_after_runner_exit"]) == (
            code,
            "fixture-b",
            "P1",
            True,
        )
    else:
        assert stop is None and not any(event["event"] == "workflow_halt_triggered" for event in events)
    counts = workflow_anomaly_summary(batch, spec, ASSIGNMENTS, summary)
    assert counts["status"] == "observed"
    assert counts["counts"]["prescription_encoding_or_validation"][validation] == 1
    assert counts["counts"]["model_output_format"]["total"] == (0 if halts else 1)


def test_closing_trips_the_rate_breaker_as_dispatch_would(tmp_path):
    code = "prescription_validation_failed"
    technical = {**TECHNICAL, "technical_failure_code": code, "fresh_retry_queued": True}
    batch, spec = exited(
        tmp_path,
        [
            anomaly_event("fixture-a", "P1", "c1", code),
            returned_event("fixture-a", "P1", "failed"),
            anomaly_event("fixture-b", "P1", "c1", code),
            returned_event("fixture-b", "P1", "failed"),
        ],
        {"fixture-a": {"P1": {**technical, "config_id": "c1"}}, "fixture-b": {"P1": {**technical, "config_id": "c1"}}},
    )
    saved_run(batch, "fixture-a", "P2", "c2", error_type="TechnicalWorkflowFailure", technical_failure_code=code)
    close(tmp_path, spec)
    summary = json.loads((batch / "batch_summary.json").read_text())
    stop = summary["acceptance_progression_stop"]
    assert {
        key: stop[key]
        for key in (
            "category",
            "reason_code",
            "breaker_rule",
            "anomaly_attempts",
            "settled_attempts",
            "case_id",
            "profile",
            "recorded_after_runner_exit",
            "tolerated_rate",
            "false_alarm_probability",
        )
    } == {
        "category": "encounter_anomaly_rate",
        "reason_code": "encounter_anomaly_rate",
        "breaker_rule": "per_reason_code",
        "anomaly_attempts": 3,
        "settled_attempts": 3,
        "case_id": "fixture-a",
        "profile": "P2",
        "recorded_after_runner_exit": True,
        "tolerated_rate": 0.05,
        "false_alarm_probability": 0.001,
    }
    assert stop["tail_probability"] == pytest.approx(0.05**3)
    halts, _ = workflow_halt_summary(batch, spec, ASSIGNMENTS, summary)
    assert halts["counts"]["encounter_anomaly_rate"]["copd"] == 1
    assert (
        workflow_anomaly_summary(batch, spec, ASSIGNMENTS, summary)["counts"]["prescription_encoding_or_validation"][
            code
        ]
        == 3
    )
    plan = batch_recovery.build_plan(batch)
    assert {(row["case_id"], row["profile"]): row["recovery_reason"] for row in plan["assignments"]} == {
        ("fixture-a", "P1"): "retry_not_finished",
        ("fixture-a", "P2"): "retry_not_finished",
        ("fixture-b", "P1"): "retry_not_finished",
        ("fixture-b", "P2"): "not_started",
    }


def test_recorded_anomalies_add_across_the_batches_that_recorded_them():
    def row(name, status, validation=0, contract=0):
        counts = {
            "model_output_format": {"model_output_contract_invalid": contract, "total": contract},
            "prescription_encoding_or_validation": {"prescription_validation_failed": validation, "total": validation},
        }
        return {"batch": name, "status": status, "counts": counts if status == "observed" else None}

    first, one, two = row("r0", "not_recorded_by_policy"), row("r1", "observed", 2, 1), row("r2", "observed", 1)
    merged = batch_recovery.merge_anomaly_counts(batch_recovery.merge_anomaly_counts(first, one), two)
    assert (merged["status"], merged["batches_without_anomaly_recording"]) == ("partially_recorded", ["r0"])
    assert merged["counts"] == {
        "model_output_format": {"model_output_contract_invalid": 1, "total": 1},
        "prescription_encoding_or_validation": {"prescription_validation_failed": 3, "total": 3},
    }
    assert [batch["batch"] for batch in merged["by_batch"]] == ["r0", "r1", "r2"]
    assert batch_recovery.merge_anomaly_counts(one, two)["status"] == "observed"
    unrecorded = batch_recovery.merge_anomaly_counts(first, row("r1", "not_recorded_by_policy"))
    assert (unrecorded["status"], unrecorded["counts"]) == ("not_recorded_by_policy", None)
    incomplete = batch_recovery.merge_anomaly_counts(merged, row("r3", "anomaly_log_incomplete"))
    assert (incomplete["status"], incomplete["counts"]) == ("anomaly_log_incomplete", None)


def test_the_report_refuses_an_anomaly_it_cannot_attribute(tmp_path):
    spec = {"execution_policy": NEW}
    assignments = {("first", "fixed-config"): {"case_id": "first", "group": "copd"}}
    event = {
        **anomaly_event("first", BASELINE_LABEL, "fixed-config", "model_output_contract_invalid"),
        "session_id": "pilot",
    }
    journal = tmp_path / "batch_sessions.jsonl"

    def summary(*events, finished=True):
        rows = [{"event": "batch_session_started", "session_id": "pilot"}, *events]
        if finished:
            rows.append({"event": "batch_session_finished", "session_id": "pilot"})
        journal.write_text("".join(json.dumps(row) + "\n" for row in rows))
        return workflow_anomaly_summary(tmp_path, spec, assignments, {"session_started_at": "pilot"})

    assert summary(event)["counts"]["model_output_format"]["model_output_contract_invalid"] == 1
    assert summary(event, finished=False)["status"] == "anomaly_log_incomplete"
    for events in (
        (event, event),
        ({**event, "reason_code": "prescription_validation_failed"},),
        ({**event, "category": "model_service_interruption", "reason_code": "model_service_interruption"},),
        ({**event, "config_id": "unplanned"},),
    ):
        with pytest.raises(ValueError, match="recorded anomaly"):
            summary(*events)
