"""Prospective local registration of the 100-case ED server comparison."""

import hashlib
import json
import os
import re
import shutil
from collections import Counter
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, cast

from twinhospital.linked import batch_recovery, provider_profile
from twinhospital.linked.emergency import DESIGN_V3, SOAP_DESIGNS
from twinhospital.linked.linked_acceptance import GROUPS, READER_DESIGN_VERSION, linked_profiles
from twinhospital.linked.provider import check_data_policy
from twinhospital.paths import REPOSITORY_ROOT

VERSION = "twinhospital.ed-server-study/1"
DECLARATION = "study_comparison.json"
AMENDMENT_VERSION = "twinhospital.ed-server-study-amendment/1"
AMENDMENT_DECLARATION = "study_amendment.json"
REFS = {"primary_reference_sha256": "TH_REFERENCE", "medication_reference_sha256": "TH_MEDICATION_REFERENCE"}


def require(valid, message):
    if not valid:
        raise ValueError(message)


def sha(path):
    with Path(path).open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


def read(path):
    return json.loads(Path(path).read_bytes())


def require_installed(root, files, count):
    """The installed release under ``root`` holds exactly the bytes its frozen manifest lists."""
    root = Path(root)
    require(
        "src/twinhospital/linked/study_registration.py" in files
        and len(files) == count
        and all((root / f).resolve().is_relative_to(root.resolve()) and sha(root / f) == h for f, h in files.items()),
        "Installed source differs from its frozen release manifest.",
    )


def release_evidence(folder, plan, plan_hash, root=None):
    """The registered release: by default the one running this code. A recovery under a registered amendment
    checks the registered release where it is installed instead (``root``)."""
    root = REPOSITORY_ROOT if root is None else Path(root)
    receipt = read(folder / "release_receipt.json")
    prep = read(folder / "preparation_receipt.json")
    manifest = folder / "release_code_sha256.json"
    require(
        plan["release_root"] == receipt["release_root"] == str(root)
        and receipt["plan_sha256"] == prep["plan_sha256"] == plan_hash
        and re.fullmatch("[a-f0-9]{40}", receipt["git_commit"])
        and Path(receipt["tracked_code_manifest"]).resolve() == manifest
        and sha(manifest) == receipt["tracked_code_manifest_sha256"]
        and sha(receipt["archive"]) == receipt["archive_sha256"],
        "Release, preparation and installed checkout must match this frozen plan.",
    )
    require_installed(root, read(manifest), receipt["frozen_files"])
    counts = prep["at_preparation"]
    require(
        counts.get("new_parts", counts.get("new")) == len(plan["parts"])
        and counts["batch_folders"] == counts["native_instances"] == 0
        and prep["source_manifest_sha256"] == plan["source_manifest_sha256"] == sha(plan["manifest"]),
        "Preparation receipt must record a fresh comparison and the frozen source manifest.",
    )
    return {
        "git_commit": receipt["git_commit"],
        "code_manifest_sha256": sha(manifest),
        "release_receipt_sha256": sha(folder / "release_receipt.json"),
        "preparation_receipt_sha256": sha(folder / "preparation_receipt.json"),
    }


def population(plan, work):
    from twinhospital.handoff.physician_sheet import read_answers
    from twinhospital.tools.batch_chains import frozen_bundle, part_routes

    original = read(plan["manifest"])["cases"]
    source = {row["case_id"]: row for row in original}
    require(
        len(source) == len(original) == 100 and len(plan["parts"]) == 12,
        "Expected 100 ED cases and 12 native partitions.",
    )
    keys, patients, groups, routes = set(), set(), Counter(), Counter()
    ports = set()
    model_configuration = None
    endpoint_groups = Counter()
    for index, part in enumerate(plan["parts"], 1):
        name, route = part["part"], part["route"]
        require(
            name == f"p{index}"
            and part["first_batch"] == f"{plan['tag']}_{name}"
            and part["bundle"] == f"inputs-{plan['tag']}-{name}"
            and part["port"] not in ports,
            "Partition identities or native gateway assignments changed.",
        )
        ports.add(part["port"])
        folder = work / part["bundle"]
        base = part_routes([("p1", route["provider"], route["data_policy"])], 1)["p1"]
        profile = read(base["provider"])
        require(
            provider_profile.is_loopback(base["endpoint"])
            and provider_profile.is_explicit(profile)
            and profile.get("local_runtime") == "vllm",
            "The study requires an explicit endpoint-scoped local provider.",
        )
        settings = {key: value for key, value in profile.items() if key not in {"endpoint", "credential_scope"}}
        require(
            model_configuration is None or settings == model_configuration,
            "The four local replicas must have the same model and generation settings.",
        )
        model_configuration = settings
        policy = read(base["data_policy"])
        check_data_policy("mimic_derived", policy, base["endpoint"], formal=True)
        frozen = frozen_bundle(folder, base)
        require(
            all(part.get(key) == value for key, value in frozen.items()), "Partition inputs, profile or policy changed."
        )
        rows = read(folder / "manifest.json")["cases"]
        require(len(rows) == part["cases"], "Partition size changed.")
        for row in rows:
            cid, patient, group = row["case_id"], row["patient_key"], row["group"]
            require(
                cid in source
                and cid not in keys
                and patient
                and patient not in patients
                and row["data_kind"] == "mimic_derived"
                and group == source[cid]["group"]
                and (not source[cid].get("file_sha256") or source[cid]["file_sha256"] == row["file_sha256"]),
                "Each source patient and MIMIC-derived case must be present in exactly one partition.",
            )
            keys.add(cid)
            patients.add(patient)
            groups[group] += 1
            endpoint_groups[base["endpoint"], group] += 1
        routes[base["endpoint"]] += len(rows)
    require(
        keys == set(source)
        and groups == {g: 20 for g in GROUPS}
        and sorted(routes.values()) == [25] * 4
        and all(endpoint_groups[endpoint, group] == 5 for endpoint in routes for group in GROUPS),
        "The reported study requires the full 100-case crossing and four 25-case replicas.",
    )
    hashes = {}
    for key, var in REFS.items():
        path = Path(plan["environment"][var])
        raw = path.read_bytes()
        require(keys <= read_answers(path, content=raw).keys(), "Evaluation reference omits study cases.")
        hashes[key] = hashlib.sha256(raw).hexdigest()
    require(len(set(hashes.values())) == 2, "Two distinct ED evaluation references are required.")
    return hashes


def register(plan_path):
    from twinhospital.linked.native_partition import NativePartitionPlan
    from twinhospital.tools.batch_chains import Chains, write_json

    path = Path(plan_path).resolve()
    plan = read(path)
    work = Path(plan["environment"]["TH_WORK"]).resolve()
    chain = Chains(plan["tag"], work, echo=False)
    require(path == chain.dir / "plan.json", "Registration requires the native chain plan in its own workspace.")
    native = NativePartitionPlan(path)
    require(
        "--quick" not in plan["configure_options"]
        and Path(plan["environment"]["TH_NATIVE_BIN"]).resolve() == REPOSITORY_ROOT / "deploy/openhis-native/bin",
        "Registration requires the native server deployment and a full comparison.",
    )
    target = path.with_name(DECLARATION)
    with chain.locked_state() as state:
        require(
            set(state["parts"]) == set(native.parts)
            and all(
                st["state"] == "new"
                and not st.get("started")
                and not st.get("history")
                and not (work / native.parts[name]["first_batch"]).exists()
                for name, st in state["parts"].items()
            ),
            "Register before any formal batch or dispatch exists.",
        )
        evidence = release_evidence(chain.dir, plan, native.sha256)
        references = population(plan, work)
        record = {
            "version": VERSION,
            "plan_tag": plan["tag"],
            "scope": "prospectively_registered_server_workflow_comparison",
            "clinical_appropriateness": "requires_separate_blinded_clinical_review",
            "plan_sha256": native.sha256,
            # The original declaration format pins v3 through its plan hash.
            **({"scenario_design": native.scenario_design} if native.scenario_design != DESIGN_V3 else {}),
            **evidence,
            **references,
            "planned_cases": 100,
            "workflows_per_case": 27,
            "planned_assignments": 2700,
        }
        if target.exists():
            prior = read(target)
            require(
                {k: v for k, v in prior.items() if k != "registered_at_utc"} == record,
                "An existing prospective registration cannot be changed.",
            )
        else:
            require(not state.get("study_registration_sha256"), "The registered study declaration is missing.")
            record["registered_at_utc"] = datetime.now(UTC).isoformat()
            write_json(target, record)
        checksum = sha(target)
        require(state.get("study_registration_sha256", checksum) == checksum, "Registered declaration hash changed.")
        state["study_registration_sha256"] = checksum
    return checksum


def pin(plan_path, part, *, scenario_design=None):
    path = Path(plan_path).resolve()
    declaration = path.with_name(DECLARATION)
    state_file = path.with_name("state.json")
    checksum = read(state_file).get("study_registration_sha256") if state_file.exists() else None
    if not checksum and not declaration.exists():
        return None
    require(
        checksum and declaration.is_file() and sha(declaration) == checksum,
        "Registered study declaration or plan changed.",
    )
    record = read(declaration)
    require(record.get("plan_sha256") == sha(path), "Registered study declaration or plan changed.")
    if scenario_design is not None:
        require(record.get("scenario_design", DESIGN_V3) == scenario_design, "Registered study design differs.")
    return {"declaration": str(declaration), "sha256": checksum, "part": part}


# A registered code amendment lets recovery batches of the study run from a separately installed release. The
# registration stays as it was; the amendment record pins the new release and how it differs from the registered one.


def code_path(name):
    """The repository path of a file named as run_batch.code_fingerprint names it."""
    if name.startswith("src/twinhospital/"):
        return name
    return "src/twinhospital/" + name if name.startswith("agents/") else "src/twinhospital/linked/" + name


def amendment_folder(plan_path, amendment):
    require(re.fullmatch(r"[a-z0-9_]+", amendment or ""), "Invalid amendment name.")
    return Path(plan_path).resolve().with_name("amendments") / amendment


def amendment_release_evidence(folder, plan_hash):
    """The amendment release that runs this code, checked against its receipt, archive and manifest."""
    receipt = read(folder / "release_receipt.json")
    manifest = (folder / "release_code_sha256.json").resolve()
    require(
        receipt["release_root"] == str(REPOSITORY_ROOT)
        and receipt["plan_sha256"] == plan_hash
        and re.fullmatch("[a-f0-9]{40}", receipt["git_commit"])
        and Path(receipt["tracked_code_manifest"]).resolve() == manifest
        and sha(manifest) == receipt["tracked_code_manifest_sha256"]
        and sha(receipt["archive"]) == receipt["archive_sha256"],
        "Run the amendment from its installed release, with its own receipt, archive and manifest.",
    )
    require_installed(REPOSITORY_ROOT, read(manifest), receipt["frozen_files"])
    return {
        "release_root": str(REPOSITORY_ROOT),
        "git_commit": receipt["git_commit"],
        "archive_sha256": receipt["archive_sha256"],
        "code_manifest_sha256": sha(manifest),
        "release_receipt_sha256": sha(folder / "release_receipt.json"),
        "frozen_files": receipt["frozen_files"],
    }


def register_amendment(plan_path, amendment):
    """Declare that recovery batches of the registered study may run under a registered code amendment from the
    release that runs this code. The release may differ from the registered release only in the amendment's files,
    documentation and tests. The study registration itself never changes."""
    from twinhospital.linked.native_partition import NativePartitionPlan
    from twinhospital.tools.batch_chains import Chains, write_json

    path = Path(plan_path).resolve()
    plan = read(path)
    chain = Chains(plan["tag"], Path(plan["environment"]["TH_WORK"]).resolve(), echo=False)
    require(path == chain.dir / "plan.json", "Registration requires the native chain plan in its own workspace.")
    native = NativePartitionPlan(path)
    registration = pin(path, None)
    require(registration is not None, "Register the study before an amendment.")
    declaration = read(cast(dict[str, Any], registration)["declaration"])
    require(plan["release_root"] != str(REPOSITORY_ROOT), "Run the amendment registration from the amendment release.")
    registered = release_evidence(chain.dir, plan, native.sha256, root=Path(plan["release_root"]))
    require(all(declaration.get(k) == v for k, v in registered.items()), "Registered release or receipts changed.")
    rule = cast(dict[str, Any], batch_recovery.AMENDMENTS.get(amendment))
    require(rule is not None, f"Unknown code amendment: {amendment}")
    folder = amendment_folder(path, amendment)
    release = amendment_release_evidence(folder, native.sha256)
    before, after = read(chain.dir / "release_code_sha256.json"), read(folder / "release_code_sha256.json")
    declared = {code_path(name) for name in rule["files"]}
    changed = sorted(f for f in set(before) | set(after) if before.get(f) != after.get(f))
    outside = [f for f in changed if f not in declared and not f.endswith(".md") and not f.startswith("tests/")]
    require(
        not outside,
        "The amendment release differs from the registered release beyond the amendment: " + ", ".join(outside),
    )
    require(declared & set(changed), "The amendment release does not change the amendment files.")
    record = {
        "version": AMENDMENT_VERSION,
        "plan_tag": plan["tag"],
        "plan_sha256": native.sha256,
        "registration_sha256": cast(dict[str, Any], registration)["sha256"],
        "amendment": amendment,
        "change": rule["change"],
        "rerun": rule["rerun"],
        "files": list(rule["files"]),
        "source_code_hashes": {name: before.get(code_path(name)) for name in rule["files"]},
        "code_hashes": {name: after.get(code_path(name)) for name in rule["files"]},
        "registered_release": {key: declaration[key] for key in ("git_commit", "code_manifest_sha256")},
        "amendment_release": release,
        "changed_files": {f: {"registered": before.get(f), "amendment": after.get(f)} for f in changed},
    }
    target = folder / AMENDMENT_DECLARATION
    with chain.locked_state() as state:
        require(
            state.get("study_registration_sha256") == cast(dict[str, Any], registration)["sha256"],
            "Registered declaration hash changed.",
        )
        pinned = state.setdefault("study_amendments", {})
        if target.exists():
            prior = read(target)
            require(
                {k: v for k, v in prior.items() if k != "declared_at_utc"} == record,
                "An existing amendment declaration cannot be changed.",
            )
        else:
            require(amendment not in pinned, "The registered amendment declaration is missing.")
            record["declared_at_utc"] = datetime.now(UTC).isoformat()
            write_json(target, record)
        checksum = sha(target)
        require(pinned.get(amendment, checksum) == checksum, "Registered amendment declaration hash changed.")
        pinned[amendment] = checksum
    return checksum


def pinned_amendment(plan_path, amendment):
    """The registered amendment record and its pinned SHA-256."""
    path = Path(plan_path).resolve()
    target = amendment_folder(path, amendment) / AMENDMENT_DECLARATION
    state = read(path.with_name("state.json"))
    checksum = (state.get("study_amendments") or {}).get(amendment)
    require(
        checksum and target.is_file() and sha(target) == checksum,
        "The study amendment is not registered, or its declaration changed.",
    )
    record = read(target)
    require(
        record.get("version") == AMENDMENT_VERSION
        and record.get("amendment") == amendment
        and record.get("plan_sha256") == sha(path)
        and record.get("registration_sha256") == state.get("study_registration_sha256"),
        "The study amendment belongs to another plan or registration.",
    )
    return record, checksum


def _matches_amendment(declared, record):
    return (
        declared.get("files") == record["files"]
        and declared.get("source_code_hashes") == record["source_code_hashes"]
        and declared.get("code_hashes") == record["code_hashes"]
    )


def amendment_binding(plan_path, plan, spec):
    """None when this code runs from the registered release. Otherwise the registered amendment under which this
    recovery batch runs from its amendment release."""
    if plan["release_root"] == str(REPOSITORY_ROOT):
        return None
    declared = cast(
        dict[str, Any], ((spec.get("linked_acceptance") or {}).get("assignment_plan") or {}).get("code_amendment") or {}
    )
    require(
        batch_recovery.is_recovery(spec) and declared.get("id"),
        "Outside the registered release only a recovery batch under a registered code amendment may run.",
    )
    record, checksum = pinned_amendment(plan_path, declared["id"])
    release = amendment_release_evidence(amendment_folder(plan_path, declared["id"]), record["plan_sha256"])
    require(
        release == record["amendment_release"]
        and _matches_amendment(declared, record)
        and all((spec.get("code_hashes") or {}).get(k) == v for k, v in record["code_hashes"].items()),
        "The recovery plan, its code or its release differs from the registered amendment.",
    )
    return {
        "id": declared["id"],
        "sha256": checksum,
        **{key: release[key] for key in ("git_commit", "archive_sha256", "code_manifest_sha256")},
    }


def check_amendment(plan_path, spec):
    """A registered-study batch that ran under a code amendment carries its registered amendment record."""
    design = spec.get("linked_acceptance") or {}
    declared, named = (design.get("assignment_plan") or {}).get("code_amendment"), design.get("study_amendment")
    if declared is None and named is None:
        return
    require(
        declared is not None and named is not None,
        "A code amendment in the registered study requires its registered amendment record.",
    )
    record, checksum = pinned_amendment(plan_path, cast(dict[str, Any], declared)["id"])
    release = record["amendment_release"]
    require(
        named
        == {
            "id": cast(dict[str, Any], declared)["id"],
            "sha256": checksum,
            **{key: release[key] for key in ("git_commit", "archive_sha256", "code_manifest_sha256")},
        }
        and _matches_amendment(declared, record),
        "The batch amendment differs from the registered study amendment.",
    )


def validated_scope(spec):
    scope = spec.get("study_comparison")
    flag = spec.get("formal_experiment")
    design = spec.get("linked_acceptance", {})
    if not scope:
        require(
            flag is not True and design.get("counts_as_formal_experiment") is not True,
            "Formal study status requires a registered study provenance.",
        )
        return False
    require(
        flag is True
        and design.get("counts_as_formal_experiment") is True
        and scope.get("version") == VERSION
        and scope.get("plan_sha256") == (spec.get("native_partition") or {}).get("plan_sha256")
        and all(re.fullmatch("[0-9a-f]{64}", scope.get(k, "")) for k in ("plan_sha256", "registration_sha256", *REFS))
        and scope.get("planned_assignments") == 2700
        and scope.get("workflows_per_case") == 27
        and spec.get("scenario_design") in SOAP_DESIGNS
        and scope.get("scenario_design", DESIGN_V3) == spec["scenario_design"]
        and design.get("scenario_design", DESIGN_V3) == spec["scenario_design"]
        and design.get("factorial") is True
        and design.get("quick") is False
        and len(design.get("profiles", ())) == 27,
        "Formal flags and frozen study provenance disagree.",
    )
    return True


def check_report_references(spec, reference, medication_reference, *, workflow_audit=False):
    if validated_scope(spec):
        if workflow_audit and reference is None and medication_reference is None:
            return
        scope = spec["study_comparison"]
        require(
            all(
                raw is not None and hashlib.sha256(raw).hexdigest() == scope[key]
                for key, raw in zip(REFS, (reference, medication_reference), strict=True)
            ),
            "The study report requires both original registered evaluation references.",
        )


def check_archived_study(spec, batch, plan=None):
    """Authenticate study status against the registered plan before scoring an archived batch."""
    if validated_scope(spec):
        from twinhospital.linked.native_partition import NativePartitionPlan

        tag = spec["study_comparison"]["plan_tag"]
        require(isinstance(tag, str) and re.fullmatch(r"[a-z0-9_]+", tag), "Invalid registered plan tag.")
        path = Path(plan) if plan else Path(batch).resolve().parents[2] / "chains" / tag / "plan.json"
        NativePartitionPlan(path).comparison_view(spec)


def bind(spec, args, config):
    from twinhospital.linked.native_partition import NativePartitionPlan

    declaration = Path(args.study_comparison).resolve()
    path = declaration.with_name("plan.json")
    binding = pin(path, args.study_part)
    require(
        binding == {"declaration": str(declaration), "sha256": args.study_registration_sha256, "part": args.study_part},
        "Study command disagrees with its configuration and registration.",
    )
    plan = read(path)
    native = NativePartitionPlan(path)
    evidence = read(declaration)
    # A recovery under a registered amendment runs its code from the amendment release. The registered release must
    # still be installed unchanged, and its OpenHIS deployment and docker stand-in serve every batch of the study.
    amendment = amendment_binding(path, plan, spec)
    registered = Path(plan["release_root"])
    require(
        evidence.get("version") == VERSION
        and evidence["plan_sha256"] == native.sha256
        and all(
            evidence.get(k) == v for k, v in release_evidence(path.parent, plan, native.sha256, root=registered).items()
        )
        and all(evidence.get(k) == sha(plan["environment"][var]) for k, var in REFS.items()),
        "Registered release, plan or evaluation reference changed.",
    )
    env_plan, env_part = os.environ.get("TH_COMPARISON_PLAN"), os.environ.get("TH_COMPARISON_PART")
    require(
        not (env_plan or env_part) or (Path(env_plan or "").resolve() == path and env_part == args.study_part),
        "Another native partition is bound in the environment.",
    )
    part = native.parts[args.study_part]
    spec["native_partition"] = native.binding(spec, args.study_part)
    design = spec["linked_acceptance"]
    profiles = linked_profiles(config["tool_models"], factorial=True, scenario_design=native.scenario_design)[0]
    require(
        args.reader_comparison
        and not args.reader_quick
        and not args.engineering_only
        and args.his_interface in {"fhir-r4", "native"}
        and args.capture_native
        and args.close_prescription_loop
        and args.verify_document_facts
        and args.medication_names_only
        and args.prescribing_diagnosis == "own_assessment"
        and args.his_url == f"http://127.0.0.1:{part['port']}/api/app"
        and Path(args.observation_deploy).resolve() == (registered / "deploy/openhis-experiment").resolve()
        and Path(shutil.which("docker") or "/").resolve() == (registered / "deploy/openhis-native/bin/docker").resolve()
        and os.environ.get("TH_OPENHIS_PROJECT") == "twinhospital-exp-smoke-" + part["first_batch"].replace("_", "-")
        and os.environ.get("TH_OPENHIS_PORT") == str(part["port"])
        and (spec.get("native_observation") or {}).get("formal_window_frozen") is True
        and design.get("factorial") is True
        and design.get("max_attempts_per_unit") == 1
        and {p["label"] for p in design["profiles"]} == set(profiles)
        and all(c["data_kind"] == "mimic_derived" for c in spec["cases"]),
        "Formal comparison requires a full 27-profile native ED crossing on its frozen instance.",
    )
    recovery = batch_recovery.is_recovery(spec)
    require(
        (recovery and spec["batch"] != part["first_batch"])
        or (
            not recovery
            and spec["batch"] == part["first_batch"]
            and design["version"] == READER_DESIGN_VERSION
            and design["planned_unique_encounters"] == len(spec["cases"]) * 27
        ),
        "Formal study allows only the original crossing or its interrupted-assignment recovery.",
    )
    route = part["route"]
    require(
        sha(route["provider"]) == route["provider_sha256"]
        and sha(route["data_policy"]) == route["data_policy_sha256"]
        and {k: v for k, v in config.items() if k not in {"key_file", "data_policy"}} == read(route["provider"])
        and config.get("data_policy") == read(route["data_policy"]),
        "Configured provider or data policy changed.",
    )
    spec["study_comparison"] = {**evidence, "registration_sha256": cast(dict[str, Any], binding)["sha256"]}
    if amendment:
        design["study_amendment"] = amendment
    spec["formal_experiment"] = design["counts_as_formal_experiment"] = True
    validated_scope(spec)
    args.formal_experiment = True
