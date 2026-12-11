"""Merged report over the parts of one ED medication-name comparison. Fictional fixtures only."""

import json
from copy import deepcopy
from pathlib import Path

import pytest

from twinhospital.handoff import medication_name_results as results
from twinhospital.paths import REPOSITORY_ROOT


def report_files(revision):
    return {
        "summary.json": {
            "revision": revision,
            "scoring_rule": results.SCORING_RULE,
            "medication_ingredient_agreement": {"identity": {"rule": results.INGREDIENT_RULE}},
        },
        "assignments.private.json": [{"revision": revision}],
        "halts.private.json": [{"revision": revision}],
    }


@pytest.mark.parametrize("published", [0, 1, 2], ids=["first-report", "legacy-directory", "refresh"])
def test_interrupted_report_preserves_snapshot(tmp_path, monkeypatch, published):
    directory = tmp_path / "report"
    for revision in range(1, published + 1):
        results._publish_report(directory, report_files(revision))
    if published:
        (directory / "review.txt").write_text("keep")

    write, replace = Path.write_text, Path.replace

    def fail_detail(path, *args, **kwargs):
        if path.name == "assignments.private.json":
            raise OSError("interrupted detail")
        return write(path, *args, **kwargs)

    def fail_switch(path, target):
        if target == directory / ".report-versions" / "current":
            raise OSError("interrupted switch")
        return replace(path, target)

    with monkeypatch.context() as patch:
        if published:
            patch.setattr(Path, "replace", fail_switch)
        else:
            patch.setattr(Path, "write_text", fail_detail)
        with pytest.raises(OSError, match="interrupted"):
            results._publish_report(directory, report_files(3))

    if published:
        assert {name: json.loads((directory / name).read_bytes()) for name in report_files(0)} == report_files(
            published
        )
        assert (directory / "review.txt").read_text() == "keep"
    else:
        assert not directory.exists()
    results._publish_report(directory, report_files(3))
    assert {name: json.loads((directory / name).read_bytes()) for name in report_files(0)} == report_files(3)


def test_concurrent_report_writers_publish_one_version(tmp_path):
    from concurrent.futures import ThreadPoolExecutor

    directory = tmp_path / "report"
    with ThreadPoolExecutor(max_workers=3) as executor:
        list(executor.map(lambda n: results._publish_report(directory, report_files(n)), range(3)))
    written = {name: json.loads((directory / name).read_bytes()) for name in report_files(0)}
    assert written == report_files(written["summary.json"]["revision"])


class Directory:
    def __init__(self, descriptor):
        self.descriptor = descriptor


def part(cases, *, halts=None, anomalies=None, recovery=None, descriptor=None, **spec_fields):
    spec = {
        "scenario_design": "emergency-v3",
        "code_hashes": {"clinical.py": "h1"},
        "models": {"role_model": "m"},
        "batch": f"part_{cases[0]}",
        "cases": [{"case_id": case} for case in cases],
        "acceptance_source_patient_hashes": {case: "x" for case in cases},
        "linked_acceptance": {"profiles": [{"label": "A1-B1-C1"}], "planned_unique_encounters": len(cases)},
        "native_observation": {"workflow_policy_hash": cases[0], "observer": "fixture"},
        **spec_fields,
    }
    return {
        "spec": spec,
        "profiles": {},
        "directory": Directory(descriptor or {"sha256": "catalogue"}),
        "reference_bytes": b"reference",
        "medication_reference_bytes": None,
        "rows": {(case, "cfg"): {"case_id": case, "config_id": "cfg", "status": "completed"} for case in cases},
        "halts": halts or {"status": "observed", "counts": {"model_output_format": {"halts": 1, "dispatched": 3}}},
        "anomalies": anomalies or {"batch": spec["batch"], "status": "not_recorded_by_policy", "counts": None},
        "incidents": [{"case_id": case} for case in cases],
        "recovery": recovery,
    }


def test_parts_merge_rows_halts_incidents_and_lineages():
    lineage = {"batches": ["part_c", "part_c_r1"]}
    merged = results.merge_parts([part(["a", "b"]), part(["c"], recovery=lineage)], ["p1", "p2"])
    assert sorted(merged["rows"]) == [("a", "cfg"), ("b", "cfg"), ("c", "cfg")]
    assert merged["halts"]["status"] == "observed" and len(merged["halts"]["by_part"]) == 2
    assert merged["halts"]["counts"] == {"model_output_format": {"halts": 2, "dispatched": 6}}
    assert [incident["case_id"] for incident in merged["incidents"]] == ["a", "b", "c"]
    assert merged["recovery"] == {"parts": [None, lineage]}
    assert merged["parts"] == [{"batch": "p1", "cases": 2, "planned": 2}, {"batch": "p2", "cases": 1, "planned": 1}]


def test_merge_preserves_observed_and_unrecorded_periods():
    def observed(batch, n):
        return {
            "batch": batch,
            "halt_policy": "encounter_anomalies_per_assignment_v1",
            "status": "observed",
            "counts": {"model_output_format": {"model_output_contract_invalid": n, "total": n}},
        }

    old = {
        "batch": "a0",
        "halt_policy": "first_classified_terminal_anomaly_per_session",
        "status": "not_recorded_by_policy",
        "counts": None,
    }
    chain_a = results.batch_recovery.merge_anomaly_counts(old, observed("a1", 2))
    chain_b = results.batch_recovery.merge_anomaly_counts(observed("b0", 1), observed("b1", 3))
    parts = [part(["a"], anomalies=chain_a), part(["b"], anomalies=chain_b), part(["c"], anomalies=observed("c", 5))]
    names = ["a1", "b1", "c"]
    report = results.merge_parts(parts, names)["anomalies"]
    assert (report["status"], report["batches_without_anomaly_recording"]) == ("partially_recorded", ["a0"])
    assert report["counts"] == {"model_output_format": {"model_output_contract_invalid": 11, "total": 11}}
    assert [(row["part"], row["batch"]) for row in report["by_batch"]] == [
        ("a1", "a0"),
        ("a1", "a1"),
        ("b1", "b0"),
        ("b1", "b1"),
        ("c", "c"),
    ]
    assert report["by_batch"][0]["counts"] is None and report["by_batch"][0]["halt_policy"] == old["halt_policy"]

    parts[2]["anomalies"] = {"batch": "c", "status": "anomaly_log_incomplete", "counts": None}
    incomplete = results.merge_parts(parts, names)["anomalies"]
    assert incomplete["status"] == "anomaly_log_incomplete" and incomplete["counts"] is None
    assert incomplete["by_batch"][-1]["part"] == "c"


def test_missing_halt_observation_keeps_counts_open():
    merged = results.merge_parts(
        [part(["a"]), part(["b"], halts={"status": "not_recorded", "counts": None})], ["p1", "p2"]
    )
    assert merged["halts"]["status"] == "not_recorded" and merged["halts"]["counts"] is None


@pytest.mark.parametrize(
    "change, field",
    [
        ({"code_hashes": {"clinical.py": "h2"}}, "code_hashes"),
        ({"models": {"role_model": "other"}}, "models"),
        (
            {"linked_acceptance": {"profiles": [{"label": "A2-B2-C2"}], "planned_unique_encounters": 1}},
            "linked_acceptance.profiles",
        ),
        ({"native_observation": {"workflow_policy_hash": "b", "observer": "other"}}, "native_observation"),
    ],
)
def test_parts_that_differ_in_their_setup_are_refused(change, field):
    with pytest.raises(ValueError, match=f"Differs in: {field}$"):
        results.merge_parts([part(["a"]), part(["b"], **change)], ["p1", "p2"])


def test_merge_rejects_case_overlap_and_incompatible_inputs():
    with pytest.raises(ValueError, match="more than one part"):
        results.merge_parts([part(["a", "b"]), part(["b"])], ["p1", "p2"])
    with pytest.raises(ValueError, match="catalogue and references"):
        results.merge_parts([part(["a"]), part(["b"], descriptor={"sha256": "other"})], ["p1", "p2"])
    other_reference = part(["b"])
    other_reference["reference_bytes"] = b"other"
    with pytest.raises(ValueError, match="catalogue and references"):
        results.merge_parts([part(["a"]), other_reference], ["p1", "p2"])
    with pytest.raises(ValueError, match="at least two parts"):
        results.merge_parts([part(["a"])], ["p1"])


def renamed(scored, old, new):
    """The same scored batch as if it had run a second fictional case."""
    copy = deepcopy(scored)
    copy["rows"] = {
        (new if case == old else case, config): json.loads(json.dumps(row).replace(f'"{old}"', f'"{new}"'))
        for (case, config), row in scored["rows"].items()
    }
    copy["spec"]["cases"] = [
        {**case, "case_id": new} if case["case_id"] == old else case for case in copy["spec"]["cases"]
    ]
    return copy


def test_merge_counts_each_assignment_once(tmp_path):
    from tests.support.reports import run_two_drug_batch

    names = ["DrugPrimary", "DrugSecondary", "DrugAlt"]
    base_catalogue = {
        "version": "fixture",
        "native_mapping_sha256": "fixture",
        "official_names": names,
        "official_formulary_codes": ["fixture"],
        "products": [
            {"drug_code": f"MIM-{i}", "name": name, "source_formulary_code": "fixture"} for i, name in enumerate(names)
        ],
    }
    batch, case_rows, _ = run_two_drug_batch(tmp_path, base_catalogue)
    single = results.write_medication_name_report(batch, case_rows, None, tmp_path / "single")
    first = results._assignment_rows(batch, case_rows, None)
    merged = results._write_report(
        results.merge_parts([first, renamed(first, "example", "example2")], ["part1", "part2"]), tmp_path / "merged"
    )
    assert merged["planned"] == 2 * single["planned"] == 6
    assert merged["assignment_statuses"] == {status: 2 * n for status, n in single["assignment_statuses"].items()}
    assert merged["merged_parts"] == [
        {"batch": "part1", "cases": 1, "planned": 3},
        {"batch": "part2", "cases": 1, "planned": 3},
    ]
    assert merged["initial_ed_diagnosis"]["scored"] == 2 * single["initial_ed_diagnosis"]["scored"]
    [written] = (tmp_path / "merged").glob("*/summary.json")
    assert json.loads(written.read_text(encoding="utf-8"))["merged_parts"] == merged["merged_parts"]
    rows = json.loads(written.with_name("assignments.private.json").read_text(encoding="utf-8"))
    assert sorted(
        {row["case_id"] for row in rows.values()} if isinstance(rows, dict) else {row["case_id"] for row in rows}
    ) == ["example", "example2"]


def test_cli_summary_includes_all_policy_periods(tmp_path):
    import subprocess
    import sys

    from tests.support.prescribing import MODELS
    from twinhospital.handoff import prepare_synthetic_ed
    from twinhospital.linked import workflow_events
    from twinhospital.linked.contracts import digest
    from twinhospital.linked.linked_acceptance import linked_profiles

    def write(path, value):
        path.write_text(json.dumps(value), encoding="utf-8")

    example = prepare_synthetic_ed.write(tmp_path / "bundle")
    profiles, _ = linked_profiles(MODELS["tool_models"], factorial=True, scenario_design="emergency-v3")
    label, levels = next(iter(profiles.items()))
    profile = {"label": label, "config_id": "cfg", "conditions": {k: v.to_dict() for k, v in levels.items()}}
    code = {"runner.py": "fixture-fingerprint"}
    configs = []
    for i, n in enumerate((0, 1, 2), 1):
        name, cid = f"part{i}", f"fictional-{i}"
        batch = tmp_path / name
        batch.mkdir()
        source = tmp_path / "bundle" / "cases" / f"{cid}.json"
        write(source, {**example, "case_id": cid})
        manifest = batch / "manifest.json"
        write(manifest, {"cases": [{"case_id": cid, "path": str(source)}]})
        cfg = batch / "run.json"
        write(
            cfg,
            {
                "mode": "comparison",
                "batch": name,
                "batches": str(tmp_path),
                "manifest": str(manifest),
                "scenario_design": "emergency-v3",
                "medication_names_only": True,
            },
        )
        configs.append(str(cfg))
        policy = (
            workflow_events.halt_policy()
            if n
            else {"app_iii_halt_logging": "first_classified_terminal_anomaly_per_session"}
        )
        write(
            batch / "specification.json",
            {
                "batch": name,
                "medication_names_only": True,
                "models": MODELS,
                "scenario_design": "emergency-v3",
                "code_hashes": code,
                "execution_policy": {**policy, "workers": i},
                "cases": [{"case_id": cid, "group": example["group"]}],
                "linked_acceptance": {"profiles": [profile], "planned_unique_encounters": 1},
            },
        )
        start = f"2025-02-0{i}T10:00:00+00:00"
        finish = f"2025-02-0{i}T10:30:00+00:00"
        write(
            batch / "batch_summary.json",
            {"cases": [{"case_id": cid, "attempts": {}}], "session_started_at": start, "session_finished_at": finish},
        )
        events = [
            {"event": "batch_session_started", "session_id": start},
            *(
                {
                    "event": "workflow_anomaly_recorded",
                    "session_id": start,
                    "case_id": cid,
                    "profile": label,
                    "config_id": "cfg",
                    "attempt_number": attempt,
                    "category": "model_output_format",
                    "reason_code": "model_output_contract_invalid",
                }
                for attempt in range(1, n + 1)
            ),
            {"event": "batch_session_finished", "session_id": start},
        ]
        (batch / "batch_sessions.jsonl").write_text("".join(json.dumps(e) + "\n" for e in events), encoding="utf-8")

    output = tmp_path / "merged"
    subprocess.run(
        [
            sys.executable,
            "-m",
            "twinhospital.handoff.run",
            "--config",
            configs[0],
            "report",
            "--merge",
            configs[1],
            "--merge",
            configs[2],
            "--output",
            str(output),
        ],
        cwd=REPOSITORY_ROOT,
        check=True,
        stdout=subprocess.DEVNULL,
    )
    summary = json.loads((output / "medication_names_workflow" / "summary.json").read_bytes())
    assert summary["planned"] == 3
    anomalies = summary["app_iii_workflow_anomalies"]
    assert anomalies["status"] == "partially_recorded" and anomalies["batches_without_anomaly_recording"] == ["part1"]
    assert anomalies["counts"]["model_output_format"]["model_output_contract_invalid"] == 3
    for i, row in enumerate(anomalies["by_batch"], 1):
        assert row["part"] == row["batch"] == f"part{i}"
        assert row["session_started_at"].startswith(f"2025-02-0{i}") and row["workers"] == i
        assert row["code_hashes_sha256"] == digest(code)
