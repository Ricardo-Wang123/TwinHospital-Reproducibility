"""Fictional partitions for the test suite."""

import json

from twinhospital.linked.contracts import digest


def fixture_plan(tmp_path):
    rows, specs = [], []
    for i in (1, 2):
        name = f"p{i}"
        case_id = f"fictional-{i}"
        endpoint = f"http://127.0.0.1:{21000 + i}/v1"
        evidence = [{"data_kind": "synthetic_independent", "authorization_basis": "independent_synthetic_material"}]
        case_hash = digest([case_id])
        policy_hash = digest({"endpoint": endpoint})
        rows.append(
            {
                "part": name,
                "first_batch": f"pilot_{name}",
                "cases": 1,
                "runtime_case_set_sha256": digest([(case_id, case_hash)]),
                "route": {
                    "endpoint": endpoint,
                    "data_policy_hash": policy_hash,
                    "data_policy_provenance_sha256": digest(evidence),
                },
            }
        )
        specs.append(
            {
                "batch": f"pilot_{name}",
                "scenario_design": "emergency-v3",
                "models": {"role_model": "fixture", "tool_models": {"tool_a": "fixture"}, "endpoint": endpoint},
                "data_policy_hash": policy_hash,
                "data_policy_provenance": evidence,
                "cases": [{"case_id": case_id, "runtime_input_hash": case_hash}],
                "linked_acceptance": {"profiles": []},
                "native_observation": {},
                "code_hashes": {"run_batch.py": "fixture"},
            }
        )
    file = tmp_path / "plan.json"
    file.write_text(
        json.dumps(
            {"version": "twinhospital.batch-chains/1", "scenario_design": "emergency-v3", "tag": "pilot", "parts": rows}
        )
    )
    return file, specs
