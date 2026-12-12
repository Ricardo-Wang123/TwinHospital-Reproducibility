"""Only the explicitly registered server comparison can carry study provenance.

The files below are inert fictional metadata. No source patient, endpoint or HIS is used.
"""

import json
import sys
from copy import deepcopy
from pathlib import Path
from types import SimpleNamespace
from typing import Any, cast

import pytest

from tests.support.providers import profile
from twinhospital.handoff.run import RunConfig
from twinhospital.linked import batch_recovery
from twinhospital.linked import study_registration as study
from twinhospital.linked.contracts import digest
from twinhospital.linked.linked_acceptance import freeze_design, summarize_gate
from twinhospital.linked.native_partition import NativePartitionPlan
from twinhospital.linked.provider import check_data_policy
from twinhospital.tools import batch_chains
from twinhospital.tools.batch_chains import frozen_bundle, new_part, part_routes


def put(path, data):
    path.parent.mkdir(exist_ok=True, parents=True)
    path.write_text(json.dumps(data))
    return path


@pytest.fixture
def server(tmp_path, monkeypatch, request):
    scenario_design = getattr(request, "param", "emergency-v3")
    root, work = tmp_path / "release", tmp_path / "work"
    monkeypatch.setattr(study, "REPOSITORY_ROOT", root)
    tag = "fictional_server"
    chain = work / "chains" / tag
    project = root / "deploy/openhis-native/bin"
    cli = put(project / "docker", "INERT TEST FILE")
    cli.chmod(0o700)
    monkeypatch.setenv("PATH", str(project))
    if sys.platform == "win32":
        # The fictional server uses an extensionless docker and has no POSIX directory fsync.
        monkeypatch.setenv("PATHEXT", ".")
        monkeypatch.setattr(batch_chains, "write_json", put)
    tracked = "src/twinhospital/linked/study_registration.py"
    code = put(root / tracked, "fictional bytes to check")
    codes = put(chain / "release_code_sha256.json", {tracked: study.sha(code)})
    archive = put(work / "fake-archive", "offline test archive")
    groups = list(study.GROUPS)
    cases = [
        {
            "case_id": f"fiction-{j}",
            "group": groups[(j // 4) % 5],
            "patient_key": f"fake-{j}",
            "split": "development",
            "data_kind": "mimic_derived",
            "file_sha256": digest([j]),
            "runtime_input_hash": digest(j),
        }
        for j in range(100)
    ]
    source = put(work / "source.json", {"cases": cases})
    primary = put(work / "primary.json", {c["case_id"]: {"type": "fiction"} for c in cases})
    medication = put(work / "medication.json", {c["case_id"]: {"medication_names": []} for c in cases})
    env = {
        "TH_WORK": str(work),
        "TH_NATIVE_BIN": str(project),
        "TH_REFERENCE": str(primary),
        "TH_MEDICATION_REFERENCE": str(medication),
    }
    plans = []
    for i in range(12):
        name = f"p{i + 1}"
        src = profile()
        tool = src["tool_models"].pop("tool_b")
        del src["generation_policy"]["models"][tool], src["pricing_cny_per_million_tokens"][tool]
        endpoint = f"http://127.0.0.1:{20000 + i % 4}/v1"
        src.update(endpoint=endpoint, local_runtime="vllm")
        src["credential_scope"]["endpoint"] = endpoint
        policy = {
            "mode": "user_attested",
            "authorization_id": "fiction",
            "confirmed_at": "2026-01-02T00:00:00+00:00",
            "evidence": "fictional test metadata",
            "endpoint": endpoint,
            "data_kinds": ["mimic_derived"],
            "dataset_scope": "local_mimic_iv_2.2_and_derivatives",
            "processing_conditions": {
                "scope": "endpoint_and_upstream",
                "zero_retention": True,
                "no_training": True,
                "no_human_review": True,
            },
        }
        pp = put(work / f"profile{i % 4}.json", src)
        dp = put(work / f"policy{i % 4}.json", policy)
        route = part_routes([("p1", pp, dp)], 1)["p1"]
        bundle = work / f"inputs-{tag}-{name}"
        local = cases[i::12]
        put(bundle / "manifest.json", {"cases": local})
        put(bundle / "bundle.json", {"case_count": len(local)})
        plans.append(
            {
                "part": name,
                "first_batch": f"{tag}_{name}",
                "port": 28100 + i,
                "bundle": bundle.name,
                "cases": len(local),
                **frozen_bundle(bundle, route),
            }
        )
    plan = put(
        chain / "plan.json",
        {
            "tag": tag,
            "version": "twinhospital.batch-chains/1",
            "scenario_design": scenario_design,
            "release_root": str(root),
            "manifest": str(source),
            "source_manifest_sha256": study.sha(source),
            "configure_options": ["--workers", "15"],
            "environment": env,
            "parts": plans,
        },
    )
    put(chain / "state.json", {"parts": {x["part"]: new_part(x) for x in plans}})
    put(
        chain / "release_receipt.json",
        {
            "git_commit": "a" * 40,
            "release_root": str(root),
            "plan_sha256": study.sha(plan),
            "tracked_code_manifest": str(codes),
            "tracked_code_manifest_sha256": study.sha(codes),
            "archive": str(archive),
            "archive_sha256": study.sha(archive),
            "frozen_files": 1,
        },
    )
    put(
        chain / "preparation_receipt.json",
        {
            "plan_sha256": study.sha(plan),
            "source_manifest_sha256": study.sha(source),
            "at_preparation": {"new_parts": 12, "batch_folders": 0, "native_instances": 0},
        },
    )
    part = plans[0]
    route = part["route"]
    cfg = json.loads(Path(route["provider"]).read_text())
    cfg["data_policy"] = json.loads(Path(route["data_policy"]).read_text())
    pr = check_data_policy("mimic_derived", cfg["data_policy"], cfg["endpoint"], formal=True)
    assigned = cases[::12]
    design = freeze_design(
        assigned, cfg["tool_models"], reader=True, factorial=True, max_attempts=1, scenario_design=scenario_design
    )
    spec = {
        "batch": part["first_batch"],
        "scenario_design": scenario_design,
        "models": {k: cfg[k] for k in ["role_model", "tool_models", "endpoint"]},
        "cases": assigned,
        "data_policy_hash": digest(cfg["data_policy"]),
        "data_policy_provenance": [pr],
        "linked_acceptance": design,
        "formal_experiment": False,
        "native_observation": {"formal_window_frozen": True},
    }
    monkeypatch.setenv("TH_OPENHIS_PROJECT", "twinhospital-exp-smoke-" + part["first_batch"].replace("_", "-"))
    monkeypatch.setenv("TH_OPENHIS_PORT", str(part["port"]))
    args = SimpleNamespace(
        study_comparison=chain / study.DECLARATION,
        study_part="p1",
        reader_comparison=True,
        reader_quick=False,
        engineering_only=False,
        his_interface="fhir-r4",
        capture_native=True,
        close_prescription_loop=True,
        verify_document_facts=True,
        medication_names_only=True,
        prescribing_diagnosis="own_assessment",
        his_url=f"http://127.0.0.1:{part['port']}/api/app",
        observation_deploy=root / "deploy/openhis-experiment",
    )
    return SimpleNamespace(
        plan=plan, spec=spec, args=args, config=cfg, primary=primary, medication=medication, work=work
    )


def test_formal_registration_pins_native_factorial_report(server):
    s = server
    assert study.pin(s.plan, "p1") is None
    s.args.study_registration_sha256 = study.register(s.plan)
    assert study.register(s.plan) == s.args.study_registration_sha256
    assert "scenario_design" not in study.read(s.args.study_comparison)  # Legacy v3 declaration bytes.
    link = study.pin(s.plan, "p1")
    fields = {
        "batch": s.spec["batch"],
        "mode": "comparison",
        "scenario_design": "emergency-v3",
        **{k: k for k in ("manifest", "ledger", "model_evidence", "batches", "workflow_policy")},
    }
    cfg = put(s.work / "launcher.json", fields)
    assert "--engineering-only" in RunConfig(cfg).command("fictional-provider")
    put(cfg, {**fields, "study_comparison": link})
    args = RunConfig(cfg).command("fictional-provider")
    assert (
        "--study-comparison" in args
        and "--engineering-only" not in args
        and cast(dict[str, Any], link)["sha256"] in args
    )
    study.bind(s.spec, s.args, s.config)
    assert study.validated_scope(s.spec)
    assert s.args.formal_experiment is True
    assert summarize_gate(s.spec["linked_acceptance"], [])["counts_as_formal_experiment"]
    assert study.check_report_references(s.spec, s.primary.read_bytes(), s.medication.read_bytes()) is None
    assert study.check_report_references(s.spec, None, None, workflow_audit=True) is None
    with pytest.raises(ValueError, match="original registered"):
        study.check_report_references(s.spec, None, None)
    with pytest.raises(ValueError, match="original registered"):
        study.check_report_references(s.spec, s.primary.read_bytes(), b"other")
    NativePartitionPlan(s.plan).comparison_view(s.spec)
    tampered = deepcopy(s.spec)
    tampered["study_comparison"]["git_commit"] = "b" * 40
    with pytest.raises(ValueError, match="provenance"):
        NativePartitionPlan(s.plan).comparison_view(tampered)


def test_registered_recovery_preserves_original_scope(server):
    s = server
    s.args.study_registration_sha256 = study.register(s.plan)
    original = deepcopy(s.spec)
    study.bind(original, s.args, s.config)
    recovered = deepcopy(s.spec)
    recovered["batch"] += "_r1"
    recovered["linked_acceptance"].update(
        version="linked_fixed_assignment_repeat_v1",
        assignment_plan={"version": batch_recovery.PLAN_VERSION},
        planned_unique_encounters=2,
    )
    study.bind(recovered, s.args, s.config)
    batch_recovery.require_same_setup(original, recovered)
    recovered["study_comparison"] = dict(recovered["study_comparison"], registration_sha256="0" * 64)
    with pytest.raises(ValueError, match="study_comparison"):
        batch_recovery.require_same_setup(original, recovered)
    recovered["linked_acceptance"]["assignment_plan"] = {"version": "twinhospital.same-assignment-rerun/1"}
    with pytest.raises(ValueError, match="original crossing"):
        study.bind(recovered, s.args, s.config)


@pytest.mark.parametrize(
    "change",
    ["quick", "short", "non_native", "synthetic", "other_profile", "wrong_part", "reference", "declaration", "capture"],
)
def test_registered_dispatch_refuses_mismatched_conditions(server, change):
    s = server
    s.args.study_registration_sha256 = study.register(s.plan)
    if change == "quick":
        s.args.reader_quick = True
    elif change == "short":
        s.spec["linked_acceptance"]["profiles"].pop()
    elif change == "non_native":
        s.args.his_url = "http://127.0.0.1:29999/api/app"
    elif change == "synthetic":
        s.spec["cases"][0]["data_kind"] = "synthetic_independent"
    elif change == "other_profile":
        s.config["role_model"] = "wrong"
    elif change == "wrong_part":
        s.args.study_part = "p2"
    elif change == "reference":
        s.primary.write_text("{}")
    elif change == "declaration":
        s.args.study_comparison.write_text("{}")
    elif change == "capture":
        s.args.capture_native = False
    with pytest.raises(ValueError):
        study.bind(s.spec, s.args, s.config)


@pytest.mark.parametrize("change", ["started", "existing_output", "reference", "part", "provider", "release"])
def test_registration_requires_unstarted_complete_bound_evidence(server, change):
    s = server
    folder = s.plan.parent
    p = study.read(s.plan)
    if change == "started":
        state = study.read(folder / "state.json")
        state["parts"]["p2"]["state"] = "running"
        put(folder / "state.json", state)
    elif change == "existing_output":
        (s.work / s.spec["batch"]).mkdir()
    elif change == "reference":
        put(s.primary, {})
    elif change == "part":
        put(s.work / p["parts"][0]["bundle"] / "manifest.json", {"cases": []})
    elif change == "provider":
        file = Path(p["parts"][0]["route"]["provider"])
        cfg = study.read(file)
        cfg["credential_scope"]["endpoint"] = "https://example.invalid"
        put(file, cfg)
    elif change == "release":
        put(folder / "release_code_sha256.json", {})
    with pytest.raises(ValueError):
        study.register(s.plan)
    assert not (folder / study.DECLARATION).exists()


def pack_study(s, monkeypatch, *, all_parts=False):
    """Replace the selected skeleton bundles with packed fictional cases before sealing the plan."""
    import shutil

    from twinhospital.handoff import inputs
    from twinhospital.handoff import prepare_synthetic_ed as fictional
    from twinhospital.handoff.mimic_formulary import fixture as product_fixture
    from twinhospital.linked.formulary_search import FILENAME, NAME_SYSTEM, FormularyDirectory

    plan = study.read(s.plan)
    fixture = s.work / "fictional_inputs"
    sample = fictional.write(fixture)
    root = study.REPOSITORY_ROOT
    (root / "src/twinhospital/config").mkdir(parents=True)
    shutil.copy(inputs.CONFIG_DIR / "workflow.template.json", root / "src/twinhospital/config")
    deploy = root / "deploy/openhis-experiment"
    deploy.mkdir(parents=True)
    for name in ("manage.py", "observation-v1.sql", "compose.yaml"):
        shutil.copy(inputs.DEPLOY_DIR / "openhis-experiment" / name, deploy / name)
    monkeypatch.setattr(inputs, "CONFIG_DIR", root / "src/twinhospital/config")
    monkeypatch.setattr(inputs, "DEPLOY_DIR", root / "deploy")
    monkeypatch.setattr(inputs, "REPOSITORY_ROOT", root)
    for name in inputs.RELEASE_REQUIRED:
        put(s.work / "assets" / name, "inert fictional release asset")
    directory, catalog = fictional.catalogues()
    catalog = {
        code.replace("FICT-", "MIM-FICT-"): {**row, "catalog_bus_no": code.replace("FICT-", "MIM-FICT-")}
        for code, row in catalog.items()
    }
    for product in directory["products"]:
        product["drug_code"] = product["drug_code"].replace("FICT-", "MIM-FICT-")
        product["sources"] = [NAME_SYSTEM]
    directory["native_mapping_sha256"] = digest(catalog)
    put(fixture / FILENAME, directory)
    put(fixture / "catalog.json", catalog)
    (fixture / "products.sql").write_text(product_fixture(directory["products"], catalog))
    sample["formulary_directory"] = FormularyDirectory(directory).descriptor
    # The small invented case has no historical-example archive.
    del sample["his_initial"]["time_basis"]["ed_prescribing_schedule"]
    source_path = Path(plan["manifest"])
    source = study.read(source_path)
    by_id = {row["case_id"]: row for row in source["cases"]}
    for part in plan["parts"] if all_parts else plan["parts"][:1]:
        bundle = s.work / part["bundle"]
        members = study.read(bundle / "manifest.json")["cases"]
        bundle.rename(s.work / ("skeleton-" + part["part"]))
        generated = []
        for member in members:
            row = by_id[member["case_id"]]
            content = {**sample, **{k: row[k] for k in inputs.CASE_KEYS}}
            file = put(fixture / "cases" / (row["case_id"] + ".json"), content)
            row["file_sha256"] = study.sha(file)
            generated.append(file)
        pack = [
            "inputs",
            "pack",
            "--assets",
            str(s.work / "assets"),
            "--output",
            str(bundle),
            "--catalog",
            str(fixture / "catalog.json"),
            "--diagnosis-catalog",
            str(fixture / "diagnosis_mapping.json"),
        ]
        for file in generated:
            pack.extend(("--case", str(file)))
        monkeypatch.setattr(sys, "argv", pack)
        inputs.main()
        part.update(frozen_bundle(bundle, part["route"]))
    put(source_path, source)
    plan["source_manifest_sha256"] = study.sha(source_path)
    put(s.plan, plan)
    for name in ("preparation_receipt.json", "release_receipt.json"):
        receipt = s.plan.with_name(name)
        data = study.read(receipt)
        data["plan_sha256"] = study.sha(s.plan)
        if name.startswith("preparation"):
            data["source_manifest_sha256"] = plan["source_manifest_sha256"]
        put(receipt, data)


def configure_part(s, part, scenario_design, monkeypatch):
    from twinhospital.handoff import inputs

    target = s.work / part["first_batch"]
    monkeypatch.setenv("TH_COMPARISON_PLAN", str(s.plan))
    monkeypatch.setenv("TH_COMPARISON_PART", part["part"])
    monkeypatch.setenv("TH_OPENHIS_PROJECT", "twinhospital-exp-smoke-" + part["first_batch"].replace("_", "-"))
    monkeypatch.setenv("TH_OPENHIS_PORT", str(part["port"]))
    monkeypatch.setattr(
        sys,
        "argv",
        [
            "inputs",
            "configure",
            "--assets",
            str(s.work / "assets"),
            "--bundle",
            str(s.work / part["bundle"]),
            "--output",
            str(target),
            "--mode",
            "comparison",
            "--scenario-design",
            scenario_design,
            "--workers",
            "15",
            "--his-interface",
            "fhir-r4",
            "--medication-names-only",
            "--verify-document-facts",
            "--prescribing-diagnosis",
            "own_assessment",
            "--batch",
            part["first_batch"],
            "--provider",
            part["route"]["provider"],
            "--data-policy",
            part["route"]["data_policy"],
        ],
    )
    inputs.main()
    return target


def configured_part(s, monkeypatch, before_registration=None):
    pack_study(s, monkeypatch)
    if before_registration:
        before_registration()
    registration = study.register(s.plan)
    plan = study.read(s.plan)
    part = plan["parts"][0]
    return configure_part(s, part, plan["scenario_design"], monkeypatch), registration, part["cases"]


def dry_run(cfg, monkeypatch, capsys):
    from twinhospital.linked import run_batch

    command = cfg.command(cfg.path("provider_config"))
    capsys.readouterr()
    monkeypatch.setattr(sys, "argv", ["run_batch", *command[3:], "--dry-run"])
    run_batch.main()
    assert not cfg.batch.exists()
    return json.loads(capsys.readouterr().out)["specification"]


def write_interrupted_summary(cfg, spec):
    # A closed, interrupted fake batch with exactly one outstanding cell.
    profiles = spec["linked_acceptance"]["profiles"]
    indexed = [
        {
            "case_id": case["case_id"],
            "attempts": {
                p["label"]: {
                    "config_id": p["config_id"],
                    "status": "not_run_operator_interruption" if i == j == 0 else "completed",
                }
                for j, p in enumerate(profiles)
            },
        }
        for i, case in enumerate(spec["cases"])
    ]
    put(
        cfg.batch / "batch_summary.json",
        {"batch": cfg.name, "cases": indexed, "native_observation": {"status": "closed"}},
    )


@pytest.mark.parametrize("server", ["emergency-v4"], indirect=True)
def test_registered_v4_preflight_recovery_and_partition_report(server, monkeypatch, capsys):
    from twinhospital.handoff import run as handoff
    from twinhospital.tools.audit_linked_workflows import audit_batch

    s = server
    pack_study(s, monkeypatch, all_parts=True)
    registration = study.register(s.plan)
    plan = study.read(s.plan)
    native = NativePartitionPlan(s.plan)
    chains = batch_chains.Chains(plan["tag"], s.work, echo=False)
    assignments = set()
    tips = []
    for part in plan["parts"]:
        env = chains.environment(plan, part)
        assert env["TH_COMPARISON_PLAN"] == str(s.plan)
        assert env["TH_COMPARISON_PART"] == part["part"]
        assert env["TH_SCENARIO_DESIGN"] == "emergency-v4"
        target = configure_part(s, part, env["TH_SCENARIO_DESIGN"], monkeypatch)
        cfg = RunConfig(target / "run.local.json")
        assert cfg.fields["study_comparison"] == study.pin(s.plan, part["part"])
        spec = dry_run(cfg, monkeypatch, capsys)
        assert study.validated_scope(spec)
        assert spec["study_comparison"]["scenario_design"] == spec["scenario_design"] == "emergency-v4"
        assert spec["study_comparison"]["registration_sha256"] == registration
        assert spec["native_partition"] == {"part": part["part"], "plan_sha256": native.sha256}
        design = spec["linked_acceptance"]
        pairs = {(c["case_id"], p["config_id"]) for c in spec["cases"] for p in design["profiles"]}
        assert len(pairs) == design["planned_unique_encounters"] == 27 * part["cases"]
        assert assignments.isdisjoint(pairs)
        assignments.update(pairs)

        # Closed fictional batch metadata lets the real planner and report read an undispatched comparison.
        put(cfg.batch / "specification.json", spec)
        put(
            cfg.batch / "batch_summary.json",
            {"batch": cfg.name, "cases": [], "native_observation": {"status": "closed"}},
        )
        if part["part"] == "p1":
            write_interrupted_summary(cfg, spec)
            target = s.work / (cfg.name + "_r1")
            handoff.plan_recovery(cfg, target.name, target)
            cfg = RunConfig(target / "run.local.json")
            recovered = dry_run(cfg, monkeypatch, capsys)
            recovery = recovered["linked_acceptance"]["assignment_plan"]
            assert recovery["scenario_design"] == "emergency-v4"
            assert [(row["case_id"], row["config_id"]) for row in recovery["assignments"]] == [
                (spec["cases"][0]["case_id"], design["profiles"][0]["config_id"])
            ]
            assert recovery["kept_final_statuses"] == {"completed": len(pairs) - 1}
            assert recovered["study_comparison"] == spec["study_comparison"]
            assert recovered["native_partition"] == spec["native_partition"]
            put(cfg.batch / "specification.json", recovered)
            put(cfg.batch / "batch_summary.json", {"batch": cfg.name, "cases": []})
        if part["part"] in {"p1", "p2"}:
            (cfg.batch / "batch.lock").touch()
            audit = audit_batch(cfg.batch, target / "audit", target / "audit.json", catalog_path=cfg.path("catalog"))
            assert audit["audited_units"] == (1 if part["part"] == "p1" else len(pairs))
        tips.append(target / "run.local.json")
    assert len(tips) == 12 and len(assignments) == 2700

    argv = ["handoff.run", "--config", str(tips[0]), "report", "--partition-plan", str(s.plan)]
    for tip in tips[1:]:
        argv.extend(("--merge", str(tip)))
    argv.extend(
        ("--reference", str(s.primary), "--medication-reference", str(s.medication), "--output", str(s.work / "merged"))
    )
    monkeypatch.setattr(sys, "argv", argv)
    report = handoff.main()
    assert report["planned"] == 2700 and len(report["merged_parts"]) == 12
    assert report["merged_parts"][0]["batch"] == tips[0].parent.name
    assert report["formal_experiment"] and report["study_comparison"]["registration_sha256"] == registration
    assert report["partition_plan_sha256"] == native.sha256
    assert report["reference_sha256"] == study.sha(s.primary)
    assert report["medication_reference_sha256"] == study.sha(s.medication)
    # A v3 configuration carries no pharmacy_npc setting; keep the design gate as the refusing check.
    altered = {k: v for k, v in study.read(tips[-1]).items() if k != "pharmacy_npc"}
    put(tips[-1], {**altered, "scenario_design": "emergency-v3"})
    with pytest.raises(ValueError, match="partition plan's design"):
        handoff.main()


@pytest.mark.parametrize(
    ("server", "other"), [("emergency-v3", "emergency-v4"), ("emergency-v4", "emergency-v3")], indirect=["server"]
)
def test_registration_refuses_other_design(server, other, monkeypatch, capsys):
    s = server
    pack_study(s, monkeypatch)
    s.args.study_registration_sha256 = study.register(s.plan)
    plan = study.read(s.plan)
    part = plan["parts"][0]
    with pytest.raises(SystemExit) as refused:
        configure_part(s, part, other, monkeypatch)
    assert refused.value.code == 1 and "Registered study design differs" in capsys.readouterr().err
    cfg = RunConfig(configure_part(s, part, plan["scenario_design"], monkeypatch) / "run.local.json")
    spec = dry_run(cfg, monkeypatch, capsys)
    switched = {
        **spec,
        "scenario_design": other,
        "linked_acceptance": {**spec["linked_acceptance"], "scenario_design": other},
    }
    with pytest.raises(ValueError, match="native"):
        study.bind(switched, s.args, s.config)
    with pytest.raises(ValueError, match="provenance"):
        study.validated_scope(switched)
    with pytest.raises(ValueError, match="native"):
        NativePartitionPlan(s.plan).comparison_view(switched)
    del cfg.fields["study_comparison"]
    with pytest.raises(ValueError, match="pinned study configuration"):
        dry_run(cfg, monkeypatch, capsys)


def test_pack_configure_and_runner_dry_run_via_normal_cli(server, monkeypatch, capsys):
    """Execute the real CLI parsers with fictional cases and inert native assets; dispatch nothing."""
    from twinhospital.linked import run_batch

    s = server
    target, registration, case_count = configured_part(s, monkeypatch)
    cfg = RunConfig(target / "run.local.json")
    assert cfg.fields["study_comparison"]["sha256"] == registration
    command = cfg.command(target / "provider.local.json")
    assert "--engineering-only" not in command
    capsys.readouterr()
    monkeypatch.setattr(sys, "argv", ["run_batch", *command[3:], "--dry-run"])
    run_batch.main()
    spec = json.loads(capsys.readouterr().out)["specification"]
    assert spec["formal_experiment"] is spec["linked_acceptance"]["counts_as_formal_experiment"] is True
    assert spec["native_partition"] == {"plan_sha256": study.sha(s.plan), "part": "p1"}
    assert spec["linked_acceptance"]["planned_unique_encounters"] == case_count * 27
    assert spec["study_comparison"]["registration_sha256"] == registration
    assert not cfg.batch.exists()

    # Exercise the real ED audit and scored report commands on an undispatched fixture.
    # They must retain the entire planned denominator and preserve its study identity.
    from twinhospital.handoff import run as handoff

    put(cfg.batch / "specification.json", spec)
    put(cfg.batch / "batch_summary.json", {"batch": cfg.name, "cases": []})
    monkeypatch.setattr(sys, "argv", ["twinhospital.handoff.run", "--config", str(target / "run.local.json"), "audit"])
    report = handoff.main()
    assert report["formal_experiment"] and report["planned"] == case_count * 27
    assert report["reference_sha256"] is None
    monkeypatch.setattr(
        sys,
        "argv",
        [
            "twinhospital.handoff.run",
            "--config",
            str(target / "run.local.json"),
            "report",
            "--reference",
            str(s.primary),
            "--medication-reference",
            str(s.medication),
        ],
    )
    report = handoff.main()
    assert report["study_comparison"] == spec["study_comparison"]
    assert report["reference_sha256"] == study.sha(s.primary)
    write_interrupted_summary(cfg, spec)
    recovery = s.work / "cli_recovery"
    monkeypatch.setattr(
        sys,
        "argv",
        [
            "twinhospital.handoff.run",
            "--config",
            str(target / "run.local.json"),
            "plan-recovery",
            "--batch",
            cfg.name + "_r1",
            "--output",
            str(recovery),
        ],
    )
    handoff.main()
    cfg2 = RunConfig(recovery / "run.local.json")
    command = cfg2.command(target / "provider.local.json")
    capsys.readouterr()
    monkeypatch.setattr(sys, "argv", ["run_batch", *command[3:], "--dry-run"])
    run_batch.main()
    renewed = json.loads(capsys.readouterr().out)["specification"]
    assert renewed["linked_acceptance"]["planned_unique_encounters"] == 1
    assert renewed["study_comparison"] == spec["study_comparison"] and renewed["formal_experiment"]
    assert renewed["linked_acceptance"]["counts_as_formal_experiment"]
    assert renewed["linked_acceptance"]["assignment_plan"]["kept_final_statuses"] == {"completed": case_count * 27 - 1}
    put(s.medication, {**study.read(s.medication), "extra-fiction": {}})
    monkeypatch.setattr(
        sys,
        "argv",
        [
            "twinhospital.handoff.run",
            "--config",
            str(target / "run.local.json"),
            "report",
            "--reference",
            str(s.primary),
            "--medication-reference",
            str(s.medication),
        ],
    )
    with pytest.raises(ValueError, match="original registered"):
        handoff.main()


AMENDMENT = "continuation_lock_release_v2"
FILES = batch_recovery.AMENDMENTS[AMENDMENT]["files"]


def install(root, manifest_path, files):
    """Install files in a release, fictional JSON text or given bytes, and list them in its manifest."""
    manifest = study.read(manifest_path) if manifest_path.exists() else {}
    for name, content in files.items():
        if isinstance(content, bytes):
            (root / name).parent.mkdir(parents=True, exist_ok=True)
            (root / name).write_bytes(content)
        else:
            put(root / name, content)
        manifest[name] = study.sha(root / name)
    put(manifest_path, manifest)
    return manifest


def registered_release_with_amendment_files(s):
    """Before registration: the fictional registered release also holds the amendment's files and one other source."""
    chain = s.plan.parent
    files = {study.code_path(name): f"registered {name}" for name in FILES if name != "study_registration.py"}
    manifest = install(
        study.REPOSITORY_ROOT,
        chain / "release_code_sha256.json",
        {**files, "src/twinhospital/handoff/run.py": "unchanged"},
    )
    receipt = study.read(chain / "release_receipt.json")
    put(
        chain / "release_receipt.json",
        {
            **receipt,
            "frozen_files": len(manifest),
            "tracked_code_manifest_sha256": study.sha(chain / "release_code_sha256.json"),
        },
    )
    return manifest


def install_amendment_release(s, tmp_path, changed=None, amendment=AMENDMENT):
    """A separately installed fictional release that changes the amendment's files and one document."""
    root, folder = tmp_path / "amend" / amendment, s.plan.parent / "amendments" / amendment
    files = {
        **{study.code_path(name): f"amended {name}" for name in FILES},
        "src/twinhospital/handoff/run.py": "unchanged",
        "docs/simulator.md": "fictional amendment notes",
        **(changed or {}),
    }
    manifest = install(root, folder / "release_code_sha256.json", files)
    archive = put(s.work / f"{amendment}-archive", "offline amendment archive")
    put(
        folder / "release_receipt.json",
        {
            "git_commit": "b" * 40,
            "release_root": str(root),
            "plan_sha256": study.sha(s.plan),
            "tracked_code_manifest": str(folder / "release_code_sha256.json"),
            "tracked_code_manifest_sha256": study.sha(folder / "release_code_sha256.json"),
            "archive": str(archive),
            "archive_sha256": study.sha(archive),
            "frozen_files": len(manifest),
        },
    )
    return root


def test_amendment_release_only_runs_declared_recovery(server, tmp_path, monkeypatch):
    from twinhospital.handoff.medication_name_results import require_same_comparison

    s = server
    registered_root = study.REPOSITORY_ROOT
    registered = registered_release_with_amendment_files(s)
    s.args.study_registration_sha256 = study.register(s.plan)
    source = {name: registered[study.code_path(name)] for name in FILES}
    original = deepcopy(s.spec)
    original["code_hashes"] = {**source, "run_batch.py": "3" * 64}
    study.bind(original, s.args, s.config)

    with pytest.raises(ValueError, match="from the amendment release"):
        study.register_amendment(s.plan, AMENDMENT)
    root = install_amendment_release(s, tmp_path, {"src/twinhospital/handoff/run.py": "patched"})
    monkeypatch.setattr(study, "REPOSITORY_ROOT", root)
    with pytest.raises(ValueError, match="beyond the amendment: src/twinhospital/handoff/run.py"):
        study.register_amendment(s.plan, AMENDMENT)
    target = s.plan.parent / "amendments" / AMENDMENT / study.AMENDMENT_DECLARATION
    assert not target.exists()
    install_amendment_release(s, tmp_path)
    checksum = study.register_amendment(s.plan, AMENDMENT)
    assert study.register_amendment(s.plan, AMENDMENT) == checksum
    record, pinned = study.pinned_amendment(s.plan, AMENDMENT)
    assert pinned == checksum and record["source_code_hashes"] == source
    assert sorted(record["changed_files"]) == sorted([*map(study.code_path, FILES), "docs/simulator.md"])
    assert study.read(s.plan.with_name("state.json"))["study_amendments"] == {AMENDMENT: checksum}
    chain = batch_chains.Chains(s.plan.parent.name, s.work, echo=False)
    monkeypatch.setattr(batch_chains, "REPOSITORY_ROOT", root)
    assert chain.load_plan(executing=True, recovery=True, amendment=AMENDMENT) == study.read(s.plan)
    assert chain.load_plan(executing=True, recovery=True) == study.read(s.plan)
    with pytest.raises(ValueError, match="prepared release"):
        chain.load_plan(executing=True)
    with pytest.raises(ValueError, match="pinned amendment"):
        chain.load_plan(executing=True, recovery=True, amendment="unregistered")
    amended = record["code_hashes"]

    def recovery(**declared):
        spec = deepcopy(s.spec)
        spec["batch"] += "_r1"
        spec["code_hashes"] = {**original["code_hashes"], **amended}
        spec["linked_acceptance"].update(
            version="linked_fixed_assignment_repeat_v1",
            planned_unique_encounters=2,
            assignment_plan={
                "version": batch_recovery.PLAN_VERSION,
                "code_amendment": {
                    "id": AMENDMENT,
                    "files": list(FILES),
                    "source_code_hashes": source,
                    "code_hashes": amended,
                    **declared,
                },
            },
        )
        return spec

    recovered = recovery()
    study.bind(recovered, s.args, s.config)
    release = record["amendment_release"]
    assert recovered["linked_acceptance"]["study_amendment"] == {
        "id": AMENDMENT,
        "sha256": checksum,
        "git_commit": "b" * 40,
        "archive_sha256": release["archive_sha256"],
        "code_manifest_sha256": release["code_manifest_sha256"],
    }
    assert recovered["study_comparison"] == original["study_comparison"] and recovered["formal_experiment"] is True
    batch_recovery.require_same_setup(original, recovered)
    native = NativePartitionPlan(s.plan)
    assert native.comparison_view(recovered)["code_hashes"] == original["code_hashes"]
    # A part whose last batch reran under the amendment merges with a part that needed no rerun, and with no other code.
    require_same_comparison(original, recovered, native)
    with pytest.raises(ValueError, match="code_hashes"):
        require_same_comparison(
            original, {**recovered, "code_hashes": {**recovered["code_hashes"], "run_batch.py": "4" * 64}}, native
        )

    # Outside the registered release only the recovery under the registered amendment may run.
    with pytest.raises(ValueError, match="Outside the registered release"):
        study.bind(deepcopy(s.spec), s.args, s.config)
    with pytest.raises(ValueError, match="differs from the registered amendment"):
        study.bind(recovery(code_hashes={**amended, "continuation.py": "9" * 64}), s.args, s.config)
    tampered = deepcopy(recovered)
    tampered["linked_acceptance"]["study_amendment"]["sha256"] = "0" * 64
    with pytest.raises(ValueError, match="registered study amendment"):
        native.comparison_view(tampered)
    monkeypatch.setattr(study, "REPOSITORY_ROOT", tmp_path / "elsewhere")
    with pytest.raises(ValueError, match="installed release"):
        study.bind(recovery(), s.args, s.config)
    monkeypatch.setattr(study, "REPOSITORY_ROOT", root)
    put(registered_root / "src/twinhospital/handoff/run.py", "changed after registration")
    with pytest.raises(ValueError, match="Installed source differs"):
        study.bind(recovery(), s.args, s.config)
    put(registered_root / "src/twinhospital/handoff/run.py", "unchanged")
    put(target, {**study.read(target), "rerun": "every assignment"})
    with pytest.raises(ValueError, match="declaration changed"):
        study.bind(recovery(), s.args, s.config)
    with pytest.raises(ValueError, match="declaration changed"):
        native.comparison_view(recovered)


def test_registered_amendment_recovery_through_the_normal_cli(server, tmp_path, monkeypatch, capsys):
    """plan-recovery --amendment and the runner's dry run from the amendment release, as the server runs them."""
    from twinhospital.handoff import run as handoff
    from twinhospital.linked import run_batch

    s = server
    target, registration, case_count = configured_part(
        s, monkeypatch, lambda: registered_release_with_amendment_files(s)
    )
    cfg = RunConfig(target / "run.local.json")
    command = cfg.command(target / "provider.local.json")
    capsys.readouterr()
    monkeypatch.setattr(sys, "argv", ["run_batch", *command[3:], "--dry-run"])
    run_batch.main()
    spec = json.loads(capsys.readouterr().out)["specification"]
    current = run_batch.code_fingerprint()
    assert spec["code_hashes"] == current
    # The registered run had the amendment's files at their registered hashes, and lost one assignment to the lock.
    registered = study.read(s.plan.parent / "release_code_sha256.json")
    spec["code_hashes"] = {**current, **{name: registered[study.code_path(name)] for name in FILES}}
    put(cfg.batch / "specification.json", spec)
    # The runner recorded the refused dispatch as a driver error, before the attempt saved a run.
    refusal = {
        "status": "driver_error",
        "error_type": "ValueError",
        "dispatch_number": 2,
        "attempt_number": 1,
        "failure_reason": batch_recovery.CONTINUATION_LOCK_REFUSAL,
    }
    profiles = spec["linked_acceptance"]["profiles"]
    indexed = [
        {
            "case_id": case["case_id"],
            "attempts": {
                p["label"]: {"config_id": p["config_id"], **(refusal if i == j == 0 else {"status": "completed"})}
                for j, p in enumerate(profiles)
            },
        }
        for i, case in enumerate(spec["cases"])
    ]
    put(
        cfg.batch / "batch_summary.json",
        {"batch": cfg.name, "cases": indexed, "native_observation": {"status": "closed"}},
    )

    # The study first registered continuation_lock_release_v1 from its own release, which never runs.
    first = "continuation_lock_release_v1"
    monkeypatch.setattr(study, "REPOSITORY_ROOT", install_amendment_release(s, tmp_path, amendment=first))
    first_checksum = study.register_amendment(s.plan, first)
    # The amendment release holds this checkout's code of the amendment's files.
    linked = Path(run_batch.__file__).parent
    root = install_amendment_release(
        s, tmp_path, {study.code_path(name): (linked / name).read_bytes() for name in FILES}
    )
    monkeypatch.setattr(study, "REPOSITORY_ROOT", root)
    checksum = study.register_amendment(s.plan, AMENDMENT)
    assert study.read(s.plan.with_name("state.json"))["study_amendments"] == {
        first: first_checksum,
        AMENDMENT: checksum,
    }
    recovery = s.work / "cli_amendment"
    monkeypatch.setattr(
        sys,
        "argv",
        [
            "twinhospital.handoff.run",
            "--config",
            str(target / "run.local.json"),
            "plan-recovery",
            "--batch",
            cfg.name + "_r1",
            "--output",
            str(recovery),
            "--amendment",
            AMENDMENT,
        ],
    )
    handoff.main()
    command = RunConfig(recovery / "run.local.json").command(target / "provider.local.json")
    capsys.readouterr()
    monkeypatch.setattr(sys, "argv", ["run_batch", *command[3:], "--dry-run"])
    run_batch.main()
    renewed = json.loads(capsys.readouterr().out)["specification"]
    design = renewed["linked_acceptance"]
    assert design["planned_unique_encounters"] == 1
    assert design["assignment_plan"]["rerun_reasons"] == {"amendment_rerun": 1}
    assert design["assignment_plan"]["assignments"][0]["source_status"] == "driver_error"
    assert design["assignment_plan"]["kept_final_statuses"] == {"completed": case_count * 27 - 1}
    assert design["study_amendment"]["sha256"] == checksum
    assert renewed["study_comparison"] == spec["study_comparison"] and renewed["formal_experiment"] is True
    assert NativePartitionPlan(s.plan).comparison_view(renewed)["code_hashes"] == spec["code_hashes"]

    # The model service stops before the rerun. The amendment batch's own recovery continues under the amendment.
    amended = RunConfig(recovery / "run.local.json")
    put(amended.batch / "specification.json", renewed)
    row = design["assignment_plan"]["assignments"][0]
    put(
        amended.batch / "batch_summary.json",
        {
            "batch": amended.name,
            "native_observation": {"status": "closed"},
            "cases": [
                {
                    "case_id": row["case_id"],
                    "attempts": {
                        row["profile"]: {"config_id": row["config_id"], "status": "not_run_provider_unavailable"}
                    },
                }
            ],
        },
    )
    follow_dir = s.work / "cli_amendment_follow"
    monkeypatch.setattr(
        sys,
        "argv",
        [
            "twinhospital.handoff.run",
            "--config",
            str(recovery / "run.local.json"),
            "plan-recovery",
            "--batch",
            cfg.name + "_r2",
            "--output",
            str(follow_dir),
        ],
    )
    handoff.main()
    command = RunConfig(follow_dir / "run.local.json").command(target / "provider.local.json")
    capsys.readouterr()
    monkeypatch.setattr(sys, "argv", ["run_batch", *command[3:], "--dry-run"])
    run_batch.main()
    follow = json.loads(capsys.readouterr().out)["specification"]
    assert follow["linked_acceptance"]["assignment_plan"]["rerun_reasons"] == {"not_started": 1}
    assert follow["linked_acceptance"]["study_amendment"]["sha256"] == checksum
    assert NativePartitionPlan(s.plan).comparison_view(follow)["code_hashes"] == spec["code_hashes"]
