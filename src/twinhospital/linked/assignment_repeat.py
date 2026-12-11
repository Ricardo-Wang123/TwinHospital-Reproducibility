"""Freeze and audit an explicitly selected repetition of prior assignments."""

import json
import re
from collections import Counter
from copy import deepcopy
from hashlib import sha256

from twinhospital.linked.contracts import linked_config_id
from twinhospital.linked.linked_acceptance import ASSIGNMENT_SCHEDULE_POLICY

VERSION = "linked_fixed_assignment_repeat_v1"
PLAN_VERSION = "twinhospital.same-assignment-rerun/1"


def freeze(design, plan, cases, profiles, *, plan_sha256):
    from twinhospital.linked.batch_recovery import PLAN_VERSION as RECOVERY_PLAN_VERSION
    from twinhospital.linked.batch_recovery import REASONS as RECOVERY_REASONS

    recovery = plan.get("version") == RECOVERY_PLAN_VERSION
    if plan.get("version") not in {PLAN_VERSION, RECOVERY_PLAN_VERSION} or not re.fullmatch(
        "[a-f0-9]{64}", plan_sha256
    ):
        raise ValueError("A versioned assignment plan and its file hash are required")
    refs = {row["case_id"]: row for row in cases}
    rows = plan.get("assignments")
    if (
        not isinstance(rows, list)
        or not rows
        or len(rows) != plan.get("planned_assignments")
        or plan.get("source_case_count") != len(cases)
    ):
        raise ValueError("Assignment plan counts differ from the selected inputs")
    pairs = set()
    for row in rows:
        pair = (row["case_id"], row["profile"])
        if pair in pairs or pair[0] not in refs or pair[1] not in profiles:
            raise ValueError("Unknown or duplicate assignment")
        if (
            row.get("group") != refs[pair[0]]["group"]
            or row.get("config_id") != linked_config_id(profiles[pair[1]])
            or not (
                row.get("recovery_reason") in RECOVERY_REASONS
                if recovery
                else re.fullmatch("[a-f0-9]{64}", row.get("source_trace_sha256", ""))
            )
        ):
            raise ValueError("Assignment identity or historical attribution differs")
        pairs.add(pair)
    selected = {case for case, _ in pairs}
    if "selected_case_count" in plan:
        if type(plan["selected_case_count"]) is not int or len(selected) != plan["selected_case_count"]:
            raise ValueError("Selected source case count differs from the assignment plan")
    elif selected != set(refs):
        raise ValueError("Every selected source case must occur in the plan")
    result = deepcopy(design)
    result.pop("target_per_disease_and_condition", None)
    result.update(
        version=VERSION,
        schedule_policy=ASSIGNMENT_SCHEDULE_POLICY,
        planned_unique_encounters=len(rows),
        first_baseline_regressions=[],
        initial_admission_assignments=min(2, len(rows)),
        max_attempts_per_unit=1,
        source_patients_by_group=dict(Counter(row["group"] for row in cases)),
        assignment_plan_sha256=plan_sha256,
        assignment_plan=deepcopy(plan),
        selection_scope=(
            "unfinished_assignments_of_an_interrupted_batch"
            if recovery
            else "exact_frozen_assignments_not_an_additional_complete_factorial"
        ),
    )
    return result


def from_file(design, path, cases, profiles):
    raw = path.read_bytes()
    return freeze(design, json.loads(raw), cases, profiles, plan_sha256=sha256(raw).hexdigest())


def units(cases, design):
    refs = {row["case_id"]: row for row in cases}
    for row in design["assignment_plan"]["assignments"]:
        yield refs[row["case_id"]], row["profile"]


def verified_rows(specification, cases, scenario_design):
    from twinhospital.linked.linked_acceptance import linked_profiles

    design = specification["linked_acceptance"]
    available, _ = linked_profiles(
        specification["models"]["tool_models"], factorial=True, scenario_design=scenario_design
    )
    validated = freeze(
        design, design["assignment_plan"], cases, available, plan_sha256=design["assignment_plan_sha256"]
    )
    profiles = {p["label"]: p for p in design["profiles"]}
    rows = validated["assignment_plan"]["assignments"]
    for label in {r["profile"] for r in rows}:
        conditions = available[label]
        profile = profiles.get(label, {})
        if profile.get("config_id") != linked_config_id(conditions) or profile.get("conditions") != {
            task: value.to_dict() for task, value in conditions.items()
        }:
            raise ValueError("Frozen plan differs from the archived clinical conditions")
    return rows


def summarize(design, rows):
    expected = Counter((row["group"], row["profile"]) for row in design["assignment_plan"]["assignments"])
    observed = Counter((row["group"], row["profile"]) for row in rows)
    paid = Counter((row["group"], row["profile"]) for row in rows if row.get("verified_paid") is True)
    expected_pairs = {(row["case_id"], row["profile"]) for row in design["assignment_plan"]["assignments"]}
    observed_pairs = [(row.get("case_id"), row["profile"]) for row in rows]
    cells = [
        {"group": group, "profile": profile, "planned_patients": count, "verified_paid_patients": paid[group, profile]}
        for (group, profile), count in sorted(expected.items())
    ]
    return {
        "passed": observed == expected
        and paid == expected
        and len(observed_pairs) == len(set(observed_pairs))
        and set(observed_pairs) == expected_pairs
        and len({row["study_id"] for row in rows}) == len(rows),
        "planned_unique_encounters": sum(expected.values()),
        "verified_unique_encounters": sum(paid.values()),
        "cells": [],
        "profile_cells": cells,
        "counts_as_formal_experiment": design.get("counts_as_formal_experiment") is True,
        "assignment_plan_sha256": design["assignment_plan_sha256"],
    }
