"""Ward replay, on fictional run records."""

import base64
import hashlib
import itertools
import json
import re

import pytest

from twinhospital.linked import scenario_design
from twinhospital.tools import ward_replay

TASKS = ("preconsult", "documentation", "prescription")


def run_record(levels, prescriptions=(("Fictional A",),)):
    """A fictional completed run whose log passes through every visit stage."""
    log, calls = [], []

    def role(who, action, decision=None, status="completed"):
        response = {"action": action, "utterance": "fictional words"}
        if decision:
            response["decision"] = decision
        calls.append({"sequence": len(calls) + 1, "role": who, "response": response, "observation": {}})
        log.append({"event": "role_call", "status": status, "call_sequence": len(calls)})

    def his(operation):
        log.append({"event": "business_request_outcome", "operation": operation, "readback_verified": True})

    def marker(name, **fields):
        log.append({"event": name, **fields})

    his("registration.create")
    his("queue.enter")
    if levels[0] > 1:
        marker("shared_intake_prepared", source_run_id="run-intake")
    his("encounter.begin_consultation")
    role("doctor", "ask")
    role("patient", "answer")
    role("doctor", "ask", status="failed")
    marker("ed_results_released", stage="presentation")
    his("chart.lookup")
    marker("model_call_budget")
    role("doctor", "record_diagnosis")
    his("consultation.save")
    role("scribe" if levels[1] > 1 else "doctor", "draft")
    his("note.save")
    marker("soa_note_confirmed")
    versions = []
    for number, names in enumerate(prescriptions, 1):
        decision = "approve" if number == len(prescriptions) else "return"
        role("doctor", "sign_medication_names")
        role("pharmacist", "review_medication_names", decision=decision)
        versions.append(
            {
                "version_id": f"order-{number}",
                "supersedes": versions[-1]["version_id"] if versions else None,
                "medication_names": list(names),
                "pharmacist_call": calls[-1]["sequence"],
                "review": {"decision": decision},
            }
        )
    for name in ward_replay.CLOSING:
        (his if "." in name else marker)(name)
    for sequence, record in enumerate(log, 1):
        record["sequence"] = sequence
    workflows = {task: scenario_design.WORKFLOWS[task][level - 1] for task, level in zip(TASKS, levels, strict=True)}
    run = {
        "run_id": "run-" + "".join(map(str, levels)),
        "case_id": "case-1",
        "native_complete": True,
        "workflow_complete": True,
        "conditions": {task: {"workflow": workflow} for task, workflow in workflows.items()},
        "calls": calls,
        "events": log,
        "artifacts": {
            "ed_disposition": {"code": "discharge" if levels == (1, 1, 1) else "admit"},
            "medication_name_versions": versions,
        },
    }
    return run, workflows


def selection(folder):
    final, conditions = [], {}
    for levels in itertools.product((1, 2, 3), repeat=3):
        prescriptions = (("Fictional A",), ("Fictional B <5",)) if levels == (3, 2, 1) else (("Fictional A",),)
        run, workflows = run_record(levels, prescriptions)
        config = "config-" + "".join(map(str, levels))
        conditions[config] = workflows
        path = folder / f"{config}.json"
        path.write_text(json.dumps(run), encoding="utf-8")
        final.append({"case_id": "case-1", "config_id": config, "status": "completed", "path": str(path)})
        final.append({"case_id": "case-2", "config_id": config, "status": "failed", "path": str(folder / "none.json")})
    return {"final": final, "conditions": conditions}


def test_events_follow_one_case_through_the_27_workflows(tmp_path):
    data = ward_replay.replay_events(selection(tmp_path), "case-1")

    assert list(data["flows"]) == list(ward_replay.FLOWS)
    assert data["disposition"]["A1-B1-C1"] == "discharge"
    assert set(data["disposition"].values()) == {"admit", "discharge"}
    flow = data["flows"]["A3-B2-C1"]
    acts = [event["act"] for event in flow]
    assert acts[:4] == ["registration.create", "queue.enter", "shared_intake_prepared", "encounter.begin_consultation"]
    assert acts.count("ask") == 1 and "chart.lookup" not in acts and "model_call_budget" not in acts
    assert [event["decision"] for event in flow if event["act"] == "review_medication_names"] == ["return", "approve"]
    assert {event["who"] for event in flow if event["act"] == "draft"} == {"scribe"}
    assert all(event["verified"] for event in flow if event["kind"] == "his")
    assert next(event for event in flow if event["act"] == "shared_intake_prepared")["shared"] is True
    assert next(event for event in flow if event["act"] == "ed_results_released")["wave"] == "presentation"
    assert "shared_intake_prepared" not in [event["act"] for event in data["flows"]["A1-B3-C3"]]
    assert "fictional words" not in json.dumps(data)


def test_each_return_compares_the_immediate_signed_successor():
    orders = (("A", "B"), ("C", "A"), ("A", "C"), ("B",))
    run, _ = run_record((3, 2, 1), orders)
    events = ward_replay.run_events(run)
    changes = [e.get("prescription_change") for e in events if e.get("decision") == "return"]
    assert changes == [
        {"from_version": 1, "added": ["C"], "removed": ["B"]},
        {"from_version": 2, "added": [], "removed": []},
        {"from_version": 3, "added": ["B"], "removed": ["A", "C"]},
    ]
    assert all("prescription_change" not in e for e in events if e.get("decision") != "return")
    del run["artifacts"]["medication_name_versions"]
    assert all("prescription_change" not in e for e in ward_replay.run_events(run))


def test_unlinked_signed_version_is_not_compared():
    run, _ = run_record((3, 2, 1), (("A",), ("B",)))
    run["artifacts"]["medication_name_versions"][1]["supersedes"] = "unrelated-order"
    with pytest.raises(ValueError, match="does not supersede"):
        ward_replay.run_events(run)


def test_events_need_27_completed_runs_of_the_case(tmp_path):
    chosen = selection(tmp_path)
    chosen["final"][0]["status"] = "failed"
    with pytest.raises(ValueError, match="no completed run"):
        ward_replay.replay_events(chosen, "case-1")
    with pytest.raises(ValueError, match="27 workflows"):
        ward_replay.replay_events(chosen, "case-3")


def swap(flow, first, second):
    i, j = (next(k for k, event in enumerate(flow) if event["act"] == name) for name in (first, second))
    flow[i]["act"], flow[j]["act"] = flow[j]["act"], flow[i]["act"]


def rename(flow, old, new):
    next(event for event in flow if event["act"] == old)["act"] = new


@pytest.mark.parametrize(
    ("change", "message"),
    [
        (lambda flow: flow.reverse(), "not in log order"),
        (lambda flow: rename(flow, "encounter.begin_consultation", "queue.enter"), "missing or repeated"),
        (lambda flow: swap(flow, "consultation.save", "soa_note_confirmed"), "out of order"),
        (lambda flow: rename(flow, "order.attest", "order.save"), "does not close"),
        (lambda flow: rename(flow, "draft", "ask"), "continues after the diagnosis"),
        (lambda flow: next(event for event in flow if event["act"] == "note.save").pop("verified"), "not read back"),
    ],
)
def test_flows_the_page_cannot_stage_are_refused(change, message):
    flow = ward_replay.run_events(run_record((1, 1, 1))[0])
    ward_replay.check_flow("A1-B1-C1", flow)
    change(flow)
    with pytest.raises(ValueError, match=message):
        ward_replay.check_flow("A1-B1-C1", flow)


def test_page_embeds_the_events_under_its_script_hash(tmp_path):
    data = ward_replay.replay_events(selection(tmp_path), "case-1")
    page = ward_replay.render(data, record_page="record.html")

    script = re.search(r"<script>(.*)</script>", page, re.S)
    embedded = re.search(r'<script type="application/json" id="data">(.*?)</script>', page, re.S)
    assert script and embedded
    digest = base64.b64encode(hashlib.sha256(script.group(1).encode("utf-8")).digest()).decode()
    assert f"script-src 'sha256-{digest}'" in page
    assert json.loads(embedded.group(1)) == {**data, "recordPage": "record.html"}
    assert "Fictional B <5" not in page and r"Fictional B \u003c5" in embedded.group(1)
    assert 'src="data:image/webp;base64,' in page and "connect-src 'none'" in page
    assert not re.search(r"__[A-Z]+__", page)
    assert '"recordPage":null' in ward_replay.render(data)


def test_command_line_writes_private_files(tmp_path, capsys):
    chosen = tmp_path / "selection.json"
    chosen.write_text(json.dumps(selection(tmp_path)), encoding="utf-8")
    events, page = tmp_path / "out" / "events.json", tmp_path / "out" / "replay.html"

    ward_replay.main(["events", "--selection", str(chosen), "--case", "case-1", "--output", str(events)])
    ward_replay.main(["render", "--events", str(events), "--output", str(page)])

    counts = [json.loads(line) for line in capsys.readouterr().out.splitlines()]
    assert counts[0] == counts[1] and counts[0]["flows"] == 27
    assert page.stat().st_mode & 0o777 == 0o600 and (tmp_path / "out").stat().st_mode & 0o777 == 0o700
    assert "TwinHospital" in page.read_text(encoding="utf-8")
