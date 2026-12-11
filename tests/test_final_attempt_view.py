"""Compare selection-file bytes with the original ordered summary overlay on fictional tips."""

import json
from collections import Counter
from collections.abc import Iterator
from pathlib import Path

import pytest

from tests.support.batches import write
from tests.support.timelines import final_lineage
from twinhospital.handoff import post_run_analysis, timeline_inputs
from twinhospital.linked import batch_recovery, run_batch
from twinhospital.linked.attempt_view import selected_assignments


def old_selection(tips: list[Path], coverage: Counter, partition_plan=None) -> Iterator[tuple]:
    for tip in tips:
        rows = {}
        for batch in batch_recovery.lineage(tip):
            spec = json.loads((batch / "specification.json").read_bytes())
            summary = json.loads((batch / "batch_summary.json").read_bytes())
            for case in summary["cases"]:
                for record in case["attempts"].values():
                    key = case["case_id"], record["config_id"]
                    row = {"batch": batch, "record": record}
                    if key in rows:
                        row.update(recovered_in_batch=spec["batch"], source_status=rows[key]["record"]["status"])
                    rows[key] = row
        for row in rows.values():
            coverage["final_assignments"] += 1
            file = row["record"].get("result_path")
            if file:
                path = (row["batch"] / file).resolve()
                coverage["with_trace"] += 1
                yield row, path, json.loads(path.read_bytes())
            else:
                coverage["without_trace"] += 1


@pytest.mark.parametrize("amended", [False, True])
def test_selection_file_and_trace_coverage(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, amended: bool) -> None:
    first, tip, cid, (manual, brief, post) = final_lineage(tmp_path)
    if amended:
        summary = json.loads((tip / "batch_summary.json").read_bytes())
        summary["cases"][0]["prior_attempts"][post] = [
            {
                "config_id": post,
                "status": "driver_error",
                "error_type": "ValueError",
                "failure_reason": batch_recovery.CONTINUATION_LOCK_REFUSAL,
            }
        ]
        write(tip / "batch_summary.json", summary)
        changed = {"continuation.py": "2" * 64}
        monkeypatch.setattr(run_batch, "code_fingerprint", lambda: changed)
        plan = batch_recovery.build_plan(tip, amendment="continuation_lock_release_v2")
        assert [(r["case_id"], r["profile"], r["source_status"]) for r in plan["assignments"]] == [
            (cid, post, "completed")
        ]
        spec = json.loads((tip / "specification.json").read_bytes())
        tip = tmp_path / "amended"
        spec["linked_acceptance"]["assignment_plan"] = plan
        write(tip / "specification.json", {**spec, "batch": tip.name, "code_hashes": changed})
        write(
            tip / "batch_summary.json",
            {
                "cases": [
                    {
                        "case_id": cid,
                        "attempts": {post: {"config_id": post, "status": "failed", "error_type": "WorkflowFailure"}},
                    }
                ]
            },
        )

    selected = [row.attempt for row in selected_assignments([tip])]
    assert [(r.profile, r.batch, r.lineage_position) for r in selected] == [
        (manual, first, 0),
        (brief, first, 0),
        (post, tip, 2 if amended else 1),
    ]
    # These small traces exercise selection. The scoring functions have their own fixtures.
    monkeypatch.setattr(post_run_analysis, "primary_prescribing", lambda run: None)
    output = tmp_path / "selection.json"
    counts = post_run_analysis.select([tip], output)
    expected = tmp_path / "old.json"
    monkeypatch.setattr(timeline_inputs, "final_attempts", old_selection)
    assert post_run_analysis.select([tip], expected) == counts
    assert expected.read_bytes() == output.read_bytes()


def test_partitioned_tips_keep_selection_bytes_and_part_order(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from tests.support.partitions import fixture_plan
    from twinhospital.linked.native_partition import NativePartitionPlan

    path, specs = fixture_plan(tmp_path)
    plan = NativePartitionPlan(path)
    tips = []
    profile = {"label": "fixture-profile", "config_id": "fixture-config", "conditions": {}}
    for index, spec in enumerate(specs, 1):
        tip = tmp_path / spec["batch"]
        tips.append(tip)
        spec.update(
            mode="linked-acceptance",
            medication_names_only=True,
            linked_acceptance={"profiles": [profile], "planned_unique_encounters": 1},
            native_partition=plan.binding(spec, f"p{index}"),
        )
        case = spec["cases"][0]
        cid = case["case_id"]
        record = {"status": "failed", "config_id": profile["config_id"]}
        if index == 2:
            file = tip / cid / "fixture-profile" / "run.json"
            write(
                file,
                {
                    **record,
                    "case_id": cid,
                    "run_id": f"{tip.name}:{cid}:fixture-profile",
                    "conditions": {},
                    "scenario_design": spec["scenario_design"],
                    "input_hash": case["runtime_input_hash"],
                    "calls": [],
                },
            )
            record["result_path"] = str(file)
        write(tip / "specification.json", spec)
        write(tip / "batch_summary.json", {"cases": [{"case_id": cid, "attempts": {profile["label"]: record}}]})

    with pytest.raises(ValueError, match="exactly one terminal batch"):
        list(timeline_inputs.final_attempts(tips[:1], Counter(), plan))
    monkeypatch.setattr(post_run_analysis, "primary_prescribing", lambda run: None)
    output = tmp_path / "selected.json"
    counts = post_run_analysis.select(tips[::-1], output, path)
    assert counts["coverage"] == {"final_assignments": 2, "with_trace": 1, "without_trace": 1}
    expected = tmp_path / "original.json"
    monkeypatch.setattr(timeline_inputs, "final_attempts", old_selection)
    post_run_analysis.select(tips[::-1], expected, path)
    assert output.read_bytes() == expected.read_bytes()
