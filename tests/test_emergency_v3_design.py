"""The frozen emergency-v3 workflow on fictional ED cases and role clients."""

import hashlib
import json
import os
import re
from copy import deepcopy
from itertools import product
from pathlib import Path
from typing import Any

import pytest

from test_medication_names import MODELS
from test_soap_visit import (
    RoleActors,
    SoapActors,
    SoapHIS,
    SoapRole,
    assert_soap_visit,
    catalogue,
    profile_for,
    soap_case,
    visit_order_holds,
)
from twinhospital.handoff import ed_metrics, timeline
from twinhospital.linked import emergency, note_verifier, soap_visit, vllm
from twinhospital.linked import scenario_design as design
from twinhospital.linked.actors import role_type
from twinhospital.linked.clinical import LinkedEncounterRunner
from twinhospital.linked.ed_protocol import POST_SIGNATURE_REVIEW, PROTOCOL
from twinhospital.linked.formulary_search import FormularyDirectory
from twinhospital.linked.linked_acceptance import linked_profiles
from twinhospital.paths import CONFIG_DIR


def profiles_v3():
    return linked_profiles(MODELS["tool_models"], factorial=True, scenario_design=design.EMERGENCY_V3)[0]


def test_v3_crosses_each_consultation_prescription_and_documentation_condition_once():
    profiles = profiles_v3()
    tasks = ("preconsult", "prescription", "documentation")
    levels = {tuple(conditions[task].workflow for task in tasks) for conditions in profiles.values()}
    assert len(profiles) == len(levels) == 27
    assert levels == set(product(*(design.WORKFLOWS[task] for task in tasks)))
    ed = {"encounter_setting": "emergency"}
    assert design.DESIGNS == (design.EMERGENCY_V3,)
    assert design.design_for(ed) == design.EMERGENCY_V3
    for retired in ("emergency-v1", "emergency-v2", "outpatient-v2"):
        with pytest.raises(ValueError):
            design.design_for(ed, retired)
    with pytest.raises(ValueError):
        design.design_for({"encounter_setting": "outpatient"})


def run_profile(tmp_path, label, conditions, actors=None):
    directory = FormularyDirectory(catalogue())
    case = soap_case(directory)
    case["his_initial"]["time_basis"].update(
        ed_order_action_protocol=PROTOCOL, ed_pharmacy_review=POST_SIGNATURE_REVIEW
    )
    runner = LinkedEncounterRunner(
        actors or SoapActors(),
        SoapHIS(),
        medication_directory=directory,
        close_prescription_loop=True,
        medication_names_only=True,
        verify_document_facts=True,
        scenario_design=design.EMERGENCY_V3,
        shared_intake_directory=tmp_path / "intake",
        output_dir=tmp_path / "runs",
    )
    run = runner.run_case(case, run_id="fixture-v3:" + label, **conditions)
    assert run["status"] == "completed", run.get("failure_reason")
    profile = profile_for(label, conditions, run)
    checks = design.execution_checks(run, profile, MODELS)
    assert set(soap_visit.CHECKS) | set(design.V3_EXECUTION_CHECKS) <= checks.keys()
    assert all(checks.values()), [name for name, ok in checks.items() if not ok]
    assert run["scenario_design"] == design.EMERGENCY_V3 and visit_order_holds(run)
    assert emergency.verified_closure(run)["disposition_record"]["code"] == "admit"
    return run, profile, case


def workflow_params():
    for label, conditions in profiles_v3().items():
        levels = [workflows.index(conditions[task].workflow) for task, workflows in design.WORKFLOWS.items()]
        # The nine rows whose levels sum to 0 modulo 3 cover each pair of factor levels once.
        marks = () if sum(levels) % 3 == 0 else (pytest.mark.slow,)
        yield pytest.param(label, conditions, id=label, marks=marks)


GOLDEN = Path(__file__).parent / "fixtures" / "emergency_v3_golden.json"
# What differs between two runs of the same code: clocks, durations and the hashes of inputs that carry them.
VOLATILE_KEYS = frozenset(
    {
        "api_wall_seconds",
        "clock_id",
        "consultation_to_candidate",
        "elapsed_end_seconds",
        "elapsed_seconds",
        "elapsed_start_seconds",
        "observation_hash",
        "original_clinical_input_hash",
        "wall_seconds",
        "workflow_clock_id",
    }
)
TIMESTAMP = re.compile(r"\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d(?:\.\d+)?(?:\+00:00|Z)?")


def stable(value):
    if isinstance(value, dict):
        return {key: stable(item) for key, item in value.items() if key not in VOLATILE_KEYS}
    if isinstance(value, list):
        return [stable(item) for item in value]
    return "<time>" if isinstance(value, str) and TIMESTAMP.fullmatch(value) else value


def stable_sha256(value):
    text = json.dumps(stable(value), sort_keys=True, ensure_ascii=False, separators=(",", ":"), allow_nan=False)
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def golden_parts(run):
    """Digests of what the model and OpenHIS receive in one encounter, and of the rest of its record."""
    observations = [call["observation"] for call in run["calls"]]
    schemas = []
    for observation in observations:
        content = json.dumps(observation, ensure_ascii=False, separators=(",", ":"), allow_nan=False)
        schema = vllm.response_format([{"role": "user", "content": content}])
        schemas.append(vllm.vllm_schema(schema) if isinstance(schema, dict) else schema)
    return {
        "observations": stable_sha256(observations),
        "schemas": stable_sha256(schemas),
        "calls": stable_sha256(run["calls"]),
        "events": stable_sha256(run["events"]),
        "record": stable_sha256({key: value for key, value in run.items() if key not in ("calls", "events")}),
    }


def check_golden(name, parts):
    """Compare with the recorded digests. TH_WRITE_GOLDEN=1 records them instead, after an intended change."""
    data: dict[str, Any] = json.loads(GOLDEN.read_text(encoding="utf-8")) if GOLDEN.exists() else {"digests": {}}
    if os.environ.get("TH_WRITE_GOLDEN") == "1":
        data["note"] = (
            "SHA-256 digests of the emergency-v3 encounters on the fictional ED case and of the role "
            "prompts, after removing clocks, durations and timestamps (tests/test_emergency_v3_design.py)."
        )
        data["digests"][name] = parts
        GOLDEN.parent.mkdir(exist_ok=True)
        GOLDEN.write_text(json.dumps(data, indent=1, sort_keys=True) + "\n", encoding="utf-8")
        return
    changed = sorted(key for key, digest in parts.items() if data["digests"].get(name, {}).get(key) != digest)
    assert not changed, (
        f"{name}: {changed} changed. If the change is intended, rerun with TH_WRITE_GOLDEN=1 and say why in the commit."
    )


@pytest.mark.parametrize("label,conditions", list(workflow_params()))
def test_all_v3_encounters_match_their_frozen_workflow(tmp_path, label, conditions):
    run, _, _ = run_profile(tmp_path, label, conditions)
    assert_soap_visit(run, label, conditions, verify=True)
    # A refactor keeps every model input, response schema, OpenHIS operation and record field.
    check_golden(label, golden_parts(run))


def test_v3_role_prompts_match_their_recorded_digest():
    prompts = {
        role: role_type(role).system_prompt(design.EMERGENCY_V3)
        for role in ("patient", "doctor", "pharmacist", "preconsult_ai", "rx_ai", "scribe")
    }
    check_golden("role_prompts", {"prompts": stable_sha256(prompts)})


def test_v3_budget_evidence_and_offline_readers(tmp_path):
    label, conditions = next(iter(profiles_v3().items()))
    run, profile, case = run_profile(tmp_path, label, conditions)
    assert note_verifier.verify_encounter(run, case=case)["versions"]["signed"]["statements_total"] > 0
    assert timeline.workload(run)
    assert ed_metrics.medication_name_process_measures(run, emergency.verified_closure(run))
    altered = deepcopy(run)
    writer = next(c for c in altered["calls"] if c["observation"]["action"] == "document")
    writer["observation"].pop("output_limits")
    assert not design.execution_checks(altered, profile, MODELS)["v3_output_limits_observed"]
    wrong_design = deepcopy(run)
    for c in wrong_design["calls"]:
        c["observation"].pop("scenario_design", None)
    assert not design.execution_checks(wrong_design, profile, MODELS)["v3_output_limits_observed"]


class ConfirmedBindingRole(SoapRole):
    def respond(self, observation):
        response = super().respond(observation)
        if observation["action"] != "sign_medication_names" or observation.get("pharmacist_return"):
            return response
        feedback = observation.get("catalogue_page_feedback")
        if feedback and not feedback["reused"]:
            return {"action": "search_formulary", "queries": [feedback["pages"][0]["query"].swapcase()], "offset": 0}
        if response.get("action") == "sign_medication_names":
            correction = observation.get("primary_binding_confirmation", {})
            if correction.get("original_signature_rows"):
                response["medications"] = [rows[-1] for rows in correction["original_signature_rows"].values()]
            else:
                other = {**response["medications"][0], "problem_id": observation["allowed_problem_ids"][-1]}
                response["medications"].append(other)
        return response


def test_v3_cache_and_physician_binding_require_matching_trace_events(tmp_path):
    label, conditions = next(iter(profiles_v3().items()))
    run, profile, _ = run_profile(tmp_path, label, conditions, RoleActors(ConfirmedBindingRole))
    reuse = next(e for e in run["events"] if e["event"] == "medication_name_search_reused")
    request = next(e for e in run["events"] if e["event"] == "medication_primary_binding_requested")
    assert len(next(iter(request["conflicts"].values()))) == 2
    altered = deepcopy(run)
    next(e for e in altered["events"] if e == reuse)["available_count"] = -1
    assert not design.execution_checks(altered, profile, MODELS)["v3_formulary_pages_verified"]
    altered = deepcopy(run)
    altered["events"].remove(request)
    assert not design.execution_checks(altered, profile, MODELS)["v3_primary_bindings_confirmed"]


def packed_v3_bundle(tmp_path, monkeypatch):
    import sys

    from twinhospital.handoff import inputs, prepare_synthetic_ed

    source, bundle, assets = (tmp_path / name for name in ("source", "bundle", "assets"))
    prepare_synthetic_ed.write(source)
    for name in inputs.RELEASE_REQUIRED:
        file = assets / name
        file.parent.mkdir(parents=True, exist_ok=True)
        file.write_text("fictional release marker")
    monkeypatch.setattr(
        sys,
        "argv",
        list(
            map(
                str,
                [
                    "inputs",
                    "pack",
                    "--manifest",
                    source / "manifest.json",
                    "--assets",
                    assets,
                    "--output",
                    bundle,
                    "--catalog",
                    source / "catalog.json",
                    "--diagnosis-catalog",
                    source / "diagnosis_mapping.json",
                    "--fixture",
                    source / "products.sql",
                    "--fixture",
                    source / "conditions.sql",
                ],
            )
        ),
    )
    inputs.main()
    return bundle, assets


def configure_v3(monkeypatch, bundle, assets, dest, *extra):
    import sys

    from twinhospital.handoff import inputs

    monkeypatch.setattr(
        sys,
        "argv",
        list(
            map(
                str,
                [
                    "inputs",
                    "configure",
                    "--bundle",
                    bundle,
                    "--assets",
                    assets,
                    "--output",
                    dest,
                    "--batch",
                    "fictional-ed-v3",
                    "--mode",
                    "comparison",
                    "--scenario-design",
                    design.EMERGENCY_V3,
                    "--medication-names-only",
                    "--verify-document-facts",
                    "--prescribing-diagnosis",
                    "own_assessment",
                    *extra,
                ],
            )
        ),
    )
    inputs.main()


def test_v3_pack_configure_and_runner_preflight(tmp_path, monkeypatch):
    import json

    from twinhospital.handoff import run as handoff_run

    dest = tmp_path / "dest"
    bundle, assets = packed_v3_bundle(tmp_path, monkeypatch)
    configure_v3(monkeypatch, bundle, assets, dest)
    cfg = handoff_run.RunConfig(dest / "run.local.json")
    assert cfg.scenario_design == design.EMERGENCY_V3 and cfg.fields["prescribing_diagnosis"] == "own_assessment"
    cmd = cfg.command(dest / "provider.local.json")
    spec = handoff_run.preflight(cfg, cmd, dest / "preflight.log")
    assert spec["scenario_design"] == design.EMERGENCY_V3
    assert spec["linked_acceptance"]["planned_unique_encounters"] == 27
    assert json.loads((dest / "workflow.local.json").read_text())["scenario_design"] == design.EMERGENCY_V3

    # Close a synthetic source summary with one interrupted assignment. Its other 26 are already final.
    profiles = spec["linked_acceptance"]["profiles"]
    case = spec["cases"][0]
    cfg.batch.mkdir(parents=True)
    (cfg.batch / "specification.json").write_text(json.dumps(spec))
    attempts = {
        profile["label"]: {
            "config_id": profile["config_id"],
            "status": "completed" if i else "not_run_operator_interruption",
        }
        for i, profile in enumerate(profiles)
    }
    summary = {
        "cases": [{"case_id": case["case_id"], "attempts": attempts}],
        "native_observation": {"status": "closed"},
    }
    (cfg.batch / "batch_summary.json").write_text(json.dumps(summary))
    recovered = tmp_path / "recovered"
    handoff_run.plan_recovery(cfg, "fictional-ed-v3-r1", recovered)
    next_cfg = handoff_run.RunConfig(recovered / "run.local.json")
    follow = handoff_run.preflight(
        next_cfg, next_cfg.command(next_cfg.path("provider_config")), recovered / "check.log"
    )
    assert follow["scenario_design"] == design.EMERGENCY_V3
    assert follow["linked_acceptance"]["planned_unique_encounters"] == 1
    assert follow["linked_acceptance"]["assignment_plan"]["kept_final_statuses"] == {"completed": 26}


def test_v3_comparison_runs_only_the_assignments_of_a_replicate_plan(tmp_path, monkeypatch):
    import json

    from twinhospital.handoff import run as handoff_run
    from twinhospital.linked import assignment_repeat
    from twinhospital.linked.contracts import linked_config_id

    bundle, assets = packed_v3_bundle(tmp_path, monkeypatch)
    cases = json.loads((bundle / "manifest.json").read_text())["cases"]
    tool_models = json.loads((CONFIG_DIR / "provider.example.json").read_text())["tool_models"]
    profiles, _ = linked_profiles(tool_models, factorial=True, scenario_design=design.EMERGENCY_V3)
    baseline = next(
        label
        for label, conditions in profiles.items()
        if all(condition.workflow in design.BASELINES for condition in conditions.values())
    )
    row = {
        "case_id": cases[0]["case_id"],
        "group": cases[0]["group"],
        "profile": baseline,
        "config_id": linked_config_id(profiles[baseline]),
        "source_trace_sha256": "a" * 64,
    }
    plan = tmp_path / "plan.json"
    plan.write_text(
        json.dumps(
            {
                "version": assignment_repeat.PLAN_VERSION,
                "source_case_count": len(cases),
                "selected_case_count": 1,
                "planned_assignments": 1,
                "assignments": [row],
            }
        )
    )
    dest = tmp_path / "dest"
    configure_v3(monkeypatch, bundle, assets, dest, "--assignment-plan", plan)
    cfg = handoff_run.RunConfig(dest / "run.local.json")
    assert (dest / cfg.fields["assignment_plan"]).read_bytes() == plan.read_bytes()
    cmd = cfg.command(dest / "provider.local.json")
    assert "--reader-comparison" in cmd and cmd[cmd.index("--assignment-plan") + 1] == str(cfg.path("assignment_plan"))
    frozen = handoff_run.preflight(cfg, cmd, dest / "preflight.log")["linked_acceptance"]
    assert frozen["version"] == assignment_repeat.VERSION and frozen["planned_unique_encounters"] == 1
    assert frozen["assignment_plan"]["assignments"] == [row]

    # A row whose configuration differs from the frozen workflow is refused before any configuration is written.
    plan.write_text(
        json.dumps(
            {
                "version": assignment_repeat.PLAN_VERSION,
                "source_case_count": len(cases),
                "selected_case_count": 1,
                "planned_assignments": 1,
                "assignments": [{**row, "config_id": "other"}],
            }
        )
    )
    with pytest.raises(SystemExit):
        configure_v3(monkeypatch, bundle, assets, tmp_path / "refused", "--assignment-plan", plan)
    assert not (tmp_path / "refused").exists()
