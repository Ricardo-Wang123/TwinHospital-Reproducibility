"""Check, start, audit and report a frozen TwinHospital experiment.

An existing batch is never resumed or overwritten.
An interrupted ED comparison is closed, its OpenHIS instance reconciled if the batch left it quarantined
(native_reconcile.py), then a new recovery batch reruns only its assignments that never produced a final
result (linked/batch_recovery.py).
"""

from __future__ import annotations

import argparse
import fcntl
import json
import os
import re
import subprocess
import sys
import tempfile
import warnings
from collections import Counter
from datetime import UTC, datetime
from getpass import GetPassWarning, getpass
from hashlib import sha256
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit
from urllib.request import ProxyHandler, build_opener

from twinhospital.linked.native_his import isolated_port
from twinhospital.linked.scenario_design import DESIGNS
from twinhospital.linked.scenario_design import EMERGENCY_DESIGNS as ED_DESIGNS
from twinhospital.paths import DEPLOY_DIR, REPOSITORY_ROOT


def read(path: Path) -> Any:
    return json.loads(path.read_bytes())


class RunConfig:
    def __init__(self, path: Path) -> None:
        self.base = path.resolve().parent
        self.fields = read(path)
        self.mode = self.fields["mode"]
        if self.mode != "comparison":
            raise ValueError("Unsupported run mode.")
        self.his_interface = self.fields.get("his_interface", "native")
        if self.his_interface not in {"native", "fhir-r4"}:
            raise ValueError("Unsupported HIS interface.")
        self.name = self.fields["batch"]
        self.scenario_design = self.fields.get("scenario_design", DESIGNS[0])
        if self.fields.get("frozen_runtime"):
            raise ValueError("Frozen-runtime configurations are no longer supported.")
        if self.scenario_design not in DESIGNS:
            raise ValueError("Unsupported scenario design.")
        if "pharmacy_npc" in self.fields and (
            self.scenario_design != "emergency-v4" or type(self.fields["pharmacy_npc"]) is not bool
        ):
            raise ValueError("pharmacy_npc requires a boolean and emergency-v4")
        if not re.fullmatch("[A-Za-z0-9_-]{1,90}", self.name):
            raise ValueError("Invalid batch name.")
        port = isolated_port()
        self.his_url = self.fields.get("his_url", f"http://127.0.0.1:{port}/api/app")
        his = urlsplit(self.his_url)
        if (
            his.scheme != "http"
            or his.hostname != "127.0.0.1"
            or his.path != "/api/app"
            or his.username
            or his.query
            or his.fragment
            or his.port != port
        ):
            raise ValueError(f"The HIS URL must be http://127.0.0.1:{port}/api/app.")

    def path(self, key: str, default: Path | str | None = None) -> Path:
        value = self.fields.get(key, default)
        if value is None:
            raise ValueError(f"Missing private configuration field: {key}")
        return (self.base / Path(value).expanduser()).resolve()

    @property
    def batch(self) -> Path:
        return self.path("batches") / self.name

    @property
    def deploy(self) -> Path:
        return self.path("deploy", DEPLOY_DIR / "openhis-experiment")

    @property
    def runtime(self) -> Path:
        return REPOSITORY_ROOT

    @property
    def credentials(self) -> Path:
        return self.path("his_credentials", self.deploy / "runtime/accounts/credentials.json")

    def command(self, provider: Any) -> list[str]:
        command = [
            sys.executable,
            "-m",
            "twinhospital.linked.run_batch",
            "--manifest",
            self.path("manifest"),
            "--provider-config",
            provider,
            "--budget-ledger",
            self.path("ledger"),
            "--model-evidence",
            self.path("model_evidence"),
            "--batch",
            self.name,
            "--output",
            self.path("batches"),
            "--catalog",
            self.path("catalog", self.deploy / "catalog_mapping.json"),
            "--diagnosis-catalog",
            self.path("diagnosis_catalog", self.deploy / "diagnosis_mapping.json"),
            "--his-credentials",
            self.credentials,
            "--his-url",
            self.his_url,
            "--workers",
            str(self.fields.get("workers", 1)),
            "--close-prescription-loop",
        ]
        command += ["--scenario-design", self.scenario_design, "--his-interface", self.his_interface]
        if self.fields.get("pharmacy_npc") is False:
            command += ["--no-pharmacy-npc"]
        if self.fields.get("medication_names_only"):
            command += ["--medication-names-only"]
        if self.fields.get("prescribing_diagnosis"):
            command += ["--prescribing-diagnosis", self.fields["prescribing_diagnosis"]]
        if self.fields.get("verify_document_facts"):
            command += ["--verify-document-facts"]
        if self.fields.get("historical_examples"):
            command += [
                "--historical-examples",
                self.path("historical_examples"),
                "--history-library-sha256",
                self.fields["history_library_sha256"],
            ]
        if self.fields.get("uncapped") is True:
            command += ["--uncapped-budget"]
        command += [
            "--capture-native",
            "--observation-deploy",
            self.deploy,
            "--workflow-policy",
            self.path("workflow_policy"),
            "--acceptance-patients-per-disease",
            str(self.fields.get("patients_per_disease", 2)),
            "--acceptance-factorial",
        ]
        command += ["--mode", "linked-acceptance", "--reader-comparison", "--acceptance-attempts", "1"]
        if registration := self.fields.get("study_comparison"):
            command += [
                "--study-comparison",
                registration["declaration"],
                "--study-registration-sha256",
                registration["sha256"],
                "--study-part",
                registration["part"],
            ]
        else:
            command += ["--engineering-only"]
        if self.fields.get("assignment_plan"):
            command += ["--assignment-plan", self.path("assignment_plan")]
        if self.fields.get("quick"):
            command += ["--reader-quick"]
        return [str(x) for x in command]


def require_private_location(path: Path, message: str) -> None:
    """Accept a path outside the repository checkout, or inside it only where Git ignores it."""
    path = Path(path).resolve()
    if not path.is_relative_to(REPOSITORY_ROOT):
        return
    try:
        ignored = subprocess.run(["git", "-C", REPOSITORY_ROOT, "check-ignore", "--quiet", "--", path]).returncode == 0
    except OSError:
        ignored = False
    if not ignored:
        raise ValueError(message)


def save_key(path: Path) -> None:
    require_private_location(path, "Store the API key outside the checkout or in a Git-ignored path.")
    with warnings.catch_warnings():
        warnings.simplefilter("error", GetPassWarning)
        try:
            key = getpass("API key（输入不会显示）: ").strip()
        except GetPassWarning:
            raise ValueError("Use an interactive terminal for hidden API key entry.") from None
    if not key or any(c.isspace() for c in key):
        raise ValueError("Enter a single nonempty API key.")
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    with tempfile.NamedTemporaryFile(dir=path.parent, prefix=".key-", suffix=".key", delete=False, mode="w") as stream:
        tmp = Path(stream.name)
        stream.write(key + "\n")
    os.replace(tmp, path)
    print("API key saved locally with mode 0600.")


def require_private_file(path: Path) -> None:
    if not path.is_file() or path.stat().st_mode & 0o077:
        raise ValueError(f"A local file with mode 0600 is required: {path.name}")


def preflight(config: RunConfig, command: list[str], log_path: Path) -> dict[str, Any]:
    output = subprocess.run([*command, "--dry-run"], cwd=config.runtime, text=True, capture_output=True)
    if output.returncode:
        log_path.write_text(output.stderr, encoding="utf-8")
        raise ValueError(f"Runner preflight failed; see private log {log_path}.")
    receipt = json.loads(output.stdout)
    spec = receipt["specification"]
    result = {
        "batch": config.name,
        "mode": config.mode,
        "input_cases": len(spec["cases"]),
        "role_model": spec["models"]["role_model"],
        "tool_models": spec["models"]["tool_models"],
        "his_interface": config.his_interface,
        "new_model_calls": 0,
        "new_his_writes": 0,
    }
    if spec.get("linked_acceptance"):
        result["planned_encounters"] = spec["linked_acceptance"]["planned_unique_encounters"]
    print(json.dumps(result, ensure_ascii=False), flush=True)
    return spec


def verify_his(config: RunConfig) -> None:
    require_private_file(config.credentials)
    origin = config.his_url.removesuffix("/api/app")
    for path in ("/api/health", "/actuator/health"):
        try:
            with build_opener(ProxyHandler({})).open(origin + path, timeout=10) as response:
                payload = json.load(response)
                status = payload.get("status") or (payload.get("data") or {}).get("status")
                if response.status == 200 and status == "UP":
                    return
        except Exception:
            continue
    raise ValueError("The isolated OpenHIS health check did not return UP.")


def provision_his(config: RunConfig) -> None:
    manage = config.deploy / "manage.py"
    fixtures = [config.base / path for path in config.fields.get("native_fixtures", [])]
    if any(not path.is_file() for path in fixtures):
        raise ValueError("A configured native fixture is missing.")
    subprocess.run([sys.executable, manage, "up"], check=True)
    command = [sys.executable, manage, "provision"]
    for fixture in fixtures:
        command.extend(("--fixture", fixture))
    subprocess.run(command, check=True)
    from twinhospital.linked.native_observation import IsolatedObservationDB

    database = IsolatedObservationDB(config.deploy)
    installed = database.sql("SELECT to_regclass('th_observation_v1.control') IS NOT NULL;") == "t"
    if not installed or database.sql("SELECT count(*) FROM th_observation_v1.control WHERE singleton;") != "1":
        database.install()
    verify_his(config)


def verify_routes(
    config: RunConfig, provider: Any, provider_file: Path, receipt: Path, *, recover: bool = True
) -> None:
    from twinhospital.linked.provider import BudgetLedger

    models = list(dict.fromkeys([provider["role_model"], *provider["tool_models"].values()]))
    ledger = BudgetLedger(config.path("ledger"), cap_cny=None if config.fields.get("uncapped") is True else 1000)
    if ledger.summary()["new_requests_stopped"] and not ledger.summary()["provider_unavailable"]:
        raise ValueError("The cost ledger has a non-provider stop. Inspect it before launching.")
    command = [
        sys.executable,
        "-m",
        "twinhospital.tools.probe_linked_provider_recovery",
        "--config",
        str(provider_file),
        "--ledger",
        str(config.path("ledger")),
        "--model-evidence",
        str(config.path("model_evidence")),
        "--output",
        str(receipt),
        "--run-id",
        config.name + "-health",
    ]
    if config.fields.get("uncapped") is True:
        command += ["--uncapped-budget"]
    for model in models:
        command += ["--model", model]
    output = subprocess.run(command, cwd=config.runtime, capture_output=True, text=True)
    path = receipt / "summary.json"
    if not path.is_file():
        (receipt.parent / "probe-error.log").write_text(output.stderr, encoding="utf-8")
        raise ValueError("Provider probe did not finish. Inspect its private receipt folder.")
    report = read(path)
    rows = report["rows"]
    print(
        json.dumps(
            {
                "nonclinical_probes": [
                    {k: row[k] for k in ("model", "status", "http_status") if k in row} for row in rows
                ]
            },
            ensure_ascii=False,
        ),
        flush=True,
    )
    if output.returncode or len(rows) != len(models) or any(row["status"] != "completed" for row in rows):
        if any(row.get("http_status") == 401 for row in rows):
            raise ValueError("The provider rejected the API credential (HTTP 401). Dispatch is blocked.")
        raise ValueError("At least one configured model route failed. No cases were dispatched.")
    if recover and ledger.summary()["provider_unavailable"]:
        ledger.recover_provider(
            recovery_id=receipt.parent.name,
            config_sha256=sha256(provider_file.read_bytes()).hexdigest(),
            probes_by_model={row["model"]: row["request_id"] for row in rows},
            evidence={"probe_receipt_sha256": sha256(path.read_bytes()).hexdigest()},
            config=provider,
        )


def status(config: RunConfig) -> None:
    path = config.batch / "batch_summary.json"
    if not path.is_file():
        print(json.dumps({"batch": config.name, "status": "no_closed_summary"}))
        return
    report = read(path)
    rows = [r for case in report["cases"] for r in case.get("attempts", {}).values()]
    endpoint = "signed_ed_record_orders_and_disposition" if config.scenario_design in ED_DESIGNS else "verified_payment"
    if config.fields.get("medication_names_only"):
        from twinhospital.linked.medication_names import ENDPOINT

        endpoint = ENDPOINT
    print(
        json.dumps(
            {
                "batch": config.name,
                "assignment_statuses": dict(Counter(row["status"] for row in rows)),
                "runtime_native_complete": sum(row.get("native_complete") is True for row in rows),
                "stopped_provider": report.get("stopped_provider"),
                "native_observation_status": (report.get("native_observation") or {}).get("status"),
                "endpoint": endpoint,
            },
            ensure_ascii=False,
        )
    )


# Run-configuration paths that a recovery configuration reads from the source configuration.
# The budget ledger is shared, so the cost cap covers the source batch and all its recoveries.
SHARED_PATH_FIELDS = (
    "manifest",
    "provider_config",
    "key_file",
    "openhis_assets",
    "deploy",
    "his_credentials",
    "historical_examples",
    "development_manifest",
    "catalog",
    "diagnosis_catalog",
    "clinical_catalogue",
    "ledger",
)
# Each recovery batch writes its own model evidence, batches and launcher state.
FRESH_FIELDS = {"batches": "batches", "model_evidence": "model_calls", "launcher_state": "handoff_runs"}


def _write_preview_list(path: Path, rows: list[dict]) -> None:
    target = path.resolve()
    if target.is_relative_to(REPOSITORY_ROOT) or path.absolute().is_relative_to(REPOSITORY_ROOT):
        raise ValueError("Keep the private preview output outside the checkout.")
    # Publish a complete private file. An existing name (including a symlink) is never replaced.
    fd, temporary = tempfile.mkstemp(dir=target.parent)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as stream:
            os.fchmod(stream.fileno(), 0o600)
            json.dump(rows, stream, ensure_ascii=False, indent=2)
            stream.write("\n")
        os.link(temporary, path)
    finally:
        os.unlink(temporary)


def _preview_recovery(batch: Path, amendment: str | None, output: Path | None, release: Path | None) -> None:
    from twinhospital.linked.batch_recovery import preview_assignments
    from twinhospital.linked.outcomes import STATUS_RULES

    try:
        rows = sorted(preview_assignments(batch, amendment, release), key=lambda r: (r["case_id"], r["profile"]))
        pairs = [(r["case_id"], r["profile"]) for r in rows]
        payload = json.dumps(pairs, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
        counts = Counter(r["source_status"] if r["source_status"] in STATUS_RULES else "unknown" for r in rows)
        summary = {
            "source_statuses": counts,
            "recovery_reasons": Counter(r["recovery_reason"] for r in rows),
            "selected_assignments": len(rows),
            "selected_pairs_sha256": sha256(payload).hexdigest(),
        }
    except Exception:
        # A trace filename or a missing dictionary key can contain a case identifier.
        raise ValueError("Recovery preview refused. Check the source batch, amendment and release.") from None
    if output is not None:
        try:
            _write_preview_list(output, rows)
        except OSError:
            raise ValueError(
                "Cannot publish the private preview list. Use a new file in an existing directory."
            ) from None
    print(json.dumps(summary, sort_keys=True))


def plan_recovery(
    config: RunConfig,
    batch_name: str | None = None,
    output: Path | None = None,
    amendment: str | None = None,
    *,
    preview: bool = False,
    preview_output: Path | None = None,
    preview_release: Path | None = None,
) -> None:
    """Write a run configuration whose batch reruns the closed batch's unfinished assignments.

    With ``amendment``, the batch runs under that registered code change and also reruns the
    assignments the change could have altered.
    """
    from twinhospital.linked.batch_recovery import build_plan
    from twinhospital.linked.campaign import validate_window

    if (
        config.mode != "comparison"
        or config.scenario_design not in ED_DESIGNS
        or not config.fields.get("medication_names_only")
    ):
        raise ValueError("Recovery batches apply to ED medication-name comparisons.")
    if preview or preview_output is not None:
        return _preview_recovery(config.batch, amendment, preview_output, preview_release)
    if preview_release is not None:
        raise ValueError("--preview-release requires a preview.")
    if batch_name is None or output is None:
        raise ValueError("Give --batch and --output to prepare a recovery configuration.")
    if not re.fullmatch("[A-Za-z0-9_-]{1,90}", batch_name) or batch_name == config.name:
        raise ValueError("Give the recovery batch a new safe name.")
    plan = build_plan(config.batch, amendment=amendment)
    fields = {
        key: value
        for key, value in config.fields.items()
        if key not in {"launcher_state", "audit_output", "assignment_plan"}
    }
    if config.scenario_design == "emergency-v4":
        fields["pharmacy_npc"] = read(config.batch / "specification.json").get("pharmacy_npc", False)
    for key in SHARED_PATH_FIELDS:
        if key in fields:
            fields[key] = str(config.path(key))
    fields["native_fixtures"] = [
        str((config.base / Path(path).expanduser()).resolve()) for path in fields.get("native_fixtures", [])
    ]
    fields.update(
        FRESH_FIELDS, batch=batch_name, workflow_policy="workflow.local.json", assignment_plan="assignment_plan.json"
    )
    window = read(config.path("workflow_policy"))
    submission = window["submission_window"]
    length = datetime.fromisoformat(submission["closes_at"].replace("Z", "+00:00")) - datetime.fromisoformat(
        submission["opens_at"].replace("Z", "+00:00")
    )
    now = datetime.now(UTC)
    window["frozen_at"] = now.isoformat()
    submission.update(opens_at=now.isoformat(), closes_at=(now + length).isoformat())
    validate_window(window, workers=fields["workers"], now=now, scenario_design=config.scenario_design)
    target = output.resolve()
    require_private_location(
        target,
        "Keep the recovery configuration, which receives traces of credentialed "
        "cases, outside the checkout or in a Git-ignored path.",
    )
    target.mkdir(parents=True, mode=0o700)
    for name, value in (("workflow.local.json", window), ("assignment_plan.json", plan), ("run.local.json", fields)):
        (target / name).write_text(json.dumps(value, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    RunConfig(target / "run.local.json")
    print(
        json.dumps(
            {
                "recovery_config": str(target / "run.local.json"),
                "source_batch": config.name,
                "batch": batch_name,
                "rerun_assignments": plan["planned_assignments"],
                "rerun_reasons": plan["rerun_reasons"],
                "kept_final_statuses": plan["kept_final_statuses"],
                "seeded_intake_reports": len(plan["shared_intake_reports"]),
                "code_amendment": (plan.get("code_amendment") or {}).get("id"),
            },
            ensure_ascii=False,
        )
    )


def _run():
    os.umask(0o077)
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--config", type=Path, required=True)
    actions = parser.add_subparsers(dest="action", required=True)
    actions.add_parser("check", help="Validate inputs and recoverable assignments without case dispatch.")
    actions.add_parser("set-key", help="Save a key in the local configured 0600 file.")
    actions.add_parser("probe", help="Send nonclinical model health probes without provisioning or dispatch.")
    actions.add_parser("provision", help="Start isolated OpenHIS and apply this input bundle’s fixtures.")
    actions.add_parser("status", help="Show closed-batch counts without printing case data.")
    actions.add_parser(
        "close",
        help="Write the summary of a batch whose runner exited without one "
        "(power loss, crash or kill). Dispatches nothing.",
    )
    actions.add_parser(
        "reconcile",
        help="Release the OpenHIS instance a closed batch left quarantined, only when "
        "no unresolved request left a native effect. Dispatches nothing.",
    )
    recovery_parser = actions.add_parser(
        "plan-recovery",
        help="Prepare a new ED run configuration whose batch "
        "reruns the closed batch’s assignments that have no final result.",
    )
    recovery_parser.add_argument("--batch", help="Name of the new recovery batch.")
    recovery_parser.add_argument("--output", type=Path, help="New directory for the recovery run configuration.")
    recovery_parser.add_argument("--preview", action="store_true", help="Print selected counts and pair digest.")
    recovery_parser.add_argument(
        "--preview-output",
        type=Path,
        metavar="FILE",
        help="Also publish the selected assignment rows privately. Implies --preview.",
    )
    recovery_parser.add_argument(
        "--preview-release",
        type=Path,
        metavar="ROOT",
        help="Check amendment hashes against this frozen release during preview.",
    )
    from twinhospital.linked.batch_recovery import AMENDMENTS

    recovery_parser.add_argument(
        "--amendment",
        choices=sorted(AMENDMENTS),
        help="Run the recovery batch under this registered code change, and also rerun "
        "the assignments the change could have altered.",
    )
    launch = actions.add_parser("run", help="Preflight by default; use --execute to launch.")
    launch.add_argument("--execute", action="store_true")
    launch.add_argument("--no-pharmacy-npc", action="store_true", help="Disable post-closure dispensing in v4.")
    actions.add_parser("fulfil", help="Complete eligible pharmacy work for this batch's closed v4 encounters.")
    audit_parser = actions.add_parser(
        "audit", help="Check the closed batch; output stays local. An ED batch gets its report without a reference."
    )
    audit_parser.add_argument(
        "--observe-native",
        action="store_true",
        help="Also read the isolated OpenHIS instance and compare it with the recorded read-backs.",
    )
    report_parser = actions.add_parser(
        "report", help="Summarize the closed batch, scored against --reference if given."
    )
    report_parser.add_argument("--output", type=Path)
    report_parser.add_argument("--reference", type=Path, help="Private ED reference produced during case preparation.")
    report_parser.add_argument(
        "--medication-reference",
        type=Path,
        help="Clinician medication form (.xlsx or .json) used for medication-name scoring alongside --reference.",
    )
    report_parser.add_argument(
        "--partition-plan", type=Path, help="Frozen native SOAP comparison plan for a complete cross-endpoint merge."
    )
    report_parser.add_argument(
        "--merge",
        type=Path,
        action="append",
        metavar="CONFIG",
        help="Run configuration of another part of the same ED medication-name comparison, "
        "each with its own cases; repeat for each part. Needs --output.",
    )
    args = parser.parse_args()
    if args.action == "plan-recovery" and (args.preview or args.preview_output is not None):
        try:
            cfg = RunConfig(args.config)
        except Exception:
            raise ValueError("Cannot read the source run configuration for preview.") from None
        return plan_recovery(
            cfg,
            amendment=args.amendment,
            preview=True,
            preview_output=args.preview_output,
            preview_release=args.preview_release,
        )
    cfg = RunConfig(args.config)
    if (
        args.action == "close"
        and cfg.scenario_design == "emergency-v4"
        and (cfg.batch / "specification.json").is_file()
    ):
        cfg.fields["pharmacy_npc"] = read(cfg.batch / "specification.json").get("pharmacy_npc", False)
    if getattr(args, "no_pharmacy_npc", False):
        if cfg.scenario_design != "emergency-v4":
            raise ValueError("--no-pharmacy-npc requires emergency-v4")
        cfg.fields["pharmacy_npc"] = False
    if "openhis_assets" in cfg.fields:
        os.environ["TH_OPENHIS_ASSETS"] = str(cfg.path("openhis_assets"))
    if args.action == "provision":
        return provision_his(cfg)
    if args.action == "fulfil":
        from twinhospital.handoff.pharmacy_fulfilment import fulfil_batch

        return fulfil_batch(cfg)
    if args.action == "set-key":
        return save_key(cfg.path("key_file"))
    if args.action == "plan-recovery":
        return plan_recovery(
            cfg, args.batch, args.output, amendment=args.amendment, preview_release=args.preview_release
        )
    if args.action == "reconcile":
        from twinhospital.handoff.native_reconcile import reconcile

        return reconcile(cfg)
    if getattr(args, "partition_plan", None) and not getattr(args, "merge", None):
        raise ValueError("--partition-plan requires a merged report.")
    if getattr(args, "merge", None) and not (
        cfg.scenario_design in ED_DESIGNS and cfg.fields.get("medication_names_only")
    ):
        raise ValueError("--merge applies only to ED medication-name comparisons.")
    if cfg.scenario_design in ED_DESIGNS and args.action in {"audit", "report"}:
        if args.action == "audit" and args.observe_native:
            from twinhospital.handoff.ed_readback import verify_live

            verify_live(cfg)
        manifest = read(cfg.path("manifest"))
        med_ref = getattr(args, "medication_reference", None)
        if cfg.fields.get("medication_names_only"):
            from twinhospital.handoff.medication_name_results import (
                write_medication_name_report,
                write_merged_medication_name_report,
            )

            if getattr(args, "merge", None):
                if args.output is None:
                    raise ValueError("Give --output for a merged report, apart from each part's own results.")
                parts = [cfg, *(RunConfig(path) for path in args.merge)]
                if args.partition_plan:
                    from twinhospital.linked.native_partition import NativePartitionPlan

                    design = NativePartitionPlan(args.partition_plan).scenario_design
                    if any(part.scenario_design != design for part in parts):
                        raise ValueError("Every merged run configuration must match the partition plan's design.")
                return write_merged_medication_name_report(
                    [(part.batch, read(part.path("manifest"))["cases"]) for part in parts],
                    getattr(args, "reference", None),
                    args.output,
                    medication_reference_path=med_ref,
                    partition_plan=args.partition_plan,
                )
            return write_medication_name_report(
                cfg.batch,
                manifest["cases"],
                getattr(args, "reference", None),
                getattr(args, "output", None) or cfg.base / "ed_results",
                medication_reference_path=med_ref,
                workflow_audit=args.action == "audit",
            )
        raise ValueError("A v3 report requires a medication-name batch.")
    if args.action == "status":
        return status(cfg)
    live = args.action == "run" and args.execute
    state = cfg.path("launcher_state", cfg.path("ledger").parent / "handoff_runs")
    stamp = datetime.now(UTC).strftime("%Y%m%dT%H%M%S%fZ")
    session = state / f"{cfg.name}_{stamp}"
    session.mkdir(parents=True, exist_ok=False, mode=0o700)
    provider = read(cfg.path("provider_config"))
    provider["key_file"] = str(cfg.path("key_file"))
    provider_file = session / "provider.local.json"
    provider_file.write_text(json.dumps(provider, ensure_ascii=False) + "\n", encoding="utf-8")
    command = cfg.command(provider_file)
    if not live and args.action not in {"probe", "close"}:
        preflight(cfg, command, session / "preflight.log")
        return

    with (state / "dispatch.lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        if args.action == "probe":
            require_private_file(cfg.path("key_file"))
            return verify_routes(cfg, provider, provider_file, session / "probe", recover=False)
        if args.action == "close":
            if not cfg.batch.is_dir() or (cfg.batch / "batch_summary.json").exists():
                raise ValueError("Only an existing batch without a closing summary can be closed.")
            with (session / "close.log").open("x") as log:
                subprocess.run(
                    [*command, "--close-interrupted"], cwd=cfg.runtime, stdout=log, stderr=subprocess.STDOUT, check=True
                )
            print(f"Batch closed. Private log: {session / 'close.log'}", flush=True)
            return status(cfg)
        if cfg.batch.exists():
            raise ValueError(
                "Destination batch exists. Use a new audited recovery batch; never overwrite existing runs."
            )
        preflight(cfg, command, session / "preflight.log")
        require_private_file(cfg.path("key_file"))
        verify_his(cfg)
        from twinhospital.linked.campaign import admission_status
        from twinhospital.linked.native_observation import IsolatedObservationDB

        if admission_status(read(cfg.path("workflow_policy"))) != "open":
            raise ValueError("The configured dispatch window is not open.")
        db = IsolatedObservationDB(cfg.deploy)
        if db.sql("SELECT to_regclass('th_observation_v1.control') IS NOT NULL;") == "t":
            control = db.control()
            if control.get("session_id") or control.get("quarantined"):
                raise ValueError("Another observation session owns the instance, or it is quarantined.")
        verify_routes(cfg, provider, provider_file, session / "probe")
        print(f"Running the frozen batch. Private log: {session / 'execution.log'}", flush=True)
        with (session / "execution.log").open("x") as log:
            subprocess.run(command, cwd=cfg.runtime, stdout=log, stderr=subprocess.STDOUT, check=True)
        if not (cfg.batch / "batch_summary.json").is_file():
            raise ValueError("Batch closed without a summary; inspect its private log.")
        print(f"Batch summary: {cfg.batch / 'batch_summary.json'}", flush=True)


def main() -> Any:
    """Return the command result to Python callers and an exit status to console launchers."""
    if __name__ != "__main__" and Path(sys.argv[0]).stem != "twinhospital-run":
        return _run()
    try:
        _run()
    except (ValueError, OSError, subprocess.CalledProcessError) as error:
        print(f"{type(error).__name__}: {error}", file=sys.stderr)
        raise SystemExit(1)  # noqa: B904


if __name__ == "__main__":
    main()
