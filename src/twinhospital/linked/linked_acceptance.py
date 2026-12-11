"""Frozen ED workflow profiles and encounter scheduling."""

from collections import Counter
from itertools import product

from twinhospital.linked import scenario_design as scenarios
from twinhospital.linked.cases import GROUPS
from twinhospital.linked.contracts import linked_config_id

BASELINE_LABEL = "linked_baseline_anchor"
PATIENTS_PER_GROUP = 10
SUPPORTED_PATIENTS_PER_GROUP = (2, PATIENTS_PER_GROUP, 20)
SCHEDULE_POLICY = "first_two_baseline_regressions_then_remaining_profiles_stop_on_first_failure"
PARALLEL_SCHEDULE_POLICY = "first_two_baseline_regressions_then_parallel_independent_patients"
ASSIGNMENT_SCHEDULE_POLICY = "first_two_baseline_regressions_then_parallel_independent_assignments"
READER_DESIGN_VERSION = "linked_reader_comparison_v1"


def linked_profiles(tool_models, *, factorial=False, scenario_design=scenarios.EMERGENCY_V3):
    if set(tool_models) != {"tool_a"} or not tool_models["tool_a"]:
        raise ValueError("linked acceptance requires the declared single AI tool")
    if scenario_design not in scenarios.DESIGNS:
        raise ValueError("Unsupported scenario design")
    baseline = scenarios.baselines()
    profiles = {BASELINE_LABEL: baseline}
    cell_profiles = {}
    conditions = scenarios.conditions(tool_models)
    for condition in conditions:
        label = BASELINE_LABEL
        if condition != baseline[condition.task]:
            label = "linked__" + condition.config_id.replace(":", "__")
            profiles[label] = {**baseline, condition.task: condition}
        cell_profiles[condition.config_id] = label
    if factorial:
        factors = [[condition for condition in conditions if condition.task == task] for task in baseline]
        for combination in product(*factors):
            changed = [c for c in combination if c != baseline[c.task]]
            if len(changed) > 1:
                label = "linked__" + "__".join(c.config_id.replace(":", "__") for c in changed)
                profiles[label] = {c.task: c for c in combination}
    return profiles, cell_profiles


def freeze_design(
    cases,
    tool_models,
    *,
    patients_per_group=PATIENTS_PER_GROUP,
    workers=1,
    max_attempts=1,
    factorial=True,
    reader=True,
    quick=False,
    scenario_design=scenarios.EMERGENCY_V3,
):
    """Keep the declared distinct source patients in each disease denominator."""
    if not reader or not factorial or max_attempts != 1:
        raise ValueError("ED comparisons require one attempt per crossed assignment")
    counts = Counter(case["group"] for case in cases)
    patients = {case.get("patient_key") for case in cases}
    if (
        not counts
        or set(counts) - set(GROUPS)
        or None in patients
        or "" in patients
        or len(patients) != len(cases)
        or len({case["case_id"] for case in cases}) != len(cases)
    ):
        raise ValueError("The design requires distinct cases and source patients in declared groups")
    profiles, cells = linked_profiles(tool_models, factorial=factorial, scenario_design=scenario_design)
    if quick:
        quick_flows = set(zip(*scenarios.WORKFLOWS.values()))  # noqa: B905
        profiles = {
            label: conditions
            for label, conditions in profiles.items()
            if tuple(conditions[task].workflow for task in ("preconsult", "prescription", "documentation"))
            in quick_flows
        }
        if len(profiles) != len(quick_flows):
            raise ValueError("The selected conditions do not cover the declared quick design")
        cells = {}
    return {
        "version": READER_DESIGN_VERSION,
        "scenario_design": scenario_design,
        "schedule_policy": (
            ASSIGNMENT_SCHEDULE_POLICY
            if factorial and workers > len(cases)
            else PARALLEL_SCHEDULE_POLICY
            if workers > 1
            else SCHEDULE_POLICY
        ),
        "factorial": factorial,
        "first_baseline_regressions": [],
        "planned_patients_by_group": dict(counts),
        "quick": quick,
        "planned_unique_encounters": len(cases) * len(profiles),
        "max_attempts_per_unit": max_attempts,
        "profiles": [
            {
                "label": label,
                "config_id": linked_config_id(conditions),
                "conditions": {task: condition.to_dict() for task, condition in conditions.items()},
            }
            for label, conditions in profiles.items()
        ],
        "task_condition_profiles": cells,
        "counts_as_formal_experiment": False,
    }


def ordered_units(cases, profile_labels, *, rotate=False):
    """Manifest starts with a prior success and the first repair witness."""
    initial = [(case, BASELINE_LABEL) for case in cases[:2]]
    priority = {(case["case_id"], label) for case, label in initial}
    yield from initial
    labels = tuple(profile_labels)
    for number, case in enumerate(cases):
        offset = number * len(labels) // len(cases) if rotate else 0
        for label in labels[offset:] + labels[:offset]:
            if (case["case_id"], label) not in priority:
                yield case, label


def attempt_label(profile, number):
    return profile if number == 1 else f"{profile}__retry_{number}"


def execution_checks(run, profile, models):
    if run.get("scenario_design") not in scenarios.DESIGNS:
        raise ValueError("The encounter belongs to a different workflow design.")
    return scenarios.execution_checks(run, profile, models)


def summarize_gate(design, rows):
    """Every planned source patient stays in the denominator of every cell."""
    if design.get("version") == "linked_fixed_assignment_repeat_v1":
        from twinhospital.linked.assignment_repeat import summarize

        return summarize(design, rows)
    targets = (
        design["planned_patients_by_group"]
        if design["version"] == READER_DESIGN_VERSION
        else {group: design["target_per_disease_and_condition"] for group in GROUPS}
    )
    counts = Counter((row["group"], row["profile"]) for row in rows if row.get("verified_paid") is True)
    cells = [
        {
            "group": group,
            "condition": condition,
            "profile": label,
            "planned_patients": target,
            "verified_paid_patients": counts[group, label],
        }
        for group, target in targets.items()
        for condition, label in design["task_condition_profiles"].items()
    ]
    profile_cells = [
        {
            "group": group,
            "profile": profile["label"],
            "planned_patients": target,
            "verified_paid_patients": counts[group, profile["label"]],
        }
        for group, target in targets.items()
        for profile in design["profiles"]
    ]
    result = {
        "passed": (
            len(rows) == design["planned_unique_encounters"]
            and len({(row["study_id"], row["profile"]) for row in rows}) == len(rows)
            and all(cell["verified_paid_patients"] == cell["planned_patients"] for cell in profile_cells)
        ),
        "planned_unique_encounters": design["planned_unique_encounters"],
        "verified_unique_encounters": sum(row.get("verified_paid") is True for row in rows),
        "cells": cells,
        "counts_as_formal_experiment": design.get("counts_as_formal_experiment") is True,
    }
    if design.get("factorial"):
        result["profile_cells"] = profile_cells
    return result
