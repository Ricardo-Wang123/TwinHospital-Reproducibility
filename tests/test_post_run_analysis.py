"""Post-run analysis of the server study, on fictional fixtures only."""

import json
import random
import stat
from collections import Counter
from itertools import product

import pytest

from tests.support.timelines import final_lineage
from tests.support.verified_notes import run_signed_encounter
from twinhospital.handoff import post_run_analysis as pra
from twinhospital.handoff.ed_metrics import medication_name_paired_contrasts
from twinhospital.linked import note_verifier as nv
from twinhospital.linked import scenario_design

PROFILES = {
    "-".join(flows): {"conditions": {task: {"workflow": flow} for task, flow in zip(scenario_design.WORKFLOWS, flows)}}  # noqa: B905
    for flows in product(*scenario_design.WORKFLOWS.values())
}
CONDITIONS = {
    config_id: {task: c["workflow"] for task, c in profile["conditions"].items()}
    for config_id, profile in PROFILES.items()
}
PRIMARY_METRICS = {task: (metric,) for _, task, metric in pra.PRIMARY}


def fictional_rows(cases=8, seed=7):
    rng = random.Random(seed)
    rows = []
    for n in range(cases):
        for config_id in PROFILES:
            match = rng.random() < 0.6
            rows.append(
                {
                    "case_id": f"fictional-{n}",
                    "group": ("copd", "uti")[n % 2],
                    "config_id": config_id,
                    "status": "completed",
                    "initial_ed_diagnosis": {
                        "status": "scored",
                        "group_match": match,
                        "reference": {"code": "J44.1", "system": "ICD-10-CM"},
                        "initial_primary": {"code": "J44.1" if match else "N39.0", "system": "ICD-10-CM"},
                    },
                    "primary_problem_ingredient_comparison": {
                        "exact_match": False,
                        "recall": rng.choice((0.0, 0.5, 1.0)),
                        "precision": rng.choice((0.5, 1.0)),
                        "additional": [],
                    },
                }
            )
    return rows


def test_primary_contrasts_match_registered_bootstrap():
    rows = fictional_rows()
    groups = {row["case_id"]: row["group"] for row in rows}
    values = pra.assignment_values(rows, {"final": []}, {})
    alphas = (pra.ALPHA, pra.ALPHA / pra.PRIMARY_FAMILY)
    primary = pra.contrasts(values, CONDITIONS, groups, PRIMARY_METRICS, primary_only=True, alphas=alphas)
    report = {"medication_names": {"paired_contrasts": medication_name_paired_contrasts(rows, PROFILES)}}
    assert pra.registered_check(primary, report) == {"status": "identical", "contrasts_checked": 4}
    for item in primary:
        if item["factor"] == "B":  # no note scores: every block is missing
            assert item["ci_95"] is None and item["missing_blocks"] == item["planned_blocks"] == 72
            continue
        low, high = item["ci_95"]
        assert item["ci_99.17"][0] <= low <= high <= item["ci_99.17"][1]
    # With equal group sizes, weighting groups equally changes nothing, so the same draws give the same interval.
    weighted = pra.contrasts(
        values, CONDITIONS, groups, PRIMARY_METRICS, primary_only=True, alphas=alphas, weight_groups=True
    )
    for plain, equal in zip(primary, weighted):  # noqa: B905
        if plain["factor"] != "B":
            assert equal["mean_difference"] == pytest.approx(plain["mean_difference"])
            assert equal["ci_99.17"] == pytest.approx(plain["ci_99.17"])


def test_so_support_counts_unresolved_and_marks_verbatim(tmp_path):
    note = {
        "statements": [
            {"soap": "S", "label": "supported", "detail_code": "term_match", "verbatim": True},
            {"soap": "S", "label": "needs_judge", "detail_code": "partial_overlap", "verbatim": False},
            {"soap": "O", "label": "contradicted", "detail_code": "polarity_conflict", "verbatim": False},
            {"soap": "O", "label": "uncheckable", "detail_code": "generic_statement", "verbatim": False},
            {"soap": "O", "label": "uncheckable", "detail_code": "placeholder", "verbatim": False},
            {"soap": "A", "label": "supported", "detail_code": "term_match", "verbatim": False},
        ]
    }
    assert pra.note_measures(note) == {
        "so_support": 0.25,
        "so_contradiction": 0.25,
        "so_unresolved_share": 0.25,
        "so_support_resolved": 0.5,
        "so_support_without_verbatim": 0.0,
    }

    run, _ = run_signed_encounter(tmp_path)
    evidence = next(
        item["text"]
        for item in nv._evidence_items(nv.build_evidence_registry(run)["confirmed"])
        if len(item["text"].split()) >= 3
    )
    copied, invented = f"  {evidence.upper()}  ", "Fictional finding seen nowhere else"
    content = run["artifacts"]["attested_note"]["content"]
    content["sections"]["Objective"]["Physical Examination"] += [copied, invented]
    path = tmp_path / "run.json"
    path.write_text(json.dumps(run))
    run_id, scored = pra.score_note({"run_id": run["run_id"], "path": str(path)})
    texts = {s["id"]: s["text"] for s in nv.extract_statements(content)}
    flags = {pra._normal(texts[s["claim"]]): s["verbatim"] for s in scored["statements"]}
    assert run_id == run["run_id"] and flags[pra._normal(copied)] is True and flags[pra._normal(invented)] is False


def test_losses_by_arm_and_primary_problem_insulin_share():
    rows = fictional_rows(cases=4)
    final = []
    for row in rows:
        workflows = CONDITIONS[row["config_id"]]
        if row["case_id"] == "fictional-0" and workflows["preconsult"] == "report_during_consultation":
            row.update(status="failed", initial_ed_diagnosis={"status": "missing_assessment"})
        analogue = row["case_id"] == "fictional-1" and workflows["prescription"] == "ai_first_prescribing"
        final.append(
            {
                "case_id": row["case_id"],
                "config_id": row["config_id"],
                "problems": [
                    {"code": "N39.0", "system": "ICD-10-CM", "primary": True},
                    {"code": "J44.1", "system": "http://hl7.org/fhir/sid/icd-10-cm", "primary": False},
                ],
                "primary_prescribing": {
                    "code": "E11.65",
                    "system": "ICD-10-CM",
                    "names": ["Insulin Glargine 100 unit/mL" if analogue else "Insulin Regular Human 100 unit/mL"],
                },
            }
        )
    selection = {"final": final, "conditions": CONDITIONS, "reruns": []}
    values = pra.assignment_values(rows, selection, {})
    assert {v["diagnosis_group_any_problem"] for v in values.values()} == {1.0}

    report = pra.losses(rows, values, CONDITIONS)
    gap = next(i for i in report["primary_imbalance"] if i["contrast"] == "A3 - A1")
    assert gap["loss_share_difference"] == pytest.approx(9 / 36) and gap["over_two_points"] is True
    assert report["by_arm"]["A3"]["statuses"] == {"completed": 27, "failed": 9}

    shares = pra.insulin_analogue_share(rows, selection, CONDITIONS)
    assert shares["C2"] == {"hyperglycemia_primary_runs": 33, "insulin_analogue_runs": 9, "share": 9 / 33}
    assert shares["C1"]["insulin_analogue_runs"] == 0

    misses = pra.misses_by_case(values)
    assert misses["misses"] == sum(v["initial_diagnosis_group_match"] == 0 for v in values.values())
    assert sum(misses["cases_by_miss_count"].values()) == misses["cases_scored"] == 4


def test_select_keeps_each_final_trace_and_lists_the_reruns(tmp_path):
    _, last, cid, (old, _, post) = final_lineage(tmp_path)
    output = tmp_path / "selection.json"
    counts = pra.select([last], output)
    selection = json.loads(output.read_bytes())
    assert stat.S_IMODE(output.stat().st_mode) == 0o600
    assert counts["coverage"] == {"final_assignments": 3, "with_trace": 2, "without_trace": 1}
    final = {e["run_id"]: e for e in selection["final"]}
    assert set(final) == {f"first:{cid}:{old}", f"last:{cid}:{post}__retry_2"}
    assert final[f"last:{cid}:{post}__retry_2"]["recovered_in_batch"] == "last"
    assert [(r["batch"], r["config_id"]) for r in selection["reruns"]] == [("last", post)]
    assert set(selection["conditions"]) == {old, "brief_to_note", post}


def test_review_sampling_is_stratified_and_reproducible():
    def statement(claim, label, code="term_match", soap="S"):
        return {"claim": claim, "soap": soap, "label": label, "detail_code": code}

    selection = {"final": [{"run_id": f"r{n}", "config_id": config_id} for n, config_id in enumerate(PROFILES)]}
    note_scores = {
        f"r{n}": {
            "statements": [
                statement("s1", "needs_judge"),
                statement("s2", "contradicted"),
                statement("s3", "supported"),
                statement("s4", "uncheckable", "placeholder"),
                statement("a1", "needs_judge", "assessment_without_judge", "A"),
            ]
        }
        for n in range(len(PROFILES))
    }
    sizes = {"unresolved_per_arm": 2, "flagged": 3, "unflagged": 1, "assessment": 1}
    chosen = pra.review_samples(selection, note_scores, CONDITIONS, sizes)
    assert chosen == pra.review_samples(selection, note_scores, CONDITIONS, sizes)
    assert Counter(s for samples in chosen.values() for s in samples) == {
        "unresolved B1": 2,
        "unresolved B2": 2,
        "unresolved B3": 2,
        "flagged": 3,
        "unflagged": 1,
        "assessment": 1,
    }
    assert all(claim == "s2" for (_, claim), samples in chosen.items() if "flagged" in samples)
    assert all(claim != "s4" for _, claim in chosen)


def test_review_workbook_is_blinded_and_reversible(tmp_path):
    from openpyxl import load_workbook

    run, _ = run_signed_encounter(tmp_path)
    path = tmp_path / "run.json"
    path.write_text(json.dumps(run))
    _, note = pra.score_note({"run_id": run["run_id"], "path": str(path)})
    selection = {
        "final": [
            {"case_id": run["case_id"], "run_id": run["run_id"], "config_id": run["config_id"], "path": str(path)}
        ],
        "conditions": {run["config_id"]: {t: c["workflow"] for t, c in run["conditions"].items()}},
    }
    rows = [
        {
            "case_id": run["case_id"],
            "config_id": run["config_id"],
            "group": "copd",
            "status": "completed",
            "initial_ed_diagnosis": {
                "status": "scored",
                "group_match": False,
                "reference": {"code": "J44.1", "system": "ICD-10-CM"},
                "initial_primary": {"code": "N39.0", "system": "ICD-10-CM"},
            },
        }
    ]
    files = {}
    for name, payload in (
        ("selection", selection),
        ("rows", rows),
        ("notes", {"policy": nv.POLICY, "notes": {run["run_id"]: note}}),
    ):
        files[name] = tmp_path / f"{name}.json"
        files[name].write_text(json.dumps(payload))
    counts = pra.review(files["selection"], files["notes"], files["rows"], tmp_path / "review")
    key = json.loads((tmp_path / "review" / "review_key.private.json").read_bytes())
    assert counts["reference_cases"] == len(key["reference_cases"]) == 1
    assert counts["statements"] == len(key["statements"]) > 0
    cells = [
        str(cell)
        for sheet in load_workbook(tmp_path / "review" / "review.private.xlsx").worksheets
        for row in sheet.iter_rows(values_only=True)
        for cell in row
        if cell is not None
    ]
    hidden = {run["config_id"], run["run_id"], *selection["conditions"][run["config_id"]].values()}
    assert not any(secret in cell for cell in cells for secret in hidden)


def _replicate_world(tmp_path):
    """Fictional factorial runs of four cases in two groups: the diagnosis code follows A, the signed ingredients
    and their recall follow C, and the S/O support rate follows B."""
    tasks = ("preconsult", "documentation", "prescription")
    conditions = {
        "|".join(combo): dict(zip(tasks, combo))  # noqa: B905
        for combo in product(*(scenario_design.WORKFLOWS[task] for task in tasks))
    }
    index = {task: {workflow: i for i, workflow in enumerate(scenario_design.WORKFLOWS[task])} for task in tasks}

    def row(case_id, group, config_id, code=None):
        a, b, c = (index[task][conditions[config_id][task]] for task in tasks)
        return {
            "case_id": case_id,
            "group": group,
            "config_id": config_id,
            "status": "completed",
            "initial_ed_diagnosis": {
                "status": "scored",
                "group_match": True,
                "initial_primary": {"code": code or f"X{a}.1", "system": "ICD-10-CM"},
            },
            "primary_problem_ingredient_comparison": {
                "exact_match": False,
                "matched": [f"drug {c}"],
                "additional": [],
                "recall": (1.0, 0.5, 0.0)[c],
            },
            "final_disposition": {"observed": "admit"},
        }

    def note(config_id):
        supported = (4, 2, 3)[index["documentation"][conditions[config_id]["documentation"]]]
        return {
            "signed": True,
            "statements": [
                {
                    "claim": f"s{i}",
                    "soap": "S",
                    "heading": "History",
                    "label": "supported" if i < supported else "unsupported",
                    "detail_code": "x",
                    "verbatim": False,
                }
                for i in range(4)
            ],
        }

    def report(name, rows):
        selection = {
            "final": [
                {
                    "case_id": r["case_id"],
                    "config_id": r["config_id"],
                    "status": "completed",
                    "run_id": f"{name}:{r['case_id']}:{r['config_id']}",
                }
                for r in rows
            ],
            "conditions": conditions,
        }
        scores = {"policy": nv.POLICY, "notes": {e["run_id"]: note(e["config_id"]) for e in selection["final"]}}
        paths = []
        for part, payload in (("rows", rows), ("selection", selection), ("notes", scores)):
            paths.append(tmp_path / f"{name}.{part}.json")
            paths[-1].write_text(json.dumps(payload))
        return paths

    cases = (("case-1", "copd"), ("case-2", "copd"), ("case-3", "uti"), ("case-4", "uti"))
    baseline = "|".join(scenario_design.WORKFLOWS[task][0] for task in tasks)
    factorial = report("factorial", [row(c, g, config) for c, g in cases for config in conditions])
    first = report("repeat1", [row(c, g, baseline, code="Y0.1" if c == "case-4" else None) for c, g in cases])
    second = report("repeat2", [row(c, g, baseline) for c, g in cases])
    return factorial, (first, second), baseline


def test_replicate_variation_by_factor_and_natural_pairs(tmp_path):
    factorial, repeats, baseline = _replicate_world(tmp_path)
    output = tmp_path / "replicates.private.json"
    pra.main(
        [
            "replicates",
            "--rows",
            str(factorial[0]),
            "--selection",
            str(factorial[1]),
            "--notes",
            str(factorial[2]),
            *[x for paths in repeats for x in ("--repeat", *map(str, paths))],
            "--output",
            str(output),
        ]
    )
    outcomes = json.loads(output.read_bytes())["outcomes"]
    code = outcomes["diagnosis_code"]
    # Only case-4's first repeat disagrees: two of its three pairs differ.
    assert code["replicate"]["estimate"] == pytest.approx((2 / 3) / 4)
    assert (code["replicate"]["cases"], code["replicate"]["pairs"]) == (4, 12)
    assert code["replicate"]["status"] == "estimated" and len(code["replicate"]["ci_95"]) == 2
    assert (code["A"]["estimate"], code["B"]["estimate"], code["C"]["estimate"]) == (1.0, 0.0, 0.0)
    # The diagnosis precedes B and C, so every pair of runs that shares A is a natural replicate.
    assert code["natural_replicate"]["estimate"] == 0.0 and code["natural_replicate"]["pairs"] == 4 * 3 * 36
    assert outcomes["primary_ingredients"]["C"]["estimate"] == 1.0
    assert "natural_replicate" not in outcomes["primary_ingredients"]
    assert outcomes["primary_ingredient_recall"]["C"]["estimate"] == pytest.approx(2 / 3)
    support = outcomes["so_support"]
    assert support["B"]["estimate"] == pytest.approx(1 / 3) and support["A"]["estimate"] == 0.0
    # S and O precede prescribing: runs that share A and B differ only in C and give the same note.
    assert support["natural_replicate"]["estimate"] == 0.0 and support["natural_replicate"]["pairs"] == 4 * 9 * 3
    assert stat.S_IMODE(output.stat().st_mode) == 0o600


def test_replicates_refuse_a_repeat_batch_with_another_workflow(tmp_path):
    factorial, repeats, baseline = _replicate_world(tmp_path)
    rows = json.loads(repeats[0][0].read_bytes())
    other = next(config for config in json.loads(factorial[1].read_bytes())["conditions"] if config != baseline)
    rows[0]["config_id"] = other
    repeats[0][0].write_text(json.dumps(rows))
    selection = json.loads(repeats[0][1].read_bytes())
    selection["final"][0]["config_id"] = other
    repeats[0][1].write_text(json.dumps(selection))
    with pytest.raises(ValueError, match="other than A1-B1-C1"):
        # The fixture supplies the three factorial input paths.
        pra.replicates(*factorial, repeats, tmp_path / "out.json")  # pyright: ignore[reportCallIssue]


def test_analysis_requires_a_score_for_each_completed_run(tmp_path):
    (rows, selection_path, notes_path), _, _ = _replicate_world(tmp_path)
    selection = json.loads(selection_path.read_bytes())
    selection["reruns"] = []
    for entry in selection["final"]:
        entry["primary_prescribing"] = {}
    selection_path.write_text(json.dumps(selection))
    scores = json.loads(notes_path.read_bytes())
    scores["verifier_sha256"] = "fixture"
    postvisit = next(
        e for e in selection["final"] if selection["conditions"][e["config_id"]]["documentation"] == "postvisit"
    )
    del scores["notes"][postvisit["run_id"]]
    notes_path.write_text(json.dumps(scores))
    output = tmp_path / "analysis.json"
    with pytest.raises(ValueError, match="missing its note score"):
        pra.analyze(rows, selection_path, notes_path, output)
    assert not output.exists()

    scores["notes"][postvisit["run_id"]] = {"signed": False}
    scores["notes"]["another-selection"] = {"signed": False}
    notes_path.write_text(json.dumps(scores))
    result = pra.analyze(rows, selection_path, notes_path, output)
    contrast = next(c for c in result["primary"] if c["contrast"] == "B3 - B1")
    assert result["assignments"] == 108
    assert (contrast["matched_blocks"], contrast["planned_blocks"]) == (35, 36)


def test_selection_matches_recorded_run_id():
    row = {"case_id": "case", "config_id": "workflow", "status": "completed", "run_id": "first"}
    with pytest.raises(ValueError, match="different runs"):
        pra._validate_analysis_inputs([row], {"final": [{**row, "run_id": "second"}]}, {})


@pytest.mark.parametrize("with_trace", [True, False], ids=["run-id", "untraced-batch"])
def test_repeat_input_cannot_be_counted_twice(tmp_path, with_trace):
    (rows, selection, notes), (_, repeat), _ = _replicate_world(tmp_path)
    rr, rs, rn = repeat
    if not with_trace:
        failed = [{**r, "status": "driver_error"} for r in json.loads(rr.read_bytes())]
        rr.write_text(json.dumps(failed))
        sel = json.loads(rs.read_bytes())
        sel.update(final=[], tips=["repeat-tip"])
        rs.write_text(json.dumps(sel))
    copied_selection = tmp_path / "same-selection.json"
    copied_selection.write_bytes(rs.read_bytes())
    output = tmp_path / "replicates.json"
    with pytest.raises(ValueError, match="supplied more than once"):
        pra.replicates(rows, selection, notes, [repeat, (rr, copied_selection, rn)], output)
    assert not output.exists()
