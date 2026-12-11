"""Bind native ED partitions to the same prospective server plan during dispatch and reporting."""

import hashlib
import json
import os
import re
from pathlib import Path

from twinhospital.linked.contracts import digest
from twinhospital.linked.emergency import SOAP_DESIGNS


class NativePartitionPlan:
    def __init__(self, path):
        self.path = Path(path).resolve()
        raw = Path(path).read_bytes()
        self.sha256 = hashlib.sha256(raw).hexdigest()
        data = json.loads(raw)
        self.scenario_design = data.get("scenario_design")
        if data.get("version") != "twinhospital.batch-chains/1" or self.scenario_design not in SOAP_DESIGNS:
            raise ValueError("Expected a native batch-chains plan with a supported SOAP design.")
        self.parts = {p["part"]: p for p in data["parts"]}
        if not self.parts or len(self.parts) != len(data["parts"]):
            raise ValueError("The comparison plan must declare each partition exactly once.")

    def binding(self, spec, name):
        if spec.get("scenario_design") != self.scenario_design or name not in self.parts:
            raise ValueError(f"The run does not belong to this native {self.scenario_design} comparison.")
        part = self.parts[name]
        route = part.get("route") or {}
        first = part["first_batch"]
        if not re.fullmatch(re.escape(first) + r"(?:_r[1-9][0-9]*)?", spec["batch"]):
            raise ValueError("The batch does not belong to its declared partition.")
        cases = [(row["case_id"], row["runtime_input_hash"]) for row in spec["cases"]]
        if (
            len(cases) != part["cases"]
            or len({key for key, _ in cases}) != len(cases)
            or digest(sorted(cases)) != part.get("runtime_case_set_sha256")
        ):
            raise ValueError("Partition membership or a frozen runtime input has changed.")
        if (
            not route.get("endpoint")
            or spec["models"]["endpoint"] != route["endpoint"]
            or spec["data_policy_hash"] != route.get("data_policy_hash")
            or digest(spec["data_policy_provenance"]) != route.get("data_policy_provenance_sha256")
        ):
            raise ValueError("The model endpoint or data policy differs from the frozen partition route.")
        return {"plan_sha256": self.sha256, "part": name}

    def comparison_view(self, spec):
        binding = spec.get("native_partition") or {}
        if binding != self.binding(spec, binding.get("part")):
            raise ValueError("The supplied plan differs from the plan recorded before dispatch.")
        from twinhospital.linked.batch_recovery import planned_code_hashes
        from twinhospital.linked.study_registration import check_amendment, pin, read, validated_scope

        registration = pin(self.path, binding["part"])
        if validated_scope(spec) != bool(registration) or (
            registration
            and spec["study_comparison"]
            != {**read(registration["declaration"]), "registration_sha256": registration["sha256"]}
        ):
            raise ValueError("The supplied study registration differs from the batch provenance.")
        if registration:
            check_amendment(self.path, spec)
        # All remaining model, generation, catalogue and observation fields retain their actual values. Code compares
        # as planned: a part whose last batch reran assignments under a declared amendment counts the amendment's
        # files at their source hashes, so it matches a part that needed no rerun.
        return {
            **spec,
            "native_partition": self.sha256,
            "data_policy_hash": self.sha256,
            "data_policy_provenance": self.sha256,
            "models": {**spec["models"], "endpoint": self.sha256},
            **({"code_hashes": planned_code_hashes(spec)} if "code_hashes" in spec else {}),
        }

    def require_complete(self, names):
        if len(names) != len(self.parts) or set(names) != set(self.parts):
            raise ValueError("Supply exactly one terminal batch for every declared native partition.")


def bind_native_partition(spec):
    path, part = os.environ.get("TH_COMPARISON_PLAN"), os.environ.get("TH_COMPARISON_PART")
    if not path and not part:
        return
    if not path or not part:
        raise ValueError("Provide both the native comparison plan and partition.")
    spec["native_partition"] = NativePartitionPlan(path).binding(spec, part)


if __name__ == "__main__":
    import argparse

    from twinhospital.linked.study_registration import register, register_amendment

    parser = argparse.ArgumentParser(
        description="Register the server ED study before its first assignment, or a "
        "code amendment for its recovery batches."
    )
    commands = parser.add_subparsers(dest="command", required=True)
    commands.add_parser("register-study").add_argument("--plan", required=True, type=Path)
    amendment = commands.add_parser("register-amendment", help="Run from the installed amendment release.")
    amendment.add_argument("--plan", required=True, type=Path)
    amendment.add_argument("--amendment", required=True)
    args = parser.parse_args()
    if args.command == "register-study":
        print("study_registration_sha256", register(args.plan))
    else:
        print("study_amendment_sha256", register_amendment(args.plan, args.amendment))
