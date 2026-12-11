"""Only a prospectively registered native route can participate in a cross-endpoint report."""

import hashlib
from copy import deepcopy

import pytest

from tests.support.partitions import fixture_plan
from twinhospital.handoff.medication_name_results import require_same_comparison
from twinhospital.linked.native_partition import NativePartitionPlan, bind_native_partition


def test_plan_allows_only_frozen_replica_differences(tmp_path, monkeypatch):
    path, (left, right) = fixture_plan(tmp_path)
    plan = NativePartitionPlan(path)
    monkeypatch.setenv("TH_COMPARISON_PLAN", str(path))
    for i, spec in enumerate((left, right), 1):
        monkeypatch.setenv("TH_COMPARISON_PART", f"p{i}")
        bind_native_partition(spec)
        assert spec["native_partition"] == {
            "plan_sha256": hashlib.sha256(path.read_bytes()).hexdigest(),
            "part": f"p{i}",
        }
    with pytest.raises(ValueError, match="share their setup"):
        require_same_comparison(left, right)
    require_same_comparison(left, right, plan)
    plan.require_complete(["p2", "p1"])
    for invalid in (["p1"], ["p1", "p1"], ["p1", "p2", "p3"]):
        with pytest.raises(ValueError, match="exactly one"):
            plan.require_complete(invalid)
    # An actual recovery keeps the original membership and its frozen route.
    require_same_comparison(left, {**right, "batch": "pilot_p2_r3"}, plan)
    for field, value in [
        ("code_hashes", {}),
        ("models", {**right["models"], "role_model": "a different model"}),
        ("generation", {"temperature": 0.5}),
        ("data_policy_hash", "changed"),
        ("data_policy_provenance", []),
        ("cases", left["cases"]),
        ("batch", "pilot_p1_r1"),
        ("native_partition", {"part": "p2", "plan_sha256": "altered"}),
    ]:
        changed = {**right, field: value}
        with pytest.raises(ValueError):
            require_same_comparison(left, changed, plan)
    switched = deepcopy(right)
    switched["models"]["endpoint"] = left["models"]["endpoint"]
    with pytest.raises(ValueError, match="frozen partition route"):
        require_same_comparison(left, switched, plan)
    path.write_bytes(path.read_bytes() + b" ")
    with pytest.raises(ValueError, match="differs from the plan"):
        require_same_comparison(left, right, NativePartitionPlan(path))


def test_partial_environment_is_rejected_before_dispatch(monkeypatch):
    monkeypatch.setenv("TH_COMPARISON_PART", "p1")
    monkeypatch.delenv("TH_COMPARISON_PLAN", raising=False)
    with pytest.raises(ValueError, match="both"):
        bind_native_partition({})
