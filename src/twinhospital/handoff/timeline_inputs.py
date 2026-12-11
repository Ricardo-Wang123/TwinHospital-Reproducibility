"""Compatibility entry points for the final assignment records of ED recovery chains."""

from __future__ import annotations

from collections.abc import Iterable, Iterator
from pathlib import Path
from typing import TYPE_CHECKING

from twinhospital.linked.attempt_view import final_records, selected_traces
from twinhospital.linked.records import RunRecord

if TYPE_CHECKING:
    from twinhospital.linked.native_partition import NativePartitionPlan


def _final_records(tip: Path) -> tuple[dict, dict]:
    return final_records(tip)


def final_runs(
    tips: Iterable[Path], coverage: dict[str, int], partition_plan: NativePartitionPlan | None = None
) -> Iterator[RunRecord]:
    """Yield each selected trace once. A failed final assignment can have no saved trace."""
    return (run for _, _, run in final_attempts(tips, coverage, partition_plan))


def final_attempts(
    tips: Iterable[Path], coverage: dict[str, int], partition_plan: NativePartitionPlan | None = None
) -> Iterator[tuple[dict, Path, RunRecord]]:
    """Yield the final record row, trace path and trace of each selected assignment with a saved trace."""
    yield from selected_traces(tips, coverage, partition_plan)
