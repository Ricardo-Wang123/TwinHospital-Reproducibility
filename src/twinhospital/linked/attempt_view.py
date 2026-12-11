"""Read the attempt chosen by the batch index and its ordered predecessors."""

from __future__ import annotations

import json
from collections.abc import Iterable, Iterator
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, Any

from twinhospital.linked.records import RunRecord

if TYPE_CHECKING:
    from twinhospital.linked.native_partition import NativePartitionPlan

Record = dict[str, Any]
Assignment = tuple[str, str]


@dataclass(frozen=True)
class IndexedAttempt:
    case_id: str
    profile: str
    batch: Path
    lineage_position: int
    record: Record

    @property
    def trace_path(self) -> Path | None:
        file = self.record.get("result_path")
        return (self.batch / file).resolve() if file else None


@dataclass(frozen=True)
class AssignmentAttempts:
    latest: IndexedAttempt
    prior: tuple[IndexedAttempt, ...]


def batch_assignments(
    batch: Path, summary: Record, position: int = 0, *, include_prior: bool = True, allow_missing_index: bool = False
) -> Iterator[AssignmentAttempts]:
    for case in summary["cases"]:
        cid = case["case_id"]
        prior = (case.get("prior_attempts") or {}) if include_prior else {}
        records = case.get("attempts", {}) if allow_missing_index else case["attempts"]
        for profile, record in records.items():
            identity = cid, profile, batch, position
            yield AssignmentAttempts(
                IndexedAttempt(*identity, record),
                tuple(IndexedAttempt(*identity, old) for old in prior.get(profile, ())),
            )


def histories(batches: Iterable[tuple[Path, Record]]) -> dict[Assignment, AssignmentAttempts]:
    merged = {}
    for position, (batch, summary) in enumerate(batches):
        for attempts in batch_assignments(batch, summary, position):
            latest = attempts.latest
            key = latest.case_id, latest.profile
            previous = merged.get(key)
            prior = (*previous.prior, previous.latest, *attempts.prior) if previous else attempts.prior
            merged[key] = AssignmentAttempts(latest, prior)
    return merged


def _selected_rows(tip: Path) -> tuple[Record, dict[Assignment, Record]]:
    from twinhospital.linked import batch_recovery

    merged = {}
    for position, batch in enumerate(batch_recovery.lineage(tip)):
        spec = json.loads((batch / "specification.json").read_bytes())
        summary = json.loads((batch / "batch_summary.json").read_bytes())
        if spec.get("mode") != "linked-acceptance" or not spec.get("medication_names_only"):
            raise ValueError("Expected a closed ED medication-name comparison batch.")
        observation = summary.get("native_observation")
        if observation is not None and observation.get("status") != "closed":
            raise ValueError("The batch still has unresolved hospital writes.")
        planned = set(batch_recovery.planned_pairs(spec))
        profiles = {p["label"]: p for p in spec["linked_acceptance"]["profiles"]}
        frozen = {case["case_id"]: case for case in spec["cases"]}
        if batch == tip:
            priors = batch_recovery.technical_attempts_before(spec)
            recovery = (spec.get("execution_policy") or {}).get("technical_attempt_recovery") or {}
            retry_limit = recovery.get("maximum_fresh_retries_per_assignment", 0)
        rows = {}
        for attempts in batch_assignments(batch, summary, position, include_prior=False):
            item = attempts.latest
            cid, label, record = item.case_id, item.profile, item.record
            key = (cid, label)
            if key not in planned or record.get("config_id") != profiles[label]["config_id"]:
                raise ValueError("An indexed attempt differs from the frozen assignment.")
            planned.remove(key)
            # The lineage contains the tip, which supplies these counters and its specification.
            if batch == tip and batch_recovery.recovery_reason(record, retry_limit, priors.get(key, 0)):  # pyright: ignore[reportPossiblyUnboundVariable]
                raise ValueError("The supplied batch still has assignments to recover.")
            rows[cid, record["config_id"]] = {
                "status": record["status"],
                "record": record,
                "batch": batch,
                "profile": label,
                "input_hash": frozen[cid]["runtime_input_hash"],
                "design": spec["scenario_design"],
                "prescribing_diagnosis": spec.get("prescribing_diagnosis"),
                "conditions": profiles[label]["conditions"],
                "_indexed": item,
            }
        if planned:
            raise ValueError("The batch summary omits frozen assignments.")
        if batch_recovery.is_recovery(spec):
            plan = spec["linked_acceptance"]["assignment_plan"]
            batch_recovery.require_same_setup(batch_recovery.source_specification(plan), spec)
            merged = batch_recovery.merge_rows(merged, rows, plan, spec["batch"])
        else:
            merged = rows
    # The lineage contains the tip, which supplies these counters and its specification.
    return spec, merged  # pyright: ignore[reportPossiblyUnboundVariable]


def legacy_row(row: Record) -> Record:
    return {key: value for key, value in row.items() if key != "_indexed"}


def final_records(tip: Path) -> tuple[Record, dict[Assignment, Record]]:
    spec, rows = _selected_rows(tip)
    return spec, {key: legacy_row(row) for key, row in rows.items()}


@dataclass(frozen=True)
class SelectedAssignment:
    attempt: IndexedAttempt
    row: Record


def selected_assignments(
    tips: Iterable[Path], partition_plan: NativePartitionPlan | None = None
) -> Iterator[SelectedAssignment]:
    """Final indexed attempts in analysis order, including assignments without traces."""
    from twinhospital.handoff.medication_name_results import require_same_comparison

    first, cases = None, set()
    partitions = []
    for tip in tips:
        spec, rows = _selected_rows(Path(tip).resolve())
        if first is None:
            first = spec
        require_same_comparison(first, spec, partition_plan)
        if partition_plan is not None:
            partitions.append(spec["native_partition"]["part"])
        part_cases = {cid for cid, _ in rows}
        if cases & part_cases:
            raise ValueError("A case appears in more than one supplied batch lineage.")
        cases.update(part_cases)
        for row in rows.values():
            yield SelectedAssignment(row["_indexed"], legacy_row(row))
    if partition_plan is not None:
        partition_plan.require_complete(partitions)


def selected_traces(
    tips: Iterable[Path], coverage: dict[str, int], partition_plan: NativePartitionPlan | None = None
) -> Iterator[tuple[Record, Path, RunRecord]]:
    from twinhospital.linked.linked_acceptance import attempt_label

    for selected in selected_assignments(tips, partition_plan):
        item, row = selected.attempt, selected.row
        cid, config = item.case_id, row["record"]["config_id"]
        coverage["final_assignments"] += 1
        record, batch = row["record"], row["batch"]
        if record.get("invalidated"):
            raise ValueError("A selected final result was invalidated.")
        path = item.trace_path
        if path is None:
            if record["status"] == "completed":
                raise ValueError("A completed assignment lacks its saved trace.")
            coverage["without_trace"] += 1
            continue
        if not path.is_relative_to((batch / cid).resolve()):
            raise ValueError("The indexed trace falls outside its case directory.")
        number = record.get("attempt_number", 1)
        if type(number) is not int or number < 1:
            raise ValueError("Invalid attempt number in the final record.")
        expected = {
            "case_id": cid,
            "config_id": config,
            "input_hash": row["input_hash"],
            "run_id": f"{batch.name}:{cid}:{attempt_label(row['profile'], number)}",
            "status": record["status"],
            "scenario_design": row["design"],
            "prescribing_diagnosis": row["prescribing_diagnosis"],
            "conditions": row["conditions"],
        }
        run: RunRecord = json.loads(path.read_bytes())
        if any(run.get(k) != value for k, value in expected.items()):
            raise ValueError("The selected trace differs from its frozen assignment or recorded outcome.")
        coverage["with_trace"] += 1
        yield row, path, run
