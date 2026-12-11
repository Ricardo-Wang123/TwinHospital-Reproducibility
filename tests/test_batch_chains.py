"""Recovery chains of a native ED comparison: plans, holds, pauses and releases on fictional batch folders."""

import fcntl
import hashlib
import json
import os
import stat
import sys
import threading
from datetime import UTC
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any, cast

import pytest

from twinhospital.tools import batch_chains as bc

TAG = "fict"
NATIVE_PATH = "/opt/fictional/native/bin:/usr/bin:/bin"
CLOSED = {"native_observation": {"status": "closed"}}
HALT = {"acceptance_progression_stop": {"reason_code": "model_output_contract_invalid"}, **CLOSED}
PROVIDER_STOP = {"stopped_provider": True, **CLOSED}
RECONCILE = "The batch left OpenHIS writes unresolved. Reconcile them before recovery."
NOTHING = "Every planned assignment already has a final result; nothing to recover."
AMENDMENT = "openhis_quarantine_recovery_v1"


def write(path, value):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(value if isinstance(value, str) else json.dumps(value), encoding="utf-8")


class Handle:
    def __init__(self, pid):
        self.pid, self.code = pid, None

    def poll(self):
        return self.code


class Host:
    """Fake seams: handoff.run and pack results, detached launches, live processes, the endpoint and the planner."""

    def __init__(self):
        self.calls, self.launched, self.processes, self.plans, self.amendments, self.urls = [], [], [], [], [], []
        self.results, self.up, self.close_summary, self.left = {}, True, HALT, None

    def seams(self):
        return bc.Seams(
            call=self.call,
            launch=self.launch,
            processes=lambda: [list(argv) for argv in self.processes],
            endpoint_up=self.endpoint_up,
            dry_run=self.dry_run,
            sleep=lambda seconds: None,
        )

    def endpoint_up(self, url):
        self.urls.append(url)
        return self.up

    def call(self, argv, log, env):
        action = argv[5] if argv[2] == "twinhospital.handoff.run" else argv[3]
        self.calls.append((action, list(argv), env))
        status, output = self.results.get(action, (0, ""))
        if status == 0 and action == "close":
            folder = Path(argv[4]).parent
            write(folder / "batches" / folder.name / "batch_summary.json", self.close_summary)
        elif status == 0 and action == "plan-recovery":
            target = Path(argv[argv.index("--output") + 1])
            target.mkdir()
            write(target / "run.local.json", {"batch": argv[argv.index("--batch") + 1]})
            output = output or json.dumps({"rerun_assignments": self.left})
        elif status == 0 and action == "check":
            output = output or json.dumps({"batch": Path(argv[4]).parent.name, "planned_encounters": self.left})
        elif status == 0 and action == "pack":
            files = [Path(argv[index + 1]) for index, item in enumerate(argv) if item == "--case"]
            rows = [
                {"case_id": file.stem, "file_sha256": hashlib.sha256(file.read_bytes()).hexdigest()} for file in files
            ]
            write(Path(argv[argv.index("--output") + 1]) / "manifest.json", {"cases": rows, "case_count": len(rows)})
        Path(log).write_text(output, encoding="utf-8")
        return status

    def launch(self, argv, log, env, append=False):
        self.launched.append((list(argv), Path(log), env))
        self.processes.append(list(argv))
        return Handle(1000 + len(self.launched))

    def dry_run(self, root, amendment):
        self.amendments.append(amendment)
        result = self.plans.pop(0)
        if isinstance(result, Exception):
            raise result
        self.left = result
        return {"planned_assignments": result}

    def actions(self):
        return [action for action, _, _ in self.calls]


def setup(work, parts=1, state="running"):
    """Prepared chains whose parts run their first batches, written directly instead of through prepare."""
    host = Host()
    provider = work / "provider.fictional.json"
    write(provider, {"endpoint": "http://127.0.0.1:23801/v1/"})
    plan = {
        "version": bc.VERSION,
        "tag": TAG,
        "split": "interleave",
        "configure_options": ["--workers", "2"],
        "environment": {
            "TH_WORK": str(work),
            "TH_PROVIDER": str(provider),
            "TH_REFERENCE": str(work / "reference.fictional.json"),
        },
        "parts": [
            {
                "part": f"p{k}",
                "first_batch": f"{TAG}_p{k}",
                "port": 28149 + k,
                "bundle": f"inputs-{TAG}-p{k}",
                "cases": 2,
            }
            for k in range(1, parts + 1)
        ],
    }
    folder = work / "chains" / TAG
    write(folder / "plan.json", plan)
    write(
        folder / "state.json",
        {
            "version": bc.VERSION,
            "tag": TAG,
            "parts": {spec["part"]: {**bc.new_part(spec), "state": state} for spec in plan["parts"]},
        },
    )
    for spec in plan["parts"]:
        write(
            work / spec["first_batch"] / "openhis.env",
            f"TH_OPENHIS_PROJECT=twinhospital-exp-smoke-{TAG}-{spec['part']}\nTH_OPENHIS_PORT={spec['port']}\n"
            f"TH_FICTIONAL_OPTIONS=a=b:c\nPATH={NATIVE_PATH}\n",
        )
        if state == "running":
            host.processes.append(
                [
                    "bash",
                    "scripts/native_batch.sh",
                    spec["first_batch"],
                    str(spec["port"]),
                    spec["bundle"],
                    "--workers",
                    "2",
                ]
            )
    return host, bc.Chains(TAG, work=work, seams=host.seams(), echo=False)


def ended(work, batch, summary=HALT, planned=10):
    """A batch whose wrapper printed BATCH_DONE, with its specification and, unless None, its summary."""
    root = work / batch / "batches" / batch
    write(root / "specification.json", {"linked_acceptance": {"planned_unique_encounters": planned}})
    if summary is not None:
        write(root / "batch_summary.json", summary)
    write(work / "logs" / f"{batch}_run.log", f"2026-12-10T08:00:00Z [{batch}] report exit=0\nBATCH_DONE\n")
    return root


def part(chains, name="p1"):
    return json.loads((chains.dir / "state.json").read_text())["parts"][name]


def log(work):
    return (work / "logs" / f"{TAG}_chains.log").read_text()


@pytest.fixture
def keep_umask():
    """main() sets umask 077; give the rest of the suite its own umask back."""
    old = os.umask(0o022)
    os.umask(old)
    yield
    os.umask(old)


def test_a_halted_batch_is_followed_by_a_checked_recovery_batch(tmp_path):
    host, chains = setup(tmp_path)
    ended(tmp_path, "fict_p1")
    host.plans = [4]
    chains.tick()
    state = part(chains)
    assert (state["state"], state["batch"], state["last_index"], state["started"]) == ("running", "fict_p1_r1", 1, 4)
    assert state["history"] == [
        {"batch": "fict_p1", "started": 10, "kind": "halt", "halt": "model_output_contract_invalid", "left": 4}
    ]
    assert host.actions() == ["plan-recovery", "check"] and host.amendments == [None]
    _, plan_argv, env = host.calls[0]
    assert plan_argv[:3] == [sys.executable, "-m", "twinhospital.handoff.run"]
    assert plan_argv[3:] == [
        "--config",
        str(tmp_path / "fict_p1" / "run.local.json"),
        "plan-recovery",
        "--batch",
        "fict_p1_r1",
        "--output",
        str(tmp_path / "fict_p1_r1"),
    ]
    assert env["TH_OPENHIS_PORT"] == "28150" and env["PATH"] == NATIVE_PATH and env["TZ"] == "Asia/Shanghai"
    assert env["TH_FICTIONAL_OPTIONS"] == "a=b:c"
    assert host.calls[1][1][3:] == ["--config", str(tmp_path / "fict_p1_r1" / "run.local.json"), "check"]
    folder = tmp_path / "fict_p1_r1"
    assert stat.S_IMODE(folder.stat().st_mode) == 0o700
    assert (folder / "openhis.env").read_text() == (tmp_path / "fict_p1" / "openhis.env").read_text()
    assert stat.S_IMODE((folder / "openhis.env").stat().st_mode) == 0o600
    ((argv, run_log, launch_env),) = host.launched
    assert argv == [sys.executable, "-m", "twinhospital.tools.batch_chains", "run-batch", TAG, "fict_p1_r1"]
    assert run_log == tmp_path / "logs" / "fict_p1_r1_run.log" and launch_env["TH_WORK"] == str(tmp_path)
    assert (tmp_path / "logs" / "fict_p1_r1_plan.log").is_file() and (
        tmp_path / "logs" / "fict_p1_r1_check.log"
    ).is_file()
    text = log(tmp_path)
    assert "p1: fict_p1 ended (halt, halt model_output_contract_invalid)" in text
    assert "p1: started fict_p1_r1 (4 assignments)" in text
    chains.tick()  # The recovery batch runs: its wrapper is alive and nothing is planned again.
    assert part(chains)["state"] == "running" and host.actions() == ["plan-recovery", "check"]


def test_a_part_whose_assignments_all_have_a_final_result_is_done_and_the_watcher_exits(tmp_path):
    host, chains = setup(tmp_path)
    ended(tmp_path, "fict_p1", summary=CLOSED)
    host.plans = [ValueError(NOTHING)]
    assert chains.watch(interval=0) == 0
    state = part(chains)
    assert state["state"] == "done"
    assert state["history"] == [{"batch": "fict_p1", "started": 10, "kind": "ended", "halt": None, "left": 0}]
    assert host.calls == [] and host.launched == []
    assert log(tmp_path).splitlines()[-1].endswith("all: all parts finished")


def test_an_operator_stop_holds_the_part_until_a_release_plans_under_the_amendment(tmp_path):
    host, chains = setup(tmp_path)
    ended(tmp_path, "fict_p1", summary={"stopped_operator": {"reason_code": "implementation_repair"}, **CLOSED})
    chains.tick()
    chains.tick()
    state = part(chains)
    assert state["state"] == "held" and state["hold"]["code"] == "operator_stop"
    assert state["hold"]["detail"] == "implementation_repair" and host.amendments == []
    assert "p1: fict_p1 held: operator_stop (implementation_repair)" in log(tmp_path)
    chains.release(["p1"], amendment=AMENDMENT)
    state = part(chains)
    assert (state["state"], state["released"], state["amendment"]) == ("ended", "fict_p1", AMENDMENT)
    assert host.launched[-1][0][3:] == ["watch", TAG, "--interval", "60"]
    host.plans = [12]  # An amendment plan covers the whole chain, so it may exceed what the batch started with.
    chains.tick()
    state = part(chains)
    assert (state["state"], state["batch"], state["amendment"], state["released"]) == (
        "running",
        "fict_p1_r1",
        None,
        None,
    )
    assert host.amendments == [AMENDMENT] and state["no_progress"] == 0
    assert host.calls[0][1][-2:] == ["--amendment", AMENDMENT]


def test_a_provider_stop_waits_until_the_endpoint_answers(tmp_path):
    host, chains = setup(tmp_path)
    ended(tmp_path, "fict_p1", summary=PROVIDER_STOP)
    host.up = False
    chains.tick()
    chains.tick()
    state = part(chains)
    assert state["state"] == "waiting_provider" and state["provider_stops"] == 0 and host.amendments == []
    assert host.urls == ["http://127.0.0.1:23801/v1"] * 2
    assert log(tmp_path).count("waiting for the model endpoint") == 1
    host.up, host.plans = True, [9]
    chains.tick()
    state = part(chains)
    assert (state["state"], state["batch"], state["provider_stops"]) == ("running", "fict_p1_r1", 1)
    ended(tmp_path, "fict_p1_r1", planned=9)  # A batch that did not stop on the provider resets the count.
    host.plans = [8]
    chains.tick()
    assert part(chains)["provider_stops"] == 0


def test_four_provider_stops_in_a_row_hold_the_part(tmp_path):
    host, chains = setup(tmp_path)
    batch = "fict_p1"
    for count, left in enumerate((9, 8, 7), 1):
        ended(tmp_path, batch, summary=PROVIDER_STOP, planned=left + 1)
        host.plans = [left]
        chains.tick()
        chains.tick()  # The next batch runs; nothing is counted twice.
        state = part(chains)
        assert (state["state"], state["provider_stops"], state["no_progress"]) == ("running", count, 0)
        batch = state["batch"]
    ended(tmp_path, batch, summary=PROVIDER_STOP, planned=7)
    host.plans = [6]
    chains.tick()
    state = part(chains)
    assert state["state"] == "held" and state["hold"]["code"] == "provider_stops_repeated"
    assert state["batch"] == "fict_p1_r3" and host.plans == [6]


@pytest.mark.parametrize(
    ("status", "output", "expected"),
    [
        (
            0,
            '{"batch": "fict_p1", "status": "closed", "reconciled_requests": 1, "operations": ["payRegisterFee"]}\n',
            "running",
        ),
        (1, "ValueError: Request r-1 ended 42 s ago; wait 600 s for a late commit.\n", "waiting_reconcile"),
        (1, "ValueError: Request r-1 committed 2 native rows; reconcile it by hand.\n", "held"),
    ],
)
def test_a_quarantined_instance_is_reconciled_before_planning(tmp_path, status, output, expected):
    host, chains = setup(tmp_path)
    ended(tmp_path, "fict_p1", summary={**HALT, "native_observation": {"status": "quarantined_unresolved"}})
    host.results["reconcile"] = (status, output)
    host.plans = [ValueError(RECONCILE), 5]
    chains.tick()
    state = part(chains)
    assert state["state"] == expected
    assert host.calls[0][0] == "reconcile" and host.calls[0][2]["TH_OPENHIS_PORT"] == "28150"
    assert (tmp_path / "logs" / "fict_p1_reconcile.log").is_file()
    if expected == "running":
        assert host.actions() == ["reconcile", "plan-recovery", "check"] and state["history"][-1]["left"] == 5
        assert "p1: fict_p1 reconciled: 1 requests, operations payRegisterFee" in log(tmp_path)
    elif expected == "held":
        assert state["hold"]["code"] == "reconcile_refused"
        assert state["hold"]["detail"] == "ValueError: Request r-1 committed 2 native rows; reconcile it by hand."
    else:
        host.plans = [ValueError(RECONCILE)]
        chains.tick()
        assert part(chains)["state"] == "waiting_reconcile" and host.actions() == ["reconcile", "reconcile"]
        assert log(tmp_path).count("waiting for a late commit") == 1
        host.results["reconcile"] = (0, '{"reconciled_requests": 1, "operations": []}\n')
        host.plans = [ValueError(RECONCILE), 5]
        chains.tick()
        assert part(chains)["state"] == "running" and part(chains)["batch"] == "fict_p1_r1"


def test_two_batches_in_a_row_without_a_final_result_hold_the_part(tmp_path):
    host, chains = setup(tmp_path)
    ended(tmp_path, "fict_p1", planned=10)
    host.plans = [10]
    chains.tick()
    assert (part(chains)["batch"], part(chains)["no_progress"]) == ("fict_p1_r1", 1)
    ended(tmp_path, "fict_p1_r1", planned=10)
    host.plans = [10]
    chains.tick()
    state = part(chains)
    assert state["state"] == "held" and state["hold"]["code"] == "no_progress"
    assert [(row["batch"], row["started"], row["left"]) for row in state["history"]] == [
        ("fict_p1", 10, 10),
        ("fict_p1_r1", 10, 10),
    ]
    assert not (tmp_path / "fict_p1_r2").exists()
    chains.release(["p1"])
    host.plans = [10]
    chains.tick()
    state = part(chains)
    assert (state["batch"], state["no_progress"], len(state["history"])) == ("fict_p1_r2", 0, 2)


def test_a_wrapper_that_died_without_batch_done_holds_the_part(tmp_path):
    host, chains = setup(tmp_path)
    write(tmp_path / "logs" / "fict_p1_run.log", "2026-12-10T08:00:00Z [fict_p1] port 28150 busy\n")
    chains.tick()
    assert part(chains)["state"] == "running"
    # A runner keeps its batch running after its wrapper was killed.
    host.processes = [
        ["bash", "scripts/native_batch.sh", "fict_p10", "28159", "inputs-fict-p10"],
        ["/opt/fictional/.venv/bin/python", "-m", bc.RUNNER, "--batch", "fict_p1", "--workers", "2"],
    ]
    chains.tick()
    assert part(chains)["state"] == "running"
    host.processes.pop()
    chains.tick()
    state = part(chains)
    assert state["state"] == "held" and state["hold"]["code"] == "wrapper_exited"
    assert state["hold"]["detail"].endswith("[fict_p1] port 28150 busy") and host.calls == []


def test_a_batch_without_summary_is_closed_before_planning(tmp_path):
    host, chains = setup(tmp_path)
    ended(tmp_path, "fict_p1", summary=None)
    runner = ["/opt/fictional/.venv/bin/python", "-m", bc.RUNNER, "--batch", "fict_p1", "--workers", "2"]
    host.processes.append(runner)  # Its handoff.run was killed, so the wrapper went on to BATCH_DONE.
    chains.tick()
    assert part(chains)["state"] == "running" and host.calls == []
    host.processes.remove(runner)
    host.plans = [3]
    chains.tick()
    assert host.actions() == ["close", "plan-recovery", "check"] and part(chains)["state"] == "running"
    assert host.calls[0][2]["TH_OPENHIS_PROJECT"] == "twinhospital-exp-smoke-fict-p1"
    assert "p1: fict_p1 closed after a runner exit" in log(tmp_path)


def test_a_failed_close_holds_the_part(tmp_path):
    host, chains = setup(tmp_path, parts=2)
    ended(tmp_path, "fict_p1", summary=None)
    host.results["close"] = (1, "ValueError: Only an existing batch without a closing summary can be closed.\n")
    write(tmp_path / "logs" / "fict_p2_run.log", "2026-12-10T08:00:00Z [fict_p2] run exit=1\nBATCH_DONE\n")
    chains.tick()
    first, second = part(chains, "p1"), part(chains, "p2")
    assert first["hold"]["code"] == "close_failed"
    assert first["hold"]["detail"] == "ValueError: Only an existing batch without a closing summary can be closed."
    assert second["hold"] == {
        **second["hold"],
        "code": "run_not_started",
        "detail": "2026-12-10T08:00:00Z [fict_p2] run exit=1",
    }
    assert host.actions() == ["close"]


def test_a_recovery_batch_that_never_ran_is_planned_again_under_the_next_index(tmp_path):
    host, chains = setup(tmp_path)
    ended(tmp_path, "fict_p1")
    host.plans = [4]
    chains.tick()
    refusal = "ValueError: At least one configured model route failed. No cases were dispatched."
    write(tmp_path / "fict_p1_r1" / "run.log", '{"batch": "fict_p1_r1", "planned_encounters": 4}\n' + refusal + "\n")
    write(tmp_path / "logs" / "fict_p1_r1_run.log", "2026-12-10T08:00:00Z [fict_p1_r1] run exit=1\nBATCH_DONE\n")
    chains.tick()
    state = part(chains)
    assert state["state"] == "held" and state["hold"] == {
        **state["hold"],
        "code": "run_not_started",
        "detail": refusal,
        "batch": "fict_p1_r1",
    }
    chains.release(["p1"], amendment=AMENDMENT)
    host.plans = [4]
    chains.tick()
    state = part(chains)
    assert (state["state"], state["batch"], state["last_index"], state["amendment"]) == (
        "running",
        "fict_p1_r2",
        2,
        None,
    )
    plan_argv = host.calls[-2][1]
    assert plan_argv[3:5] == ["--config", str(tmp_path / "fict_p1" / "run.local.json")]
    assert plan_argv[6:] == [
        "--batch",
        "fict_p1_r2",
        "--output",
        str(tmp_path / "fict_p1_r2"),
        "--amendment",
        AMENDMENT,
    ]
    assert [row["batch"] for row in state["history"]] == ["fict_p1"] and host.amendments == [None, AMENDMENT]
    assert "p1: fict_p1_r1 never ran; planning again from fict_p1" in log(tmp_path)
    assert (tmp_path / "fict_p1_r1" / "run.local.json").is_file()  # The unused plan is left in place.


def test_a_first_batch_whose_run_was_refused_runs_again_with_run_batch(tmp_path):
    host, chains = setup(tmp_path)
    write(tmp_path / "fict_p1" / ".run_started", "")
    refusal = "ValueError: The cost ledger has a non-provider stop. Inspect it before launching."
    write(tmp_path / "fict_p1" / "run.log", refusal + "\n")
    write(tmp_path / "logs" / "fict_p1_run.log", "2026-12-10T08:00:00Z [fict_p1] run exit=1\nBATCH_DONE\n")
    chains.tick()
    assert part(chains)["hold"]["code"] == "run_not_started" and part(chains)["hold"]["detail"] == refusal
    chains.release(["p1"])
    chains.tick()
    state = part(chains)
    assert (state["state"], state["batch"], state["hold"], state["released"]) == ("running", "fict_p1", None, None)
    argv, run_log, env = host.launched[-1]
    assert argv == [sys.executable, "-m", "twinhospital.tools.batch_chains", "run-batch", TAG, "fict_p1"]
    assert run_log == tmp_path / "logs" / "fict_p1_run.log" and not run_log.exists()
    assert "BATCH_DONE" in (tmp_path / "logs" / "fict_p1_run.1.log").read_text()
    assert host.calls == [] and "p1: started fict_p1 again" in log(tmp_path)


def test_a_first_batch_that_stopped_before_its_run_starts_again_once_its_folder_is_removed(tmp_path):
    import shutil

    host, chains = setup(tmp_path)
    host.processes = []
    write(tmp_path / "fict_p1" / "run.local.json", {"batch": "fict_p1"})
    write(tmp_path / "logs" / "fict_p1_run.log", "2026-12-10T08:00:00Z [fict_p1] provision failed\n")
    chains.tick()
    assert part(chains)["hold"]["code"] == "wrapper_exited"
    chains.release(["p1"])
    chains.tick()
    state = part(chains)
    assert state["hold"]["code"] == "run_not_started" and "remove its folder" in state["hold"]["detail"]
    assert len(host.launched) == 1  # Only the watcher.
    shutil.rmtree(tmp_path / "fict_p1")
    chains.release(["p1"])
    chains.tick()
    state = part(chains)
    assert (state["state"], state["batch"]) == ("running", "fict_p1")
    argv, run_log, env = host.launched[-1]
    assert argv == ["bash", "scripts/native_batch.sh", "fict_p1", "28150", "inputs-fict-p1", "--workers", "2"]
    assert env["TH_REPO"] == str(bc.REPOSITORY_ROOT) and not run_log.exists()
    assert (tmp_path / "logs" / "fict_p1_run.1.log").read_text().endswith("provision failed\n")


def test_a_failed_check_uses_up_its_index_and_a_foreign_folder_holds_the_part(tmp_path):
    host, chains = setup(tmp_path, parts=2)
    ended(tmp_path, "fict_p1")
    ended(tmp_path, "fict_p2")
    (tmp_path / "fict_p2_r1").mkdir()
    host.results["check"] = (1, "ValueError: Runner preflight failed; see private log fictional.\n")
    host.plans = [4, 4]
    chains.tick()
    first, second = part(chains, "p1"), part(chains, "p2")
    assert (first["hold"]["code"], first["hold"]["detail"], first["last_index"], first["batch"]) == (
        "check_failed",
        "ValueError: Runner preflight failed; see private log fictional.",
        1,
        "fict_p1",
    )
    assert (second["hold"]["code"], second["last_index"]) == ("next_batch_exists", 0)
    del host.results["check"]
    chains.release(["p1"])
    host.plans = [4]
    chains.tick()
    state = part(chains)
    assert (state["state"], state["batch"], state["last_index"]) == ("running", "fict_p1_r2", 2)


def test_a_pause_stops_running_batches_now_or_once_their_runner_starts(tmp_path):
    from twinhospital.linked.run_batch import operator_stop_request

    host, chains = setup(tmp_path, parts=3)
    running = tmp_path / "fict_p1" / "batches" / "fict_p1"
    running.mkdir(parents=True)
    ended(tmp_path, "fict_p3")  # Ended before the pause and not handled yet.
    chains.pause("implementation_repair")
    request = operator_stop_request(running)
    assert (
        cast(dict[str, Any], request)["version"] == "operator_stop_v1"
        and cast(dict[str, Any], request)["reason_code"] == "implementation_repair"
    )
    starting = tmp_path / "fict_p2" / "batches" / "fict_p2"
    assert part(chains, "p2")["pause"]["delivered_at"] is None and not starting.exists()
    assert not (tmp_path / "fict_p3" / "batches" / "fict_p3" / "operator_stop.json").exists()
    starting.mkdir(parents=True)
    chains.deliver_pending()
    assert cast(dict[str, Any], operator_stop_request(starting))["reason_code"] == "implementation_repair"
    assert part(chains, "p2")["pause"]["delivered_at"] is not None
    chains.tick()
    third = part(chains, "p3")
    assert third["state"] == "held" and third["hold"]["code"] == "paused"
    assert part(chains, "p1")["state"] == part(chains, "p2")["state"] == "running"
    write(running / "batch_summary.json", {"stopped_operator": request, **CLOSED})
    write(tmp_path / "logs" / "fict_p1_run.log", "BATCH_DONE\n")
    chains.tick()
    first = part(chains)
    assert first["hold"]["code"] == "operator_stop" and first["hold"]["detail"] == "implementation_repair"
    chains.release(everything=True, amendment=AMENDMENT)
    assert part(chains, "p1")["pause"] is None and part(chains, "p3")["state"] == "ended"
    assert part(chains, "p2")["state"] == "running" and part(chains, "p2")["amendment"] is None


def test_an_unexpected_error_is_retried_and_then_holds_only_its_part(tmp_path):
    host, chains = setup(tmp_path, parts=2)
    root = ended(tmp_path, "fict_p1", summary=None)
    write(root / "batch_summary.json", '{"stopped_')
    for _ in range(bc.ERROR_LIMIT - 1):
        chains.tick()
        assert part(chains)["state"] == "ended"
    chains.tick()
    state = part(chains)
    assert state["state"] == "held" and state["hold"]["code"] == "internal_error"
    assert state["hold"]["detail"].startswith("JSONDecodeError") and part(chains, "p2")["state"] == "running"


@pytest.mark.parametrize(
    ("statuses", "observation", "expected"),
    [
        (["completed", "not_run_workflow_halt", "not_run_workflow_halt"], "closed", "running"),
        (["completed", "failed", "completed"], "closed", "done"),
        (["completed", "not_run_workflow_halt", "completed"], "quarantined_unresolved", "waiting_reconcile"),
    ],
)
def test_the_recovery_planner_drives_the_dry_run(tmp_path, statuses, observation, expected):
    host, chains = setup(tmp_path)
    chains.seams.dry_run = bc.plan_dry_run
    profiles = [{"label": f"P{i}", "config_id": f"c{i}"} for i in range(1, len(statuses) + 1)]
    root = tmp_path / "fict_p1" / "batches" / "fict_p1"
    write(
        root / "specification.json",
        {
            "batch": "fict_p1",
            "mode": "linked-acceptance",
            "medication_names_only": True,
            "scenario_design": "emergency-v3",
            "cases": [{"case_id": "fict-a", "group": "copd"}],
            "linked_acceptance": {"profiles": profiles, "planned_unique_encounters": len(statuses)},
            "execution_policy": {},
        },
    )
    write(
        root / "batch_summary.json",
        {
            "cases": [
                {
                    "case_id": "fict-a",
                    "attempts": {
                        profile["label"]: {"status": status, "config_id": profile["config_id"]}
                        for profile, status in zip(profiles, statuses)  # noqa: B905
                    },
                }
            ],
            "native_observation": {"status": observation},
        },
    )
    write(tmp_path / "logs" / "fict_p1_run.log", "BATCH_DONE\n")
    host.results["reconcile"] = (1, "ValueError: Request r-1 ended 5 s ago; wait 600 s for a late commit.\n")
    chains.tick()
    state = part(chains)
    assert state["state"] == expected
    if expected == "running":
        assert state["batch"] == "fict_p1_r1" and state["history"][-1]["left"] == 2
    elif expected == "done":
        assert state["history"][-1] == {"batch": "fict_p1", "started": 3, "kind": "ended", "halt": None, "left": 0}
    else:
        assert host.actions() == ["reconcile"]


def test_the_matched_messages_still_occur_in_the_planner_and_reconcile(tmp_path):
    from datetime import datetime

    from twinhospital.handoff.native_reconcile import no_native_effect

    planner = (bc.PACKAGE_DIR / "linked/batch_recovery.py").read_text(encoding="utf-8")
    reconcile = (bc.PACKAGE_DIR / "handoff/native_reconcile.py").read_text(encoding="utf-8")
    assert bc.RECONCILE_FIRST in planner and bc.NOTHING_TO_RECOVER in planner
    assert bc.LATE_COMMIT in reconcile
    now = datetime.now(UTC)
    with pytest.raises(ValueError, match=bc.LATE_COMMIT):
        no_native_effect(None, tmp_path, "fictional-session", {"request_id": "r-1", "at": now.isoformat()}, None, now)


def test_run_batch_mirrors_the_end_of_native_batch(tmp_path, capsys):
    host, chains = setup(tmp_path)
    assert chains.run_batch("fict_p1_r1") == 1
    assert capsys.readouterr().out.rstrip().endswith("[fict_p1_r1] no run configuration")
    folder = tmp_path / "fict_p1_r1"
    write(folder / "run.local.json", {"batch": "fict_p1_r1"})
    write(folder / "openhis.env", (tmp_path / "fict_p1" / "openhis.env").read_text())
    host.results.update(audit=(0, "Live ED closures verified: 3\n"), report=(1, ""))
    assert chains.run_batch("fict_p1_r1") == 0
    lines = capsys.readouterr().out.splitlines()
    assert lines[-1] == "BATCH_DONE" and all(line.split(" ")[1] == "[fict_p1_r1]" for line in lines[:-1])
    assert [line.split("] ", 1)[1] for line in lines[:5]] == [
        "run started",
        "run exit=0",
        "status exit=0",
        "audit exit=0 Live ED closures verified: 3",
        "report exit=1",
    ]
    assert lines[5].split("] ", 1)[1].startswith("simulator .py files modified during the run:")
    assert [argv[3:] for _, argv, _ in host.calls] == [
        ["--config", str(folder / "run.local.json"), *args]
        for args in (
            ["run", "--execute"],
            ["status"],
            ["audit", "--observe-native"],
            ["report", "--reference", str(tmp_path / "reference.fictional.json")],
        )
    ]
    env = host.calls[0][2]
    assert env["PATH"] == NATIVE_PATH and env["TH_OPENHIS_PORT"] == "28150" and env["TZ"] == "Asia/Shanghai"
    assert (folder / ".run_started").is_file() and (folder / "audit.log").is_file() and (folder / "run.log").is_file()


def test_start_runs_each_new_part_with_native_batch_and_starts_one_watcher(tmp_path):
    host, chains = setup(tmp_path, parts=2, state="new")
    (chains.dir / "stop").touch()  # Left behind by a watcher that has ended.
    chains.start()
    (first, run_log, env), (second, _, _), (watcher, watch_log, _) = host.launched
    assert first == ["bash", "scripts/native_batch.sh", "fict_p1", "28150", "inputs-fict-p1", "--workers", "2"]
    assert second[2:5] == ["fict_p2", "28151", "inputs-fict-p2"]
    assert run_log == tmp_path / "logs" / "fict_p1_run.log"
    assert env["TH_REPO"] == str(bc.REPOSITORY_ROOT) and env["TH_WORK"] == str(tmp_path)
    assert watcher == [sys.executable, "-m", "twinhospital.tools.batch_chains", "watch", TAG, "--interval", "60"]
    assert watch_log == tmp_path / "logs" / "fict_watch.log" and not (chains.dir / "stop").exists()
    assert [part(chains, name)["state"] for name in ("p1", "p2")] == ["running", "running"]
    chains.start()
    assert len(host.launched) == 3


def test_one_watcher_runs_per_tag_and_a_stop_request_ends_it(tmp_path, capsys):
    host, chains = setup(tmp_path)
    with open(chains.dir / "watch.lock", "a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        assert chains.watch(interval=0) == 1
    assert "Another watcher runs for fict." in capsys.readouterr().out
    chains.stop()
    assert chains.watch(interval=0) == 0
    assert not (chains.dir / "stop").exists() and part(chains)["state"] == "running"
    assert log(tmp_path).splitlines()[-1].endswith("all: stop requested; watcher exits, running batches continue")


def test_status_prints_states_counts_and_hold_codes(tmp_path, capsys):
    host, chains = setup(tmp_path, parts=2)
    ended(tmp_path, "fict_p1", planned=10)
    ended(tmp_path, "fict_p2", summary={"stopped_operator": {"reason_code": "user_stop"}, **CLOSED}, planned=8)
    host.plans = [4]
    chains.tick()
    capsys.readouterr()
    chains.status()
    lines = capsys.readouterr().out.splitlines()
    assert lines[0].split() == ["part", "state", "batch", "started", "left", "hold"]
    assert lines[1].split() == ["p1", "running", "fict_p1_r1", "4", "4", "-"]
    assert lines[2].split() == ["p2", "held", "fict_p2", "8", "-", "operator_stop"]
    assert lines[3] == "total: 2 parts (held 1, running 1); 18 assignments, 6 with a final result, 12 left"
    assert lines[4] == "watcher: not running"
    chains.status(detail=True)
    detail = capsys.readouterr().out
    assert "hold operator_stop on fict_p2 since" in detail and detail.count(": user_stop") == 1


def test_release_checks_the_amendment_and_refuses_one_while_a_watcher_runs(tmp_path):
    host, chains = setup(tmp_path)
    ended(tmp_path, "fict_p1", summary={"stopped_budget": True, **CLOSED})
    chains.tick()
    assert part(chains)["hold"]["code"] == "budget_stop"
    with pytest.raises(ValueError, match="Unknown amendment"):
        chains.release(["p1"], amendment="fictional_amendment_v9")
    with pytest.raises(ValueError, match="Unknown part"):
        chains.release(["p9"])
    host.processes.append([sys.executable, "-m", "twinhospital.tools.batch_chains", "watch", TAG, "--interval", "60"])
    with pytest.raises(ValueError, match="A watcher runs"):
        chains.release(["p1"], amendment=AMENDMENT)
    chains.release(["p1"])  # Without an amendment, the running watcher takes the part.
    assert part(chains)["state"] == "ended" and host.launched == []
    host.plans = [5]
    chains.tick()
    assert part(chains)["state"] == "running"  # The released budget stop no longer holds.


def test_wrappers_runners_and_watchers_are_matched_by_separate_arguments():
    assert bc.runs_batch(["bash", "scripts/native_batch.sh", "fict_p1", "28150", "inputs-fict-p1"], "fict_p1")
    assert bc.runs_batch(["bash", "/opt/fictional/scripts/native_batch.sh", "fict_p1"], "fict_p1")
    assert not bc.runs_batch(["bash", "scripts/native_batch.sh", "fict_p10", "28159"], "fict_p1")
    run = ["/opt/fictional/.venv/bin/python", "-m", "twinhospital.tools.batch_chains", "run-batch", TAG, "fict_p1_r2"]
    assert bc.runs_batch(run, "fict_p1_r2") and not bc.runs_batch(run, "fict_p1_r1")
    handoff = [
        "python",
        "-m",
        "twinhospital.handoff.run",
        "--config",
        "/opt/fictional/work/fict_p1_r2/run.local.json",
        "run",
    ]
    assert bc.runs_batch(handoff, "fict_p1_r2") and not bc.runs_batch(handoff, "p1_r2")
    assert not bc.runs_batch(
        ["python", "-m", "twinhospital.handoff.run", "--config", "fict_p1_r2/run.local.json"], "fict_p1_r2"
    )
    runner = ["python", "-m", bc.RUNNER, "--batch", "fict_p1_r2", "--output", "/opt/fictional/work/fict_p1_r2/batches"]
    assert bc.runs_batch(runner, "fict_p1_r2") and not bc.runs_batch(runner, "fict_p1")
    assert bc.runs_batch(runner, "fict_p1_r2", wrappers=False) and bc.runs_batch(handoff, "fict_p1_r2", wrappers=False)
    assert not bc.runs_batch(run, "fict_p1_r2", wrappers=False)
    assert not bc.runs_batch(["bash", "scripts/native_batch.sh", "fict_p1"], "fict_p1", wrappers=False)
    assert not bc.runs_batch(
        ["python", "-m", "twinhospital.handoff.run", "plan-recovery", "--batch", "fict_p1_r2"], "fict_p1_r2"
    )
    assert not bc.runs_batch([], "fict_p1")
    assert bc.is_watcher(["python", "-m", "twinhospital.tools.batch_chains", "watch", TAG, "--interval", "60"], TAG)
    assert not bc.is_watcher(["python", "-m", "twinhospital.tools.batch_chains", "status", TAG], TAG)
    assert not bc.is_watcher(["python", "-m", "twinhospital.tools.batch_chains", "watch", "other"], TAG)
    rows = bc.live_processes()
    assert rows and all(row and all(isinstance(item, str) for item in row) for row in rows)


def test_the_endpoint_is_the_vllm_api_or_the_provider_endpoint_and_answers_200_or_401(tmp_path):
    host, chains = setup(tmp_path)
    plan = chains.load_plan()
    assert chains.endpoint(plan) == "http://127.0.0.1:23801/v1"
    plan["environment"]["TH_VLLM_URL"] = "http://127.0.0.1:23802"
    assert chains.endpoint(plan) == "http://127.0.0.1:23802/v1"
    plan["environment"]["TH_VLLM_URL"] = "http://127.0.0.1:23802/v1/"
    assert chains.endpoint(plan) == "http://127.0.0.1:23802/v1"
    codes = {"/ok/models": 200, "/key/models": 401, "/gone/models": 404}

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):
            self.send_response(codes.get(self.path, 500))
            self.send_header("Content-Length", "0")
            self.end_headers()

        # The handler intentionally discards all log arguments.
        def log_message(self, *args):  # pyright: ignore[reportIncompatibleMethodOverride]
            pass

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    base = f"http://127.0.0.1:{server.server_address[1]}"
    try:
        assert bc.endpoint_answers(base + "/ok") and bc.endpoint_answers(base + "/key/")
        assert not bc.endpoint_answers(base + "/gone")
    finally:
        server.shutdown()
        server.server_close()
    assert not bc.endpoint_answers(base + "/ok")


@pytest.fixture
def cohort(tmp_path, monkeypatch):
    """A fictional manifest of ten cases in five groups and the environment native_batch.sh needs."""
    work = tmp_path / "work"
    work.mkdir()
    for key in ("TH_OPENHIS_ASSETS", "TH_PROVIDER", "TH_DATA_POLICY", "TH_API_KEY_FILE"):
        path = tmp_path / f"{key.lower()}.fictional"
        path.write_text("fictional\n")
        monkeypatch.setenv(key, str(path))
    monkeypatch.setenv("TH_WORK", str(work))
    for key in bc.OPTIONAL_ENV:
        monkeypatch.delenv(key, raising=False)
    monkeypatch.setenv("TH_DIAGNOSIS_SQL", f"{tmp_path}/fict_a.sql {tmp_path}/fict_b.sql")
    monkeypatch.setenv("TH_DIAGNOSIS_ROWS", "14")
    groups = ("type2_diabetes", "heart_failure", "copd", "pneumonia", "uti")
    rows = [{"case_id": f"fict-{i:02}", "group": groups[i % 5], "path": f"cases/fict-{i:02}.json"} for i in range(10)]
    manifest = tmp_path / "cohort" / "manifest.json"
    for row in rows:
        source = manifest.parent / row["path"]
        write(source, {"fictional": row["case_id"]})
        row["file_sha256"] = hashlib.sha256(source.read_bytes()).hexdigest()
    write(manifest, {"cases": rows})
    return work, manifest


@pytest.mark.parametrize(
    ("split", "members"),
    [
        ("interleave", [[0, 3, 6, 9], [1, 4, 7], [2, 5, 8]]),
        ("contiguous", [[0, 1, 2, 3], [4, 5, 6], [7, 8, 9]]),
    ],
)
def test_prepare_splits_the_manifest_and_packs_one_bundle_per_part(cohort, split, members):
    work, manifest = cohort
    host = Host()
    chains = bc.Chains(TAG, seams=host.seams(), echo=False)
    assert chains.prepare(manifest, 3, 28150, split=split, options=["--workers", "4"]) == 0
    plan = json.loads((work / "chains" / TAG / "plan.json").read_text())
    assert [(row["part"], row["first_batch"], row["port"], row["bundle"], row["cases"]) for row in plan["parts"]] == [
        (f"p{k}", f"fict_p{k}", 28149 + k, f"inputs-fict-p{k}", len(members[k - 1])) for k in (1, 2, 3)
    ]
    packs = [argv for action, argv, _ in host.calls if action == "pack"]
    assert [[Path(argv[index + 1]).name for index, item in enumerate(argv) if item == "--case"] for argv in packs] == [
        [f"fict-{i:02}.json" for i in group] for group in members
    ]
    first = packs[0]
    assert (
        Path(first[first.index("--case") + 1]).parent == manifest.parent / "cases" and "--inherit-native" not in first
    )
    assert first[first.index("--assets") + 1] == os.environ["TH_OPENHIS_ASSETS"]
    assert first[first.index("--output") + 1] == str(work / "inputs-fict-p1")
    assert host.calls[0][2]["TZ"] == "Asia/Shanghai" and (work / "logs" / "pack_fict_p1.log").is_file()
    assert plan["split"] == split and plan["configure_options"] == ["--workers", "4"]
    assert set(plan["environment"]) == {*bc.REQUIRED_ENV, "TH_DIAGNOSIS_SQL", "TH_DIAGNOSIS_ROWS"}
    assert plan["environment"]["TH_DIAGNOSIS_ROWS"] == "14"
    state = json.loads((work / "chains" / TAG / "state.json").read_text())
    assert {name: row["state"] for name, row in state["parts"].items()} == {"p1": "new", "p2": "new", "p3": "new"}
    assert stat.S_IMODE((work / "chains" / TAG).stat().st_mode) == 0o700
    assert stat.S_IMODE((work / "inputs-fict-p1" / "manifest.json").stat().st_mode) & 0o077 == 0


def test_prepare_refuses_ports_outside_the_range_or_held_by_other_chains(cohort):
    work, manifest = cohort
    host = Host()
    chains = bc.Chains(TAG, seams=host.seams(), echo=False)
    for parts, port in ((3, 28198), (2, 28081)):
        with pytest.raises(ValueError, match="28082-28199"):
            chains.prepare(manifest, parts, port)
    write(work / "chains" / "other" / "plan.json", {"parts": [{"part": "p1", "port": 28151}]})
    with pytest.raises(ValueError, match="Port 28151 belongs to chains other"):
        chains.prepare(manifest, 3, 28150)
    with pytest.raises(ValueError, match="too long"):
        bc.Chains("f" * 84, seams=host.seams(), echo=False).prepare(manifest, 3, 28160)
    with pytest.raises(ValueError, match="fewer than 11 parts"):
        chains.prepare(manifest, 11, 28160)
    (work / "fict_p2").mkdir()
    with pytest.raises(ValueError, match="fict_p2 exists"):
        chains.prepare(manifest, 3, 28160)
    (work / "fict_p2").rmdir()
    assert host.calls == []
    chains.prepare(manifest, 3, 28152)
    with pytest.raises(ValueError, match="already prepared"):
        chains.prepare(manifest, 3, 28160)


def test_prepare_reuses_a_bundle_only_when_it_holds_the_same_cases(cohort):
    work, manifest = cohort
    rows = bc.read_json(manifest)["cases"]
    write(work / "inputs-fict-p1" / "manifest.json", {"cases": [rows[i] for i in (8, 6, 4, 2, 0)]})
    write(work / "inputs-fict-p2" / "manifest.json", {"cases": [{"case_id": "fict-01"}]})
    host = Host()
    chains = bc.Chains(TAG, seams=host.seams(), echo=False)
    with pytest.raises(ValueError, match="inputs-fict-p2 exists and holds other cases"):
        chains.prepare(manifest, 2, 28150)
    assert host.calls == [] and not (work / "chains" / TAG / "plan.json").exists()
    packed = [rows[i] for i in (1, 3, 5, 7, 9)]
    write(work / "inputs-fict-p2" / "manifest.json", {"cases": [{**packed[0], "file_sha256": "0" * 64}, *packed[1:]]})
    with pytest.raises(ValueError, match="inputs-fict-p2 exists and holds other cases"):
        chains.prepare(manifest, 2, 28150)
    write(work / "inputs-fict-p2" / "manifest.json", {"cases": packed})
    chains.prepare(manifest, 2, 28150)
    assert host.calls == [] and "p2: reusing inputs-fict-p2: 5 cases" in log(work)


def test_the_command_line_passes_options_after_a_double_dash_to_configure(cohort, keep_umask, capsys, monkeypatch):
    work, manifest = cohort
    inherited = work / "inputs-fictional-full"
    inherited.mkdir()
    monkeypatch.setenv("TH_NATIVE_STATE", str(work / "native-state"))
    monkeypatch.setenv("TH_NATIVE_PG_USER", "thpg")
    host = Host()
    assert (
        bc.main(
            [
                "prepare",
                TAG,
                "--manifest",
                str(manifest),
                "--parts",
                "2",
                "--first-port",
                "28150",
                "--inherit-native",
                str(inherited),
                "--",
                "--workers",
                "4",
                "--quick",
            ],
            seams=host.seams(),
        )
        == 0
    )
    plan = json.loads((work / "chains" / TAG / "plan.json").read_text())
    assert plan["configure_options"] == ["--workers", "4", "--quick"] and plan["inherit_native"] == str(inherited)
    assert plan["environment"]["TH_NATIVE_STATE"] == str(work / "native-state")
    assert plan["environment"]["TH_NATIVE_PG_USER"] == "thpg"
    pack = host.calls[0][1]
    assert pack[pack.index("--inherit-native") + 1] == str(inherited)
    assert (
        bc.main(
            ["prepare", TAG, "--manifest", str(manifest), "--parts", "2", "--first-port", "28160"], seams=host.seams()
        )
        == 1
    )
    assert "already prepared" in capsys.readouterr().err
    assert bc.main(["status", TAG], seams=host.seams()) == 0
    assert capsys.readouterr().out.splitlines()[1].split()[:3] == ["p1", "new", "fict_p1"]
    for argv in (["release", TAG], ["status", TAG, "--", "--quick"], ["watch", TAG, "--interval", "0"]):
        with pytest.raises(SystemExit):
            bc.main(argv, seams=host.seams())


def test_first_launch_survives_a_supervisor_exit_without_spawning_twice(tmp_path):
    host, chains = setup(tmp_path, state="new")

    class Exit(BaseException):
        pass

    def exit_after_spawn(*args, **kwargs):
        host.launch(*args, **kwargs)
        raise Exit()

    chains.seams.launch = exit_after_spawn
    with pytest.raises(Exit):
        chains.start(watch=False)
    assert part(chains)["state"] == "running"
    chains.seams.launch = host.launch
    chains.start(watch=False)
    chains.tick()
    assert len(host.launched) == 1


@pytest.mark.parametrize("at", ["plan", "launch"])
def test_watcher_crash_during_recovery_tracks_the_launched_batch_or_uses_a_fresh_index(tmp_path, at):
    host, chains = setup(tmp_path)
    ended(tmp_path, "fict_p1")
    host.plans = [4, 4]

    class Exit(BaseException):
        pass

    def after_plan(argv, *rest):
        result = host.call(argv, *rest)
        if argv[5] == "plan-recovery":
            raise Exit()
        return result

    def after_launch(*args):
        host.launch(*args)
        raise Exit()

    if at == "plan":
        chains.seams.call = after_plan
    else:
        chains.seams.launch = after_launch
    with pytest.raises(Exit):
        chains.tick()
    chains.seams.call, chains.seams.launch = host.call, host.launch
    chains.tick()
    expected = "fict_p1_r1" if at == "launch" else "fict_p1_r2"
    assert (part(chains)["batch"], part(chains)["state"]) == (expected, "running")
    assert len(host.launched) == 1 and host.launched[0][0][-1] == expected


def test_restore_ignores_inherited_native_settings_and_rejects_another_parts_instance(tmp_path, monkeypatch):
    host, chains = setup(tmp_path, parts=2)
    plan = chains.load_plan()
    first, second = plan["parts"]
    monkeypatch.setenv("TH_NATIVE_STATE", "/unrelated/fictional-project")
    monkeypatch.setenv("TH_VLLM_URL", "http://unrelated.invalid")
    own = tmp_path / first["first_batch"] / "openhis.env"
    other = tmp_path / second["first_batch"] / "openhis.env"
    restored = chains.environment(plan, first, own)
    assert "TH_NATIVE_STATE" not in restored and "TH_VLLM_URL" not in restored
    assert restored["TH_OPENHIS_PORT"] == "28150"
    own.write_text(other.read_text())
    with pytest.raises(ValueError, match="planned instance"):
        chains.handoff(plan, first, first["first_batch"], "close")
    assert host.calls == []


def test_routes_pin_one_existing_provider_and_policy_for_each_part(cohort, monkeypatch, keep_umask):
    work, manifest = cohort
    host = Host()
    for name in ("TH_PROVIDER", "TH_DATA_POLICY"):
        monkeypatch.delenv(name)
    monkeypatch.setenv("TH_VLLM_URL", "http://unrelated.invalid")
    monkeypatch.setenv("TH_NATIVE_SYSTEM_PATH", "/usr/bin:/bin")
    argv = ["prepare", TAG, "--manifest", str(manifest), "--parts", "2", "--first-port", "28150"]
    files = []
    for i in range(2):
        endpoint = f"http://127.0.0.1:{22101 + i}/v1"
        provider, policy = (work / f"{label}{i}.json" for label in ("provider", "policy"))
        write(provider, {"endpoint": endpoint})
        write(policy, {"endpoint": endpoint})
        files.append((provider, policy, endpoint))
        argv.extend(["--part-route", f"p{i + 1}", str(provider), str(policy)])
    assert bc.main(argv, seams=host.seams()) == 0
    chains = bc.Chains(TAG, seams=host.seams(), echo=False)
    plan = chains.load_plan()
    assert "TH_VLLM_URL" not in plan["environment"]
    assert plan["environment"]["TH_NATIVE_SYSTEM_PATH"] == "/usr/bin:/bin"
    chains.start(watch=False)
    assert len(host.launched) == 2
    for i, spec in enumerate(plan["parts"]):
        provider, policy, endpoint = files[i]
        env = host.launched[i][2]
        assert (env["TH_PROVIDER"], env["TH_DATA_POLICY"], env["TH_VLLM_URL"]) == (str(provider), str(policy), endpoint)
        assert chains.endpoint(plan, spec) == endpoint
        ended(work, spec["first_batch"], summary={"stopped_provider": True})
    host.processes.clear()
    host.up = False
    chains.tick()
    assert host.urls == [files[0][2], files[1][2]]
    write(files[1][1], {"endpoint": files[1][2], "revision": 2})
    with pytest.raises(ValueError, match="changed before the first launch"):
        chains.launch_first(plan, plan["parts"][1], part(chains, "p2"))
    with pytest.raises(ValueError, match="exactly one"):
        bc.part_routes([("p1", *files[0][:2])], 2)
    with pytest.raises(ValueError, match="does not name"):
        bc.part_routes([("p1", files[0][0], files[1][1])], 1)


def test_explicit_part_route_rejects_a_credential_bound_to_another_endpoint(tmp_path):
    from test_provider_profile import profile

    config = profile()
    config["endpoint"] = "http://127.0.0.1:24007/v1"
    provider, policy = tmp_path / "provider.json", tmp_path / "policy.json"
    write(provider, config)
    write(policy, {"endpoint": config["endpoint"]})
    with pytest.raises(ValueError, match="credential"):
        bc.part_routes([("p1", provider, policy)], 1)

    config["credential_scope"]["endpoint"] = config["endpoint"]
    write(provider, config)
    assert bc.part_routes([("p1", provider, policy)], 1)["p1"]["endpoint"] == config["endpoint"]


def test_prepare_serializes_port_reservations_between_tags(cohort):
    from concurrent.futures import ThreadPoolExecutor
    from threading import Event

    work, manifest = cohort
    first, second = Host(), Host()
    started, release = Event(), Event()
    a = bc.Chains("first", work, first.seams(), echo=False)
    b = bc.Chains("second", work, second.seams(), echo=False)

    def paused_pack(*args):
        started.set()
        assert release.wait(10)
        return first.call(*args)

    a.seams.call = paused_pack
    with ThreadPoolExecutor(max_workers=2) as pool:
        first_run = pool.submit(a.prepare, manifest, 1, 28150)
        try:
            assert started.wait(10)
            second_run = pool.submit(b.prepare, manifest, 1, 28150)
        finally:
            release.set()
        assert first_run.result() == 0
        with pytest.raises(ValueError, match="belongs to chains first"):
            second_run.result()
    assert second.calls == []


def test_stop_during_sleep_starts_no_new_dispatch_tick(tmp_path):
    host, chains = setup(tmp_path)
    ticks = []
    chains.tick = lambda: ticks.append(True)
    chains.seams.sleep = lambda _: (chains.dir / "stop").touch()
    assert chains.watch(interval=1) == 0
    assert ticks == [True]


def test_status_distinguishes_final_assignments_from_failed_or_missing_outputs(tmp_path, capsys):
    host, chains = setup(tmp_path)
    ended(tmp_path, "fict_p1", summary=CLOSED)
    write(chains.run_log("fict_p1"), "[fict_p1] audit exit=0\n[fict_p1] report exit=1\nBATCH_DONE\n")
    host.plans = [ValueError(NOTHING)]
    chains.tick()
    assert part(chains)["state"] == "done"
    chains.status()
    output = capsys.readouterr().out
    assert "audit for ended batches: 1 passed, 0 failed, 0 without a recorded exit" in output
    assert "report for ended batches: 0 passed, 1 failed, 0 without a recorded exit" in output


def test_duplicate_source_case_in_manifest_is_rejected_before_packing(cohort):
    work, manifest = cohort
    data = bc.read_json(manifest)
    data["cases"][1]["case_id"] = data["cases"][0]["case_id"]
    write(manifest, data)
    host = Host()
    with pytest.raises(ValueError, match="more than once"):
        bc.Chains(TAG, work, host.seams()).prepare(manifest, 2, 28150)
    assert not host.calls


def test_selected_parts_start_once_and_remaining_parts_join_the_same_plan(tmp_path):
    host, chains = setup(tmp_path, parts=4, state="new")
    original = (chains.dir / "plan.json").read_bytes()
    with pytest.raises(ValueError, match="distinct part"):
        chains.start(watch=False, only=["p1", "p5"])
    assert host.launched == []
    chains.start(watch=False, only=["p1", "p3"])
    chains.start(watch=False, only=["p1", "p3"])
    assert [row[0][2] for row in host.launched] == ["fict_p1", "fict_p3"]
    assert part(chains, "p2")["state"] == part(chains, "p4")["state"] == "new"
    chains.start(watch=False)
    assert [row[0][2] for row in host.launched] == ["fict_p1", "fict_p3", "fict_p2", "fict_p4"]
    assert (chains.dir / "plan.json").read_bytes() == original


def test_v3_plan_binds_the_runtime_inputs_policy_and_release(cohort, monkeypatch):
    from twinhospital.linked.contracts import digest
    from twinhospital.linked.provider import check_data_policy

    work, manifest = cohort
    host = Host()
    chains = bc.Chains(TAG, work, host.seams(), echo=False)
    calls = chains.seams.call

    def pack(argv, log, env):
        status = calls(argv, log, env)
        folder = Path(argv[argv.index("--output") + 1])
        data = bc.read_json(folder / "manifest.json")
        for row in data["cases"]:
            row.update(data_kind="synthetic_independent", runtime_input_hash=digest(row["case_id"]))
        write(folder / "manifest.json", data)
        write(folder / "bundle.json", {"version": "fictional"})
        return status

    chains.seams.call = pack
    routes = []
    for i in range(2):
        provider, policy = work / f"provider{i}.json", work / f"policy{i}.json"
        endpoint = f"http://127.0.0.1:{22102 + i}/v1"
        for file in (provider, policy):
            write(file, {"endpoint": endpoint})
        routes.append((f"p{i + 1}", provider, policy))
    monkeypatch.setenv("TH_COMPARISON_PLAN", "/old/fixture.json")
    monkeypatch.setenv("TH_COMPARISON_PART", "stale")
    assert (
        chains.prepare(
            manifest, 2, 28155, routes=routes, scenario_design="emergency-v3", release_root=bc.REPOSITORY_ROOT
        )
        == 0
    )
    plan = chains.load_plan()
    assert plan["scenario_design"] == "emergency-v3"
    assert plan["source_manifest_sha256"] == hashlib.sha256(manifest.read_bytes()).hexdigest()
    for spec in plan["parts"]:
        route = spec["route"]
        bundle = work / spec["bundle"]
        assert spec["bundle_manifest_sha256"] == hashlib.sha256((bundle / "manifest.json").read_bytes()).hexdigest()
        assert spec["bundle_receipt_sha256"] == hashlib.sha256((bundle / "bundle.json").read_bytes()).hexdigest()
        cases = bc.read_json(bundle / "manifest.json")["cases"]
        assert spec["runtime_case_set_sha256"] == digest(sorted((r["case_id"], r["runtime_input_hash"]) for r in cases))
        policy = bc.read_json(route["data_policy"])
        assert route["data_policy_hash"] == digest(policy)
        assert route["data_policy_provenance_sha256"] == digest(
            [check_data_policy("synthetic_independent", policy, route["endpoint"])]
        )
        env = chains.environment(plan, spec)
        assert (env["TH_COMPARISON_PLAN"], env["TH_COMPARISON_PART"]) == (str(chains.dir / "plan.json"), spec["part"])
        assert env["TH_SCENARIO_DESIGN"] == "emergency-v3"
        other = (
            ({**plan, "scenario_design": "emergency-v2"}, spec),
            (plan, {k: v for k, v in spec.items() if k != "route"}),
        )
        for other_plan, other_spec in other:
            assert not {"TH_COMPARISON_PLAN", "TH_COMPARISON_PART"} & chains.environment(other_plan, other_spec).keys()
    chains.start(watch=False, only=["p2"])
    assert len(host.launched) == 1 and host.launched[0][2]["TH_COMPARISON_PART"] == "p2"
    spec = plan["parts"][1]
    batch = spec["first_batch"] + "_r1"
    openhis = f"TH_OPENHIS_PROJECT=twinhospital-exp-smoke-fict-p2\nTH_OPENHIS_PORT={spec['port']}\n"
    write(work / spec["first_batch"] / "openhis.env", openhis)
    write(work / batch / "openhis.env", openhis)
    write(work / batch / "run.local.json", {"batch": batch})
    chains.seams.call = calls
    chains.handoff(plan, spec, batch, "check")
    assert chains.run_batch(batch) == 0
    for action, _, env in host.calls:
        if action != "pack":
            assert (env["TH_COMPARISON_PLAN"], env["TH_COMPARISON_PART"]) == (str(chains.dir / "plan.json"), "p2")
    monkeypatch.setattr(bc, "REPOSITORY_ROOT", work / "unrelated-code")
    with pytest.raises(ValueError, match="prepared release"):
        chains.start(watch=False)
    assert len(host.launched) == 1


def test_freeze_design_accepts_older_passthrough_and_refuses_conflicts():
    assert bc.design_options(None, ["--workers", "15", "--scenario-design=emergency-v3"]) == (
        "emergency-v3",
        ["--workers", "15"],
    )
    assert bc.design_options(None, ["--scenario-design", "emergency-v3"]) == ("emergency-v3", [])
    assert bc.design_options(None, []) == ("emergency-v3", [])
    with pytest.raises(ValueError, match="one ED scenario"):
        bc.design_options("emergency-v3", ["--scenario-design", "emergency-v2"])
