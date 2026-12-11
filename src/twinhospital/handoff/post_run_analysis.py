"""Post-run analysis of the emergency-v3 server study (study/EMERGENCY_V3.md#analysis-plan).

Run the current analysis with uv run python -m twinhospital.handoff.post_run_analysis.
Every step writes one private file (mode 0600) and prints counts only, never patient text.

1. ``select`` follows the final batch tips to the final attempt of every planned assignment, as the registered
   report and ``timeline.py --final-batches`` do. It keeps each trace's path and the codes the analysis needs: the
   problems of the first completed assessment, and the primary prescribing problem with the names signed for it.
   It also lists every recovery batch's reruns with their reason.
2. ``notes`` labels each statement of each selected signed note with the installed verifier and marks the
   statements that copy a visible evidence sentence. The output retains labels only.
3. ``analyze`` computes the plan's results from the registered report's assignment rows
   (``assignments.private.json``), the selection and the note scores.
4. ``review`` writes the blinded clinician review workbook and its private key.
5. ``replicates`` compares runs of the same case two at a time: the repeat batches' A1-B1-C1 runs beside the case's
   final A1-B1-C1 run, and the factorial runs that differ in one factor or share every factor acting before an
   outcome (study/EMERGENCY_V3.md#replicate-runs).

Code letters: A consultation (``preconsult``), B prescribing (``prescription``), C documentation
(``documentation``). Output keys use the plan's visit-order letters: A consultation, B documentation, C prescribing.
"""

from __future__ import annotations

import argparse
import json
import os
import re
import sys
from collections import Counter, defaultdict
from collections.abc import Mapping
from hashlib import sha256
from pathlib import Path
from typing import Any, cast

from openpyxl.worksheet.worksheet import Worksheet

from twinhospital.linked.records import SelectionEntry

ALPHA = 0.05
PRIMARY_FAMILY = 6
# Plan letter, code task and the primary outcome of each factor.
PRIMARY = (
    ("A", "preconsult", "initial_diagnosis_group_match"),
    ("B", "documentation", "so_support"),
    ("C", "prescription", "primary_ingredient_recall"),
)
NOTE_MEASURES = (
    "so_support",
    "so_contradiction",
    "so_unresolved_share",
    "so_support_resolved",
    "so_support_without_verbatim",
)
HYPERGLYCEMIA_GROUP = "type2_diabetes"
# Basal and prandial insulin analogues, premixed analogues included, by generic or brand name. Human regular and
# NPH insulin are not analogues.
INSULIN_ANALOGUE = re.compile(
    r"(?i)\b(?:glargine|detemir|degludec|lispro|aspart|glulisine|lantus|basaglar|semglee|toujeo|levemir|tresiba|"
    r"humalog|admelog|lyumjev|novolog|fiasp|apidra)\b"
)


def write_private(path, payload):
    path = Path(path).resolve()
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    temporary = path.with_name(path.name + ".tmp")
    descriptor = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(descriptor, "w", encoding="utf-8") as stream:
        json.dump(payload, stream, ensure_ascii=False, indent=1)
        stream.write("\n")
    os.replace(temporary, path)


def read_json(path):
    return json.loads(Path(path).read_bytes())


# 1. select -----------------------------------------------------------------------------------------------------


def assessment_problems(run):
    """Codes of the first completed physician assessment, the one the registered report scores."""
    from twinhospital.handoff import ed_metrics
    from twinhospital.linked import scenario_design

    assessment = next(
        (
            call["response"]
            for call in scenario_design.completed_calls(run)
            if call.get("role") == "doctor"
            and call.get("observation", {}).get("action") in ed_metrics.DIAGNOSIS_ACTIONS
            and call.get("response", {}).get("action") == "assessment_complete"
        ),
        None,
    )
    if assessment is None:
        return None
    return [
        {"code": item.get("code"), "system": item.get("system"), "primary": item.get("primary") is True}
        for item in assessment.get("diagnoses") or []
        if isinstance(item, dict)
    ]


def primary_prescribing(run):
    """The primary prescribing problem's code and the names the approved order binds to it."""
    from twinhospital.handoff import ed_metrics

    coherence = ed_metrics.coherence_measures(run)
    problem = next(
        (
            p
            for p in (run.get("artifacts") or {}).get("prescribing_problems") or ()
            if p["problem_id"] == coherence["primary_problem_id"]
        ),
        None,
    )
    return {
        "code": problem and problem.get("code"),
        "system": problem and problem.get("system"),
        "names": coherence["primary_problem_medication_names"],
    }


def select(tips, output, partition_plan=None):
    from twinhospital.handoff.timeline_inputs import final_attempts
    from twinhospital.linked import batch_recovery
    from twinhospital.linked.native_partition import NativePartitionPlan

    coverage = Counter()
    plan = NativePartitionPlan(partition_plan) if partition_plan else None
    final: list[SelectionEntry] = [
        {
            "case_id": run["case_id"],
            "config_id": run["config_id"],
            "run_id": run["run_id"],
            "status": run["status"],
            "path": str(path),
            "batch": row["batch"].name,
            "recovered_in_batch": row.get("recovered_in_batch"),
            "source_status": row.get("source_status"),
            "problems": assessment_problems(run),
            "primary_prescribing": primary_prescribing(run),
        }
        for row, path, run in final_attempts(tips, coverage, plan)
    ]
    conditions, reruns = {}, []
    for tip in tips:
        for batch in batch_recovery.lineage(tip):
            spec = read_json(batch / "specification.json")
            for profile in spec["linked_acceptance"]["profiles"]:
                workflows = {task: c["workflow"] for task, c in profile["conditions"].items()}
                if conditions.setdefault(profile["config_id"], workflows) != workflows:
                    raise ValueError("A workflow identifier names different conditions in two batches.")
            if batch_recovery.is_recovery(spec):
                assignment_plan = spec["linked_acceptance"]["assignment_plan"]
                amendment = (assignment_plan.get("code_amendment") or {}).get("id")
                reruns += [
                    {
                        "batch": batch.name,
                        "amendment": amendment,
                        "case_id": row["case_id"],
                        "config_id": row["config_id"],
                        "source_status": row["source_status"],
                        "recovery_reason": row["recovery_reason"],
                    }
                    for row in assignment_plan["assignments"]
                ]
    write_private(
        output,
        {
            "tips": [Path(tip).name for tip in tips],
            "coverage": dict(coverage),
            "conditions": conditions,
            "final": final,
            "reruns": reruns,
        },
    )
    counts = {
        "coverage": dict(coverage),
        "statuses": dict(Counter(e["status"] for e in final)),
        "reruns_by_reason": dict(Counter(r["recovery_reason"] for r in reruns)),
    }
    print(json.dumps(counts, sort_keys=True))
    return counts


# 2. notes ------------------------------------------------------------------------------------------------------


def _normal(text):
    return " ".join(str(text).casefold().split()).strip(" -*•").rstrip(".!? ")


def _sentences(text):
    return [s for s in re.split(r"(?<=[.!?])\s+|\n+", str(text)) if s.strip()]


def score_note(entry: Mapping[str, Any]) -> tuple[str, dict[str, Any]]:
    """Verifier labels of one signed note's statements, and whether each copies a visible evidence sentence."""
    from twinhospital.linked import note_verifier as nv

    run = read_json(entry["path"])
    if run["run_id"] != entry["run_id"]:
        raise ValueError("The selected run ID differs from the trace being scored.")
    signed = nv.verify_encounter(run, key_facts=()).get("versions", {}).get("signed")
    if signed is None:
        return entry["run_id"], {"signed": False}
    content = run["artifacts"]["attested_note"]["content"]
    texts = {s["id"]: s["text"] for s in nv.extract_statements(content, version_label="signed")}
    visible = {
        _normal(sentence)
        for item in nv._evidence_items(nv.build_evidence_registry(run)["confirmed"])
        for sentence in [item["text"], *_sentences(item["text"])]
    } - {""}
    return entry["run_id"], {
        "signed": True,
        "statements": [
            {
                "claim": v["claim"],
                "soap": v["soap"],
                "heading": v["heading"],
                "label": v["label"],
                "detail_code": v["detail_code"],
                "verbatim": _normal(texts[v["claim"]]) in visible,
            }
            for v in signed["statement_verdicts"]
        ],
    }


def notes(selections, output, workers=16):
    from multiprocessing import Pool

    from twinhospital.linked import note_verifier as nv

    entries = {
        e["run_id"]: e for selection in selections for e in read_json(selection)["final"] if e["status"] == "completed"
    }
    with Pool(workers) as pool:
        scored = dict(pool.imap_unordered(score_note, sorted(entries.values(), key=lambda e: e["run_id"]), chunksize=4))
    source = Path(nv.__file__)
    write_private(
        output, {"policy": nv.POLICY, "verifier_sha256": sha256(source.read_bytes()).hexdigest(), "notes": scored}
    )
    labels = Counter(
        s["label"] for note in scored.values() for s in note.get("statements", ()) if s["soap"] in ("S", "O")
    )
    counts = {
        "policy": nv.POLICY,
        "notes": len(scored),
        "signed": sum(n["signed"] for n in scored.values()),
        "so_labels": dict(labels),
    }
    print(json.dumps(counts, sort_keys=True))
    return counts


# 3. analyze ----------------------------------------------------------------------------------------------------


def note_measures(note):
    """S/O measures of one signed note. A statement is every itemized S or O entry except the "none recorded"
    placeholder (study/NOTE_VERIFIER.md), so the primary denominator includes statements the verifier leaves
    unresolved or finds uncheckable."""
    statements = [
        s for s in (note or {}).get("statements", ()) if s["soap"] in ("S", "O") and s["detail_code"] != "placeholder"
    ]
    if not statements:
        return dict.fromkeys(NOTE_MEASURES)
    labels = Counter(s["label"] for s in statements)
    resolved = labels["supported"] + labels["contradicted"] + labels["unsupported"]
    original = [s for s in statements if not s["verbatim"]]
    return {
        "so_support": labels["supported"] / len(statements),
        "so_contradiction": labels["contradicted"] / len(statements),
        "so_unresolved_share": labels["needs_judge"] / len(statements),
        "so_support_resolved": labels["supported"] / resolved if resolved else None,
        "so_support_without_verbatim": (
            sum(s["label"] == "supported" for s in original) / len(original) if original else None
        ),
    }


def _group_of(item):
    from twinhospital.handoff import ed_metrics

    if not item or not isinstance(item.get("code"), str):
        return None
    return ed_metrics.diagnosis_group(item["code"], ed_metrics.icd_system(item.get("system")))


def assignment_values(rows, selection, note_scores, corrected_reference=None):
    """Every outcome the analysis contrasts, for every planned assignment; None where it has no value."""
    from twinhospital.handoff import ed_metrics

    final = {(e["case_id"], e["config_id"]): e for e in selection["final"]}
    references = {}
    for row in rows:
        reference = (row.get("initial_ed_diagnosis") or {}).get("reference")
        if reference:
            references.setdefault(row["case_id"], _group_of(reference))
    values = {}
    for row in rows:
        key = (row["case_id"], row["config_id"])
        entry = final.get(key) or {}
        measures = ed_metrics._name_contrast_measures(row)
        note = (note_scores or {}).get(entry.get("run_id")) if row.get("status") == "completed" else None
        reference = references.get(row["case_id"])
        problems = entry.get("problems")
        any_problem = (
            None if problems is None or reference is None else float(any(_group_of(p) == reference for p in problems))
        )
        corrected = None
        if measures["initial_diagnosis_group_match"] is not None:
            target = (corrected_reference or {}).get(row["case_id"], reference)
            primary = (row["initial_ed_diagnosis"] or {}).get("initial_primary")
            corrected = float(_group_of(primary) == target) if target else None
        values[key] = {
            **measures,
            **cast(dict[str, Any], note_measures(note)),
            "diagnosis_group_any_problem": any_problem,
            "diagnosis_group_match_corrected_reference": corrected,
        }
    return values


def paired_contrast(
    values, conditions, groups, task, comparator, condition, metric, alphas=(ALPHA,), weight_groups=False
):
    """The registered estimator (ed_metrics.medication_name_paired_contrasts): a block is one case and fixed
    levels of the other two factors; average the block differences within each case, then over cases. Every
    interval comes from the same bootstrap draws (summarize_paid_runs.matched_effort_interval)."""
    from statistics import fmean

    from twinhospital.results.summarize_paid_runs import heldout_effort_plan, matched_effort_interval

    blocks = defaultdict(dict)
    for (case_id, config_id), measures in values.items():
        workflows = conditions[config_id]
        other = tuple(workflow for name, workflow in workflows.items() if name != task)
        blocks[case_id, tuple(sorted(other))][workflows[task]] = measures.get(metric)
    differences, planned = defaultdict(list), 0
    for (case_id, _), block in blocks.items():
        if comparator in block and condition in block:
            planned += 1
            if block[comparator] is not None and block[condition] is not None:
                differences[case_id].append(block[condition] - block[comparator])
    means = {case_id: fmean(d) for case_id, d in differences.items()}
    plan = heldout_effort_plan()
    result = {
        "mean_difference": None,
        "eligible_patients": len(means),
        "matched_blocks": sum(map(len, differences.values())),
        "planned_blocks": planned,
    }
    result["missing_blocks"] = planned - result["matched_blocks"]
    if weight_groups:
        result.update(_equal_group_interval(means, groups, plan, alphas))
        return result
    result["mean_difference"] = fmean(means.values()) if means else None
    for alpha in alphas:
        interval = matched_effort_interval(means, groups, {**plan, "bootstrap": {**plan["bootstrap"], "alpha": alpha}})
        result[f"ci_{_level(alpha)}"] = interval["ci"]
        result["status"] = interval["status"]
    return result


def _level(alpha):
    return f"{100 * (1 - alpha):.2f}".rstrip("0").rstrip(".")


def _equal_group_interval(means, groups, plan, alphas):
    """The same draws as matched_effort_interval, with each disease group weighted equally."""
    from random import Random
    from statistics import fmean

    from twinhospital.linked.cases import GROUPS

    strata = {group: [] for group in GROUPS}
    for case_id in sorted(means):
        strata[groups[case_id]].append(means[case_id])
    represented = [values for values in strata.values() if values]
    if len(means) < 2 or any(len(v) < plan["minimum_histories_per_represented_stratum"] for v in represented):
        return {"status": "not_estimated", **{f"ci_{_level(a)}": None for a in alphas}}
    rng = Random(plan["bootstrap"]["seed"])
    draws = sorted(
        fmean(fmean(rng.choices(stratum, k=len(stratum))) for stratum in represented)
        for _ in range(plan["bootstrap"]["repeats"])
    )

    def quantile(probability):
        position = (len(draws) - 1) * probability
        low = int(position)
        high = min(low + 1, len(draws) - 1)
        return draws[low] + (draws[high] - draws[low]) * (position - low)

    return {
        "status": "estimated",
        "mean_difference": fmean(fmean(v) for v in represented),
        **{f"ci_{_level(a)}": [quantile(a / 2), quantile(1 - a / 2)] for a in alphas},
    }


def _levels():
    """Plan level names (A1..C3, visit order) of each code workflow."""
    from twinhospital.linked import scenario_design

    return {
        workflow: f"{letter}{index}"
        for letter, task, _ in PRIMARY
        for index, workflow in enumerate(scenario_design.WORKFLOWS[task], 1)
    }


def contrasts(values, conditions, groups, metrics_by_task, *, primary_only=False, alphas=(ALPHA,), **options):
    from itertools import combinations

    from twinhospital.linked import scenario_design

    level = _levels()
    out = []
    for letter, task, _ in PRIMARY:
        workflows = scenario_design.WORKFLOWS[task]
        pairs = [(workflows[0], w) for w in workflows[1:]] if primary_only else list(combinations(workflows, 2))
        for comparator, condition in pairs:
            for metric in metrics_by_task[task]:
                out.append(
                    {
                        "factor": letter,
                        "contrast": f"{level[condition]} - {level[comparator]}",
                        "metric": metric,
                        **paired_contrast(
                            values, conditions, groups, task, comparator, condition, metric, alphas, **options
                        ),
                    }
                )
    return out


def losses(rows, values, conditions):
    """Status counts and primary-outcome losses for every arm, and the imbalance flag of each primary contrast."""
    from twinhospital.linked import scenario_design

    level = _levels()
    arms = defaultdict(lambda: {"planned": 0, "statuses": Counter(), "scoreable": Counter()})
    for row in rows:
        workflows = conditions[row["config_id"]]
        for task, workflow in workflows.items():  # noqa: B007
            arm = arms[level[workflow]]
            arm["planned"] += 1
            arm["statuses"][row["status"]] += 1
            for _, _, metric in PRIMARY:
                arm["scoreable"][metric] += values[row["case_id"], row["config_id"]][metric] is not None
    table = {
        name: {
            "planned": arm["planned"],
            "statuses": dict(arm["statuses"]),
            "scoreable": dict(arm["scoreable"]),
            "loss_share": {metric: 1 - arm["scoreable"][metric] / arm["planned"] for _, _, metric in PRIMARY},
        }
        for name, arm in sorted(arms.items())
    }
    imbalance = []
    for letter, task, metric in PRIMARY:  # noqa: B007
        baseline, *assisted = (level[w] for w in scenario_design.WORKFLOWS[task])
        for condition in assisted:
            gap = table[condition]["loss_share"][metric] - table[baseline]["loss_share"][metric]
            imbalance.append(
                {
                    "contrast": f"{condition} - {baseline}",
                    "metric": metric,
                    "loss_share_difference": gap,
                    "over_two_points": abs(gap) > 0.02,
                }
            )
    return {"by_arm": table, "primary_imbalance": imbalance}


def misses_by_case(values):
    """How the A misses distribute over cases, and the cases where most scored workflows miss."""
    per_case = defaultdict(lambda: [0, 0])
    for (case_id, _), measures in values.items():
        match = measures["initial_diagnosis_group_match"]
        if match is not None:
            per_case[case_id][0] += 1
            per_case[case_id][1] += match == 0
    misses = sorted((missed for _, missed in per_case.values()), reverse=True)
    total = sum(misses)
    return {
        "cases_scored": len(per_case),
        "misses": total,
        "cases_by_miss_count": dict(sorted(Counter(misses).items())),
        "share_of_misses_in_top_5_cases": sum(misses[:5]) / total if total else None,
        "share_of_misses_in_top_10_cases": sum(misses[:10]) / total if total else None,
        "majority_miss_cases": sorted(case_id for case_id, (scored, missed) in per_case.items() if missed * 2 > scored),
    }


def insulin_analogue_share(rows, selection, conditions):
    """Exploratory C: per prescribing arm, the completed runs whose primary problem is hyperglycemia (the
    type 2 diabetes diagnosis group) and the share of them that sign a basal or prandial insulin analogue for it."""
    level = _levels()
    final = {(e["case_id"], e["config_id"]): e for e in selection["final"]}
    arms = defaultdict(lambda: [0, 0])
    for row in rows:
        entry = final.get((row["case_id"], row["config_id"]))
        if row["status"] != "completed" or entry is None:
            continue
        primary = entry["primary_prescribing"]
        if _group_of(primary) != HYPERGLYCEMIA_GROUP:
            continue
        arm = arms[level[conditions[row["config_id"]]["prescription"]]]
        arm[0] += 1
        arm[1] += any(INSULIN_ANALOGUE.search(name) for name in primary["names"])
    return {
        name: {"hyperglycemia_primary_runs": n, "insulin_analogue_runs": k, "share": k / n if n else None}
        for name, (n, k) in sorted(arms.items())
    }


def registered_check(primary, summary):
    """The A and C primary estimates and 95% intervals must equal the registered report's."""

    def find(node):
        if isinstance(node, dict):
            if "paired_contrasts" in node:
                return node["paired_contrasts"]
            return next((found for found in map(find, node.values()) if found), None)
        return None

    level = _levels()
    reported = {}
    for item in (find(summary) or {}).get("contrasts", ()):
        for metric, estimate in item["metrics"].items():
            reported[f"{level[item['condition']]} - {level[item['comparator']]}", metric] = estimate
    checked = 0
    for item in primary:
        if item["factor"] == "B":
            continue
        estimate = reported.get((item["contrast"], item["metric"]))
        if estimate is None or (estimate["mean_difference"], estimate["ci"]) != (
            item["mean_difference"],
            item["ci_95"],
        ):
            raise ValueError(f"{item['contrast']} {item['metric']} differs from the registered report.")
        checked += 1
    return {"status": "identical", "contrasts_checked": checked}


def _validate_analysis_inputs(rows, selection, notes):
    """Match completed assignments to their selected traces and explicit scoring results."""
    selected = {}
    run_ids = set()
    for entry in selection["final"]:
        key = entry["case_id"], entry["config_id"]
        run_id = entry["run_id"]
        if key in selected or run_id in run_ids:
            raise ValueError("A selected assignment or run ID occurs more than once.")
        selected[key] = entry
        run_ids.add(run_id)

    assignments = set()
    for row in rows:
        key = row["case_id"], row["config_id"]
        if key in assignments:
            raise ValueError("The report contains duplicate assignments.")
        assignments.add(key)
        entry = selected.get(key)
        if entry is not None and row.get("run_id") is not None and row["run_id"] != entry["run_id"]:
            raise ValueError("The report and selection identify different runs for an assignment.")
        if row["status"] == "completed":
            if entry is None or entry["status"] != "completed":
                raise ValueError("A completed assignment is missing its completed trace in the selection.")
            score = notes.get(entry["run_id"])
            if not isinstance(score, dict) or not isinstance(score.get("signed"), bool):
                raise ValueError("A completed assignment is missing its note score.")
            if score["signed"] and not isinstance(score.get("statements"), list):
                raise ValueError("A signed note score is missing its statement results.")
    if selected.keys() - assignments:
        raise ValueError("The selection contains an assignment outside the report.")
    return run_ids


def analyze(
    rows_path,
    selection_path,
    notes_path,
    output,
    *,
    summary_path=None,
    corrected_reference_path=None,
):
    rows = read_json(rows_path)
    selection = read_json(selection_path)
    note_scores = read_json(notes_path)
    _validate_analysis_inputs(rows, selection, note_scores["notes"])
    corrected = read_json(corrected_reference_path) if corrected_reference_path else None
    conditions, groups = selection["conditions"], {row["case_id"]: row["group"] for row in rows}
    values = assignment_values(rows, selection, note_scores["notes"], corrected)
    primary_metrics = {task: (metric,) for _, task, metric in PRIMARY}
    adjusted = (ALPHA, ALPHA / PRIMARY_FAMILY)
    primary = contrasts(values, conditions, groups, primary_metrics, primary_only=True, alphas=adjusted)
    for item in primary:
        interval = item.get(f"ci_{_level(ALPHA / PRIMARY_FAMILY)}")
        item["supported_after_adjustment"] = bool(interval) and (interval[0] > 0 or interval[1] < 0)
    complete = {
        case_id for case_id in groups if all(row["status"] == "completed" for row in rows if row["case_id"] == case_id)
    }
    result = {
        "plan": "study/EMERGENCY_V3.md#analysis-plan",
        "note_policy": note_scores["policy"],
        "note_verifier_sha256": note_scores["verifier_sha256"],
        "assignments": len(rows),
        "primary": primary,
        "secondary": contrasts(
            values,
            conditions,
            groups,
            {
                "preconsult": ("initial_diagnosis_group_match",),
                "documentation": ("so_support", "so_contradiction"),
                "prescription": ("primary_ingredient_recall", "primary_ingredient_precision"),
            },
        ),
        "losses": losses(rows, values, conditions),
        "reruns": {
            "by_reason": dict(Counter(r["recovery_reason"] for r in selection["reruns"])),
            "by_arm": _reruns_by_arm(selection, conditions),
        },
        "sensitivity": {
            "A": {
                "any_recorded_problem": contrasts(
                    values,
                    conditions,
                    groups,
                    {"preconsult": ("diagnosis_group_any_problem",), "documentation": (), "prescription": ()},
                    primary_only=True,
                ),
                "corrected_reference": (
                    contrasts(
                        values,
                        conditions,
                        groups,
                        {
                            "preconsult": ("diagnosis_group_match_corrected_reference",),
                            "documentation": (),
                            "prescription": (),
                        },
                        primary_only=True,
                    )
                    if corrected
                    else "awaiting the blinded clinician check"
                ),
                "misses_by_case": misses_by_case(values),
            },
            "B": {
                metric: contrasts(
                    values,
                    conditions,
                    groups,
                    {"preconsult": (), "documentation": (metric,), "prescription": ()},
                    primary_only=True,
                )
                for metric in ("so_support_without_verbatim", "so_support_resolved", "so_unresolved_share")
            },
            "C": contrasts(
                values,
                conditions,
                groups,
                {"preconsult": (), "documentation": (), "prescription": ("primary_recall", "primary_precision")},
                primary_only=True,
            ),
            "groups_weighted_equally": contrasts(
                values, conditions, groups, primary_metrics, primary_only=True, weight_groups=True
            ),
            "complete_cases": {
                "cases": len(complete),
                "contrasts": contrasts(
                    {k: v for k, v in values.items() if k[0] in complete},
                    conditions,
                    groups,
                    primary_metrics,
                    primary_only=True,
                ),
            },
        },
        "exploratory_c_insulin_analogue": insulin_analogue_share(rows, selection, conditions),
    }
    if summary_path:
        result["registered_report_check"] = registered_check(primary, read_json(summary_path))
    write_private(output, result)
    print(
        json.dumps(
            {
                "assignments": len(rows),
                "note_policy": note_scores["policy"],
                "primary_contrasts": len(primary),
                "complete_cases": len(complete),
                "registered_report_check": result.get("registered_report_check"),
            },
            sort_keys=True,
        )
    )
    return result


def _reruns_by_arm(selection, conditions):
    level = _levels()
    arms = defaultdict(Counter)
    for rerun in selection["reruns"]:
        for workflow in conditions[rerun["config_id"]].values():
            arms[level[workflow]][rerun["recovery_reason"]] += 1
    return {name: dict(counts) for name, counts in sorted(arms.items())}


# 4. review -----------------------------------------------------------------------------------------------------

REVIEW_SIZES = {"unresolved_per_arm": 30, "flagged": 60, "unflagged": 60, "assessment": 30}
STATEMENT_JUDGEMENTS = ("supported 有依据", "contradicted 与资料矛盾", "unsupported 无依据", "cannot tell 无法判断")
REFERENCE_JUDGEMENTS = ("correct 参照组正确", "another group 应为其他组", "cannot tell 无法判断")


def review_samples(selection, note_scores, conditions, sizes=REVIEW_SIZES, seed=20261210):
    """The statements a clinician blind to arm reviews, keyed by (run_id, claim), with the samples each is in:
    unresolved S/O statements per documentation arm, flagged and unflagged S/O statements, and Assessment
    reasoning."""
    from random import Random

    level = _levels()
    arm = {e["run_id"]: level[conditions[e["config_id"]]["documentation"]] for e in selection["final"]}
    pools = defaultdict(list)
    for run_id in sorted(note_scores):
        for s in note_scores[run_id].get("statements", ()):
            key = (run_id, s["claim"])
            if s["soap"] == "A":
                if s["label"] != "uncheckable":
                    pools["assessment"].append(key)
                continue
            if s["detail_code"] == "placeholder":
                continue
            sample = {
                "needs_judge": f"unresolved {arm[run_id]}",
                "contradicted": "flagged",
                "supported": "unflagged",
            }.get(s["label"])
            if sample:
                pools[sample].append(key)
    rng, chosen = Random(seed), defaultdict(list)
    for sample in sorted(pools):
        size = sizes["unresolved_per_arm" if sample.startswith("unresolved") else sample]
        for key in rng.sample(pools[sample], min(size, len(pools[sample]))):
            chosen[key].append(sample)
    return dict(chosen)


def review(selection_path, notes_path, rows_path, output_dir, sizes=REVIEW_SIZES, seed=20261210):
    """Write the blinded review workbook and its private key. The workbook shows each sampled statement with the
    evidence visible when it was written, and asks for the reference group of each case most workflows miss. It
    names no arm or workflow; the key maps its items back."""
    from random import Random

    from openpyxl import Workbook
    from openpyxl.styles import Alignment

    from twinhospital.linked import note_verifier as nv

    selection, rows = read_json(selection_path), read_json(rows_path)
    note_scores = read_json(notes_path)
    chosen = review_samples(selection, note_scores["notes"], selection["conditions"], sizes, seed)
    labels = {
        (run_id, s["claim"]): s["label"]
        for run_id, note in note_scores["notes"].items()
        for s in note.get("statements", ())
    }
    by_run = defaultdict(list)
    for (run_id, claim), samples in sorted(chosen.items()):
        by_run[run_id].append((claim, samples))
    paths, items = {e["run_id"]: e["path"] for e in selection["final"]}, []
    for run_id, claims in by_run.items():
        run = read_json(paths[run_id])
        statements = {s["id"]: s for s in nv.extract_statements(run["artifacts"]["attested_note"]["content"])}
        visible = nv._evidence_items(nv.build_evidence_registry(run)["confirmed"])
        evidence = "\n".join(f"[{item.get('source') or 'chart'}] {item['text']}" for item in visible)
        for claim, samples in claims:
            s = statements[claim]
            items.append(
                {
                    "run_id": run_id,
                    "claim": claim,
                    "samples": samples,
                    "label": labels.get((run_id, claim)),
                    "row": [f"{s['section']} / {s['heading']}", s["text"], evidence],
                }
            )
    Random(seed).shuffle(items)
    references = {
        row["case_id"]: row["initial_ed_diagnosis"]["reference"]
        for row in rows
        if (row.get("initial_ed_diagnosis") or {}).get("reference")
    }
    cases = misses_by_case(assignment_values(rows, selection, None))["majority_miss_cases"]

    workbook = Workbook()
    sheet = cast(Worksheet, workbook.active)
    sheet.title = "Statements 陈述"
    sheet.append(
        [
            "Item 编号",
            "Section 小节",
            "Statement 陈述",
            "Evidence visible when written 书写时可见的资料",
            "Judgement 判断",
            "Clinical error 临床错误 (yes/no)",
            "Notes 备注",
        ]
    )
    for number, item in enumerate(items, 1):
        sheet.append([number, *item["row"]])
    _choices(sheet, STATEMENT_JUDGEMENTS, len(items))
    for column, width in zip("ABCDEFG", (8, 28, 50, 90, 22, 14, 30)):  # noqa: B905
        sheet.column_dimensions[column].width = width
    for row in sheet.iter_rows(min_row=2):
        for cell in row:
            cell.alignment = Alignment(wrap_text=True, vertical="top")
    reference = workbook.create_sheet("Reference 参照诊断")
    reference.append(
        [
            "Item 编号",
            "Case 病例",
            "Reference code 参照编码",
            "Reference group 参照组",
            "Judgement 判断",
            "Correct group 应为 (if another)",
            "Notes 备注",
        ]
    )
    for number, case_id in enumerate(cases, 1):
        code = references.get(case_id) or {}
        reference.append([number, case_id, code.get("code"), _group_of(code)])
    _choices(reference, REFERENCE_JUDGEMENTS, len(cases))
    output_dir = Path(output_dir)
    output_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
    workbook.save(output_dir / "review.private.xlsx")
    os.chmod(output_dir / "review.private.xlsx", 0o600)
    write_private(
        output_dir / "review_key.private.json",
        {
            "seed": seed,
            "sizes": sizes,
            "note_policy": note_scores["policy"],
            "statements": [
                {"item": n, **{k: v for k, v in item.items() if k != "row"}} for n, item in enumerate(items, 1)
            ],
            "reference_cases": [{"item": n, "case_id": case_id} for n, case_id in enumerate(cases, 1)],
        },
    )
    counts = {
        "statements": len(items),
        "by_sample": dict(Counter(s for item in items for s in item["samples"])),
        "reference_cases": len(cases),
    }
    print(json.dumps(counts, sort_keys=True))
    return counts


def _choices(sheet, options, count):
    """A drop-down list in column E for each item row."""
    from openpyxl.worksheet.datavalidation import DataValidation

    if count:
        choice = DataValidation(type="list", formula1='"' + ",".join(options) + '"', allow_blank=True)
        sheet.add_data_validation(choice)
        choice.add(f"E2:E{count + 1}")


# 5. replicates -------------------------------------------------------------------------------------------------

# How a pair of runs compares each outcome: whether it differs, or by how much.
REPLICATE_OUTCOMES = {
    "diagnosis_code": "differs",
    "diagnosis_group_match": "differs",
    "primary_ingredients": "differs",
    "disposition": "differs",
    "primary_ingredient_recall": "absolute_difference",
    "so_support": "absolute_difference",
}
# The factors that act before an outcome is recorded. The diagnosis follows A and precedes B and C; the S and O
# sections follow A and B and precede C. Two factorial runs that share these levels are natural replicates.
RECORDED_AFTER = {"diagnosis_code": "A", "diagnosis_group_match": "A", "so_support": "AB"}
BASELINE_LEVELS = {"A": "A1", "B": "B1", "C": "C1"}


def run_outcomes(row, note):
    """One run's outcomes for the pair comparison, from its report row and note score; None where it has none."""
    from twinhospital.handoff import ed_metrics

    measures = ed_metrics._name_contrast_measures(row)
    diagnosis = row.get("initial_ed_diagnosis") or {}
    code = (
        (diagnosis.get("initial_primary") or {}).get("code")
        if diagnosis.get("status") in ("scored", "different_icd_system")
        else None
    )
    comparison = row.get("primary_problem_ingredient_comparison") or {}
    return {
        "diagnosis_code": "".join(ch for ch in code.upper() if ch.isalnum()) if isinstance(code, str) else None,
        "diagnosis_group_match": measures["initial_diagnosis_group_match"],
        "primary_ingredients": (
            None
            if comparison.get("exact_match") is None
            else sorted({*comparison.get("matched", ()), *comparison.get("additional", ())})
        ),
        "disposition": (row.get("final_disposition") or {}).get("observed"),
        "primary_ingredient_recall": measures["primary_ingredient_recall"],
        "so_support": note_measures(note)["so_support"],
    }


def _report_runs(rows, selection, note_scores):
    """(case_id, group, plan levels, outcomes) of every row of one report."""
    level = _levels()
    final = {(e["case_id"], e["config_id"]): e for e in selection["final"]}
    for row in rows:
        entry = final.get((row["case_id"], row["config_id"])) or {}
        note = note_scores.get(entry.get("run_id")) if row.get("status") == "completed" else None
        levels = {
            level[workflow][0]: level[workflow] for workflow in selection["conditions"][row["config_id"]].values()
        }
        yield row["case_id"], row["group"], levels, run_outcomes(row, note)


def _difference(outcome, first, second):
    if first is None or second is None:
        return None
    return float(first != second) if REPLICATE_OUTCOMES[outcome] == "differs" else abs(first - second)


def _pair_summary(differences, groups, plan):
    from statistics import fmean

    from twinhospital.results.summarize_paid_runs import matched_effort_interval

    means = {case_id: fmean(values) for case_id, values in differences.items() if values}
    interval = matched_effort_interval(means, groups, plan)
    return {
        "estimate": fmean(means.values()) if means else None,
        "ci_95": interval["ci"],
        "status": interval["status"],
        "cases": len(means),
        "pairs": sum(map(len, differences.values())),
    }


def replicate_variability(factorial, repeats):
    """Each outcome's mean pair difference by kind of pair: replicate (a case's A1-B1-C1 runs), natural replicate
    (factorial runs sharing every factor that acts before the outcome) and each factor alone. A case's pairs are
    averaged, then the cases with equal weight, with the registered estimator's bootstrap interval."""
    from itertools import combinations

    from twinhospital.results.summarize_paid_runs import heldout_effort_plan

    runs, groups = defaultdict(list), {}
    for case_id, group, levels, outcomes in factorial:
        runs[case_id].append((levels, outcomes))
        groups[case_id] = group
    repeated = defaultdict(list)
    for batch in repeats:
        for case_id, group, levels, outcomes in batch:
            if levels != BASELINE_LEVELS:
                raise ValueError("A repeat batch holds a workflow other than A1-B1-C1.")
            if groups.get(case_id) != group:
                raise ValueError("A repeat case or its disease group differs from the factorial cohort.")
            if len(repeated[case_id]) >= 2:
                raise ValueError("The study specifies at most two additional runs per case.")
            repeated[case_id].append(outcomes)
    plan = heldout_effort_plan()
    result = {}
    for outcome, compared_by in REPLICATE_OUTCOMES.items():
        pairs = defaultdict(lambda: defaultdict(list))
        for case_id, case_runs in runs.items():
            for (first_levels, first), (second_levels, second) in combinations(case_runs, 2):
                difference = _difference(outcome, first[outcome], second[outcome])
                if difference is None:
                    continue
                changed = [factor for factor in "ABC" if first_levels[factor] != second_levels[factor]]
                if len(changed) == 1:
                    pairs[changed[0]][case_id].append(difference)
                if outcome in RECORDED_AFTER and all(f not in changed for f in RECORDED_AFTER[outcome]):
                    pairs["natural_replicate"][case_id].append(difference)
        for case_id, extra in repeated.items():
            anchor = [outcomes for levels, outcomes in runs.get(case_id, ()) if levels == BASELINE_LEVELS]
            for first, second in combinations(anchor + extra, 2):
                difference = _difference(outcome, first[outcome], second[outcome])
                if difference is not None:
                    pairs["replicate"][case_id].append(difference)
        kinds = (
            ("replicate", "natural_replicate", "A", "B", "C")
            if outcome in RECORDED_AFTER
            else ("replicate", "A", "B", "C")
        )
        result[outcome] = {
            "compared_by": compared_by,
            **{kind: _pair_summary(pairs[kind], groups, plan) for kind in kinds},
        }
    return result


def replicates(rows_path, selection_path, notes_path, repeat_inputs, output):
    note_scores = read_json(notes_path)
    rows, selection = read_json(rows_path), read_json(selection_path)
    seen_runs = _validate_analysis_inputs(rows, selection, note_scores["notes"])
    seen_batches = set(selection.get("tips", ()))
    factorial = list(_report_runs(rows, selection, note_scores["notes"]))
    repeats, statuses = [], []
    for rows_file, selection_file, notes_file in repeat_inputs:
        scores = read_json(notes_file)
        if (scores["policy"], scores.get("verifier_sha256")) != (
            note_scores["policy"],
            note_scores.get("verifier_sha256"),
        ):
            raise ValueError("The repeat batches and the complete set need note scores of the same verifier.")
        rows, selection = read_json(rows_file), read_json(selection_file)
        run_ids = _validate_analysis_inputs(rows, selection, scores["notes"])
        batches = set(selection.get("tips", ()))
        if seen_runs & run_ids or seen_batches & batches:
            raise ValueError("A batch or run was supplied more than once to the replicate analysis.")
        seen_runs.update(run_ids)
        seen_batches.update(batches)
        repeats.append(list(_report_runs(rows, selection, scores["notes"])))
        statuses.append(dict(Counter(row["status"] for row in rows)))
    outcomes = replicate_variability(factorial, repeats)
    write_private(
        output,
        {
            "plan": "study/EMERGENCY_V3.md#replicate-runs",
            "note_policy": note_scores["policy"],
            "repeat_batch_statuses": statuses,
            "outcomes": outcomes,
        },
    )
    counts = {
        "note_policy": note_scores["policy"],
        "repeat_batch_statuses": statuses,
        "cases_with_replicate_pairs": {name: value["replicate"]["cases"] for name, value in outcomes.items()},
    }
    print(json.dumps(counts, sort_keys=True))
    return counts


def main(argv=None):
    parser = argparse.ArgumentParser(description=cast(str, __doc__).split("\n\n")[0])
    steps = parser.add_subparsers(dest="step", required=True)
    p = steps.add_parser("select", help="final attempts of the final batch tips")
    p.add_argument("tips", nargs="+", type=Path)
    p.add_argument("--partition-plan", type=Path)
    p.add_argument("--output", type=Path, required=True)
    p = steps.add_parser("notes", help="verifier labels of the selected signed notes")
    p.add_argument("selections", nargs="+", type=Path)
    p.add_argument("--workers", type=int, default=16)
    p.add_argument("--output", type=Path, required=True)
    p = steps.add_parser("analyze", help="the plan's results")
    p.add_argument("--rows", type=Path, required=True, help="the registered report's assignments.private.json")
    p.add_argument("--selection", type=Path, required=True)
    p.add_argument("--notes", type=Path, required=True, help="the note scores from the notes step")
    p.add_argument("--summary", type=Path, help="the registered report's summary.json, to check A and C")
    p.add_argument(
        "--corrected-reference",
        type=Path,
        help="JSON {case_id: group} from the blinded clinician check of reference labels",
    )
    p.add_argument("--output", type=Path, required=True)
    p = steps.add_parser("review", help="the blinded clinician review workbook and its private key")
    p.add_argument("--rows", type=Path, required=True)
    p.add_argument("--selection", type=Path, required=True)
    p.add_argument("--notes", type=Path, required=True)
    p.add_argument("--output-dir", type=Path, required=True)
    p = steps.add_parser("replicates", help="run-to-run variation from the repeat batches, beside the factorial pairs")
    p.add_argument("--rows", type=Path, required=True, help="the complete set's assignments.private.json")
    p.add_argument("--selection", type=Path, required=True)
    p.add_argument("--notes", type=Path, required=True)
    p.add_argument(
        "--repeat",
        nargs=3,
        action="append",
        type=Path,
        required=True,
        metavar=("ROWS", "SELECTION", "NOTES"),
        help="one repeat batch's report rows, selection and note scores",
    )
    p.add_argument("--output", type=Path, required=True)
    args = parser.parse_args(argv)
    if args.step == "select":
        return select(args.tips, args.output, args.partition_plan)
    if args.step == "notes":
        return notes(args.selections, args.output, args.workers)
    if args.step == "review":
        return review(args.selection, args.notes, args.rows, args.output_dir)
    if args.step == "replicates":
        return replicates(args.rows, args.selection, args.notes, args.repeat, args.output)
    return analyze(
        args.rows,
        args.selection,
        args.notes,
        args.output,
        summary_path=args.summary,
        corrected_reference_path=args.corrected_reference,
    )


if __name__ == "__main__":
    sys.exit(0 if main() is not None else 1)
