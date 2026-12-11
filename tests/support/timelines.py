"""Fictional timelines for the test suite."""

import json

from twinhospital.handoff import timeline
from twinhospital.linked.scenario_design import EMERGENCY_V3


def call(sequence, role, action, observation=None, response=None, status="completed", phase="consultation"):
    return {
        "sequence": sequence,
        "role": role,
        "phase": phase,
        "status": status,
        "observation": {"action": action, **(observation or {})},
        "response": response,
    }


def run(
    calls,
    transcript=(),
    activities=(),
    workflow=("direct_consultation", "physician_prescribing", "manual_documentation"),
    case_id="c",
    group="copd",
):
    return {
        "run_id": f"{case_id}:{'-'.join(workflow)}",
        "case_id": case_id,
        "group": group,
        "status": "completed",
        "scenario_design": EMERGENCY_V3,
        "prescribing_diagnosis": "own_assessment",
        "calls": list(calls),
        "activities": list(activities),
        "artifacts": {"transcript": list(transcript)},
        "conditions": {task: {"workflow": level} for task, level in zip(timeline.WORKFLOWS, workflow)},  # noqa: B905
    }


def result_table(*rows, section="ed_diagnostic_reports"):
    columns = ["name", "value_raw", "unit_raw"][: len(rows[0])]
    return {
        "ed_results": {
            "presentation": {
                "stage": "presentation",
                "tables": [
                    {
                        "section": section,
                        "common": {"status": "final"},
                        "columns": columns,
                        "rows": [list(r) for r in rows],
                    }
                ],
            }
        }
    }


def baseline_run(
    case_id, rows, words, entries, workflow=("direct_consultation", "physician_prescribing", "manual_documentation")
):
    """A run in which the physician reads result rows, records diagnoses and types a note of new words."""
    chart = result_table(*[[f"Fixture analyte {i}", str(i)] for i in range(rows)])
    recorded = {
        "action": "assessment_complete",
        "diagnoses": [{"display": f"Fixture condition {i}"} for i in range(entries)],
    }
    note = {"sections": {"Assessment": " ".join(f"w{i}" for i in range(words))}}
    return run(
        [
            call(1, "doctor", "interview", chart, {"action": "end_interview"}),
            call(2, "doctor", "record_diagnosis", {}, recorded),
            call(3, "doctor", "document", {}, {"action": "draft", "content": note}),
        ],
        workflow=workflow,
        case_id=case_id,
    )


def final_lineage(tmp_path):
    """A fictional first batch with a completed, a driver-error and a stopped assignment, and the recovery batch
    that reruns the stopped one."""
    from twinhospital.linked import batch_recovery

    def write(path, value):
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(value))

    cid = "fixture"
    first, last = tmp_path / "first", tmp_path / "last"
    levels = ("manual_documentation", "brief_to_note", "postvisit")
    profiles = []
    runs = {}
    for level in levels:
        value = baseline_run(cid, 15, 45, 1, ("direct_consultation", "physician_prescribing", level))
        profiles.append({"config_id": level, "label": level, "conditions": value["conditions"]})
        runs[level] = {**value, "config_id": level, "input_hash": "fictional"}
    spec = {
        "batch": first.name,
        "mode": "linked-acceptance",
        "medication_names_only": True,
        "scenario_design": EMERGENCY_V3,
        "prescribing_diagnosis": "own_assessment",
        "cases": [{"case_id": cid, "runtime_input_hash": "fictional", "group": "copd"}],
        "linked_acceptance": {"profiles": profiles, "planned_unique_encounters": len(profiles)},
    }
    write(first / "specification.json", spec)

    def trace(batch, level, number=1):
        label = level if number == 1 else f"{level}__retry_{number}"
        path = batch / cid / label / "runs" / "entry" / "run.json"
        write(path, {**runs[level], "run_id": f"{batch.name}:{cid}:{label}"})
        return {"status": "completed", "config_id": level, "result_path": str(path), "attempt_number": number}

    old, brief, post = levels
    records = {
        old: trace(first, old),
        brief: {"status": "driver_error", "config_id": brief},
        post: {"config_id": post, "status": "stopped_provider", "result_path": "unused-obsolete-file"},
    }
    write(first / "batch_summary.json", {"cases": [{"case_id": cid, "attempts": records}]})
    plan = batch_recovery.build_plan(first)
    write(
        last / "specification.json",
        {
            **spec,
            "batch": last.name,
            "linked_acceptance": {**spec["linked_acceptance"], "planned_unique_encounters": 1, "assignment_plan": plan},
        },
    )
    write(
        last / "batch_summary.json",
        {
            "cases": [
                {
                    "case_id": cid,
                    "attempts": {post: trace(last, post, 2)},
                    "prior_attempts": {post: [{"result_path": "unused-fresh-attempt"}]},
                }
            ]
        },
    )
    return first, last, cid, levels
