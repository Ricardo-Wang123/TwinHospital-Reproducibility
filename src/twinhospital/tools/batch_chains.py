#!/usr/bin/env python3
"""Run a whole ED comparison as several recovery chains, each part on its own native OpenHIS instance.

prepare splits a cohort manifest into parts and packs one bundle per part. start runs each part's first
batch with scripts/native_batch.sh and starts the watcher. Whenever a part's batch ends, the watcher closes
it if its runner exited, reconciles an OpenHIS instance the batch left quarantined, then plans, checks and
runs the next recovery batch (handoff.run plan-recovery), until every assignment of the part has a final
result. It holds a part for a person after an operator or budget stop, four provider stops in a row, two
batches in a row without a final result, a run that never began, or any refusal; release resumes it.

The tool reads only statuses, counts, stop codes, error lines of handoff.run and file existence from
batches. It prints and logs no case content.

Run from the repository root:  uv run python -m twinhospital.tools.batch_chains COMMAND TAG ...
State: $TH_WORK/chains/TAG/ holds plan.json (static) and state.json (per part: state, current batch, last
recovery index planned, hold, counters, release mark, amendment, pause and the ended batches).
Log: $TH_WORK/logs/TAG_chains.log.
"""

import argparse
import fcntl
import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import time
from collections import Counter
from collections.abc import Callable
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import UTC, datetime
from itertools import chain
from pathlib import Path
from typing import Any, cast
from urllib.error import HTTPError
from urllib.parse import urlsplit
from urllib.request import ProxyHandler, build_opener

from twinhospital.linked.emergency import DESIGN_V3, SOAP_DESIGNS
from twinhospital.paths import DEPLOY_DIR, PACKAGE_DIR, REPOSITORY_ROOT

MODULE = "twinhospital.tools.batch_chains"
RUNNER = "twinhospital.linked.run_batch"  # handoff.run.RunConfig.command
VERSION = "twinhospital.batch-chains/1"
TAG = re.compile(r"[a-z0-9_]+")
BATCH_NAME_LIMIT = 90  # handoff.run.RunConfig
PORTS = range(28082, 28200)  # native_his.isolated_port, for twinhospital-exp-smoke-* projects
REQUIRED_ENV = ("TH_WORK", "TH_OPENHIS_ASSETS", "TH_PROVIDER", "TH_DATA_POLICY", "TH_API_KEY_FILE")
# The docker stand-in's own settings are recorded too, so that every later watcher and run reaches the same instances.
OPTIONAL_ENV = (
    "TH_DIAGNOSIS_SQL",
    "TH_DIAGNOSIS_ROWS",
    "TH_REFERENCE",
    "TH_MEDICATION_REFERENCE",
    "TH_NATIVE_BIN",
    "TH_VLLM_URL",
    "TH_NATIVE_STATE",
    "TH_NATIVE_PGBIN",
    "TH_NATIVE_PG_USER",
    "TH_NATIVE_GATEWAY_USER",
    "TH_NATIVE_SYSTEM_PATH",
)
NOT_PATHS = frozenset(
    {"TH_NATIVE_SYSTEM_PATH", "TH_DIAGNOSIS_ROWS", "TH_VLLM_URL", "TH_NATIVE_PG_USER", "TH_NATIVE_GATEWAY_USER"}
)
SET_BY_WRAPPER = frozenset({"--batch", "--output", "--bundle", "--assets", "--provider", "--data-policy"})
SPLITS = ("interleave", "contiguous")
STOP_REASONS = ("implementation_repair", "user_stop", "resource_interruption")  # run_batch.operator_stop_request
ACTIVE = ("running", "ended", "waiting_provider", "waiting_reconcile")
PROVIDER_STOP_LIMIT = 4
NO_PROGRESS_LIMIT = 2
ERROR_LIMIT = 3
# Fixed texts of batch_recovery.build_plan and native_reconcile.no_native_effect that the watcher matches.
# tests/test_batch_chains.py checks that they still occur there.
RECONCILE_FIRST = "Reconcile them before recovery"
NOTHING_TO_RECOVER = "nothing to recover"
LATE_COMMIT = "for a late commit"


def utc_now():
    return datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


def read_json(path):
    return json.loads(Path(path).read_bytes())


def write_json(path, value):
    """Replace PATH atomically with VALUE as JSON, mode 0600."""
    path = Path(path)
    descriptor, temporary = tempfile.mkstemp(dir=path.parent, prefix=f".{path.name}.", suffix=".tmp")
    try:
        with os.fdopen(descriptor, "w", encoding="utf-8") as stream:
            json.dump(value, stream, ensure_ascii=False, indent=1)
            stream.write("\n")
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temporary, path)
        directory = os.open(path.parent, os.O_RDONLY | os.O_DIRECTORY)
        try:
            os.fsync(directory)
        finally:
            os.close(directory)
    except BaseException:
        Path(temporary).unlink(missing_ok=True)
        raise


def read_env(path):
    """The KEY=VALUE lines of an openhis.env as native_batch.sh writes it; a value may hold ':' or '='."""
    values = {}
    for line in Path(path).read_text(encoding="utf-8").splitlines():
        key, separator, value = line.partition("=")
        if separator and re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", key):
            values[key] = value
    return values


def absolute_paths(environment):
    fixed = {}
    for key, value in environment.items():
        if key in NOT_PATHS:
            fixed[key] = value
        elif key == "TH_DIAGNOSIS_SQL":
            fixed[key] = " ".join(os.path.abspath(item) for item in value.split())
        else:
            fixed[key] = os.path.abspath(value)
    return fixed


def part_routes(entries, parts):
    from twinhospital.linked import provider_profile
    from twinhospital.linked.contracts import digest

    routes = {}
    for name, provider_file, policy_file in entries:
        provider, policy = Path(provider_file).resolve(), Path(policy_file).resolve()
        if name in routes:
            raise ValueError("A part has more than one provider route.")
        profile_bytes, policy_bytes = provider.read_bytes(), policy.read_bytes()
        profile = json.loads(profile_bytes)
        if profile.get("api_protocol") == provider_profile.PROTOCOL or provider_profile.is_explicit(profile):
            provider_profile.validate(profile)
        endpoint = profile.get("endpoint")
        policy_record = json.loads(policy_bytes)
        if not isinstance(endpoint, str) or not endpoint or policy_record.get("endpoint") != endpoint:
            raise ValueError("The part policy does not name its provider endpoint.")
        routes[name] = {
            "provider": str(provider),
            "data_policy": str(policy),
            "endpoint": endpoint,
            "provider_sha256": hashlib.sha256(profile_bytes).hexdigest(),
            "data_policy_sha256": hashlib.sha256(policy_bytes).hexdigest(),
            "data_policy_hash": digest(policy_record),
        }
    if routes and set(routes) != {f"p{number}" for number in range(1, parts + 1)}:
        raise ValueError("Give exactly one provider route for every part.")
    return routes


def binds_study_inputs(plan, part):
    """Previously prepared routed v3 plans can have bundle hashes without a release root."""
    return bool(
        plan.get("scenario_design") in SOAP_DESIGNS
        and part
        and part.get("route")
        and (plan.get("release_root") or "bundle_receipt_sha256" in part)
    )


def frozen_bundle(folder, route):
    """Bind the exact per-case runtime inputs and endpoint policy provenance used by run_batch."""
    from twinhospital.linked.contracts import digest
    from twinhospital.linked.provider import check_data_policy

    manifest = (folder / "manifest.json").read_bytes()
    receipt = (folder / "bundle.json").read_bytes()
    rows = json.loads(manifest)["cases"]
    policy_bytes = Path(route["data_policy"]).read_bytes()
    if hashlib.sha256(policy_bytes).hexdigest() != route["data_policy_sha256"]:
        raise ValueError("The part policy changed during preparation.")
    policy = json.loads(policy_bytes)
    provenance = [
        check_data_policy(kind, policy, route["endpoint"].rstrip("/"))
        for kind in sorted({row["data_kind"] for row in rows})
    ]
    return {
        "bundle_manifest_sha256": hashlib.sha256(manifest).hexdigest(),
        "bundle_receipt_sha256": hashlib.sha256(receipt).hexdigest(),
        "runtime_case_set_sha256": digest(sorted((row["case_id"], row["runtime_input_hash"]) for row in rows)),
        "route": {**route, "data_policy_provenance_sha256": digest(provenance)},
    }


def design_options(design, options):
    """Accept the historical configure passthrough as well as the prepare option."""
    other = []
    choices = {design} if design else set()
    it = iter(options)
    for option in it:
        if option == "--scenario-design":
            choices.add(next(it, ""))
        elif option.startswith("--scenario-design="):
            choices.add(option.partition("=")[2])
        else:
            other.append(option)
    if not choices:
        return DESIGN_V3, other
    if len(choices) != 1 or not choices.issubset(SOAP_DESIGNS):
        raise ValueError("Give one ED scenario design for all parts.")
    return choices.pop(), other


def error_line(text):
    """The last exception line of a command's output, such as 'ValueError: ...', or None."""
    found = re.findall(r"[A-Za-z]+(?:Error|Exception)\b[^\n]{0,200}", text or "")
    return found[-1].strip() if found else None


def last_count(text, key):
    found = re.findall(r'"%s": (\d+)' % re.escape(key), text or "")  # noqa: UP031
    return int(found[-1]) if found else None


def planned_encounters(batch_root):
    """The assignments a batch started with, from its specification; None before its runner wrote one."""
    try:
        return int(read_json(Path(batch_root) / "specification.json")["linked_acceptance"]["planned_unique_encounters"])
    except (OSError, ValueError, KeyError, TypeError):
        return None


def stop_kind(summary):
    """(kind, operator reason code, halt code) of a batch summary."""
    halt = (summary.get("acceptance_progression_stop") or {}).get("reason_code")
    operator = summary.get("stopped_operator")
    if operator:
        return "operator", operator.get("reason_code") if isinstance(operator, dict) else None, halt
    if summary.get("stopped_budget"):
        return "budget", None, halt
    if summary.get("stopped_provider") or (summary.get("budget") or {}).get("provider_unavailable"):
        return "provider", None, halt
    return ("halt" if halt else "ended"), None, halt


def split_cases(rows, parts, how):
    """interleave: case i goes to part i mod N. contiguous: ranges whose sizes differ by at most one."""
    if how == "interleave":
        return [rows[k::parts] for k in range(parts)]
    size, extra = divmod(len(rows), parts)
    groups, start = [], 0
    for k in range(parts):
        end = start + size + (k < extra)
        groups.append(rows[start:end])
        start = end
    return groups


def bundle_matches(folder, expected):
    """Match the frozen sources, including revisions that keep the case ID."""
    try:
        rows = read_json(Path(folder) / "manifest.json")["cases"]
        return len(rows) == len(expected) and {r["case_id"]: r["file_sha256"] for r in rows} == expected
    except (OSError, ValueError, KeyError, TypeError):
        return False


def restrict(folder):
    """chmod -R go-rwx: symbolic links are left alone."""
    for root, directories, files in os.walk(folder):
        for name in (*directories, *files):
            path = Path(root, name)
            if not path.is_symlink():
                os.chmod(path, path.stat().st_mode & ~0o077)
    os.chmod(folder, Path(folder).stat().st_mode & ~0o077)


def module_index(argv):
    for index, item in enumerate(argv):
        if item == MODULE or Path(item).name == "batch_chains.py":
            return index
    return None


def runs_batch(argv, batch, wrappers=True):
    """True when ARGV works on BATCH: its runner or handoff.run on its configuration, or, with WRAPPERS,
    native_batch.sh or run-batch for it. A runner can outlive a wrapper or a handoff.run that was killed."""
    pairs = list(zip(argv, argv[1:]))  # noqa: B905
    if RUNNER in argv and ("--batch", batch) in pairs:
        return True
    if any(item.endswith(f"/{batch}/run.local.json") for item in argv):
        return True
    if not wrappers:
        return False
    if any(Path(item).name == "native_batch.sh" and following == batch for item, following in pairs):
        return True
    index = module_index(argv)
    return index is not None and argv[index + 1 : index + 2] == ["run-batch"] and argv[index + 3 : index + 4] == [batch]


def is_watcher(argv, tag):
    index = module_index(argv)
    return index is not None and argv[index + 1 : index + 3] == ["watch", tag]


def new_part(spec):
    return {
        "state": "new",
        "batch": spec["first_batch"],
        "last_index": 0,
        "started": None,
        "hold": None,
        "provider_stops": 0,
        "provider_counted": None,
        "no_progress": 0,
        "progress_counted": None,
        "errors": 0,
        "released": None,
        "amendment": None,
        "pause": None,
        "pid": None,
        "history": [],
    }


def set_aside(path):
    """Rename PATH, if it exists, to the first free name with .1, .2 ... before its suffix."""
    path = Path(path)
    if not path.exists():
        return None
    k = 1
    while (target := path.with_name(f"{path.stem}.{k}{path.suffix}")).exists():
        k += 1
    path.rename(target)
    return target


# Seams. Tests replace them; the defaults act on the host.


def run_command(argv, log, env):
    """Run ARGV from the repository root with stdout and stderr in LOG; return its exit status."""
    with open(log, "w", encoding="utf-8") as out:
        return subprocess.run(
            argv, cwd=REPOSITORY_ROOT, env=env, stdin=subprocess.DEVNULL, stdout=out, stderr=subprocess.STDOUT
        ).returncode


def launch_detached(argv, log, env, append=False):
    """Start ARGV from the repository root in its own session, with stdout and stderr in LOG."""
    with open(log, "a" if append else "w", encoding="utf-8") as out:
        return subprocess.Popen(
            argv,
            cwd=REPOSITORY_ROOT,
            env=env,
            stdin=subprocess.DEVNULL,
            stdout=out,
            stderr=subprocess.STDOUT,
            start_new_session=True,
        )


def live_processes():
    """The argument vectors of the host's processes. A zombie has an empty command line and is left out."""
    proc = Path("/proc")
    if not (proc / "self" / "cmdline").exists():
        raise ValueError("The chains read /proc; run them on Linux.")
    rows, me = [], str(os.getpid())
    for entry in os.scandir(proc):
        if not entry.name.isdigit() or entry.name == me:
            continue
        try:
            raw = Path(entry.path, "cmdline").read_bytes()
        except OSError:
            continue
        if raw:
            rows.append([item.decode(errors="replace") for item in raw.removesuffix(b"\0").split(b"\0")])
    return rows


def endpoint_answers(url):
    """True when GET URL/models answers 200 or 401 within 10 s."""
    try:
        with build_opener(ProxyHandler({})).open(url.rstrip("/") + "/models", timeout=10) as response:
            return response.status == 200
    except HTTPError as error:
        return error.code == 401
    except Exception:
        return False


def plan_dry_run(batch_root, amendment):
    """The recovery plan of an ended batch, made in-process. build_plan only reads."""
    from twinhospital.linked.batch_recovery import build_plan

    return build_plan(batch_root, amendment=amendment)


@dataclass
class Seams:
    call: Callable = run_command
    launch: Callable = launch_detached
    processes: Callable = live_processes
    endpoint_up: Callable = endpoint_answers
    dry_run: Callable = plan_dry_run
    sleep: Callable = time.sleep


class Chains:
    """The recovery chains of one tag: plan, state, log and the commands that act on them."""

    def __init__(self, tag, work=None, seams=None, echo=True):
        if not TAG.fullmatch(tag or ""):
            raise ValueError("A tag uses a-z, 0-9 and _ only.")
        work = work or os.environ.get("TH_WORK")
        if not work:
            raise ValueError("Set TH_WORK to the workspace.")
        self.tag, self.work = tag, Path(work).resolve()
        self.dir = self.work / "chains" / tag
        self.seams = seams or Seams()
        self.echo = echo
        self.handles = {}

    # Files, processes and environment

    def batch_root(self, batch):
        return self.work / batch / "batches" / batch

    def run_log(self, batch):
        return self.work / "logs" / f"{batch}_run.log"

    def load_plan(self, *, executing=False, recovery=False, amendment=None):
        path = self.dir / "plan.json"
        if not path.is_file():
            raise ValueError(f"No chains {self.tag} under {self.work}; run prepare first.")
        plan = read_json(path)
        if executing and plan.get("release_root") and Path(plan["release_root"]).resolve() != REPOSITORY_ROOT:
            if not recovery:
                raise ValueError("Run these chains from their prepared release directory.")
            # The recovery CLI and its detached children must all use the same registered
            # installation. The original deployment and per-part bindings stay in the plan.
            from twinhospital.linked import study_registration as study
            from twinhospital.linked.batch_recovery import AMENDMENTS, RESULT_SUPPLEMENT

            pinned = read_json(self.dir / "state.json").get("study_amendments", {})
            for name in pinned:
                if name not in AMENDMENTS or name == RESULT_SUPPLEMENT or (amendment and name != amendment):
                    continue
                record, _ = study.pinned_amendment(path, name)
                release = record["amendment_release"]
                if release["release_root"] != str(REPOSITORY_ROOT):
                    continue
                actual = study.amendment_release_evidence(study.amendment_folder(path, name), record["plan_sha256"])
                if release == actual:
                    return plan
            raise ValueError("Run recovery from the prepared release or its pinned amendment release.")
        return plan

    def environment(self, plan, spec=None, openhis=None):
        """Use the chain's recorded provider and native instance settings across shell sessions."""
        env = dict(os.environ)
        for key in (
            *REQUIRED_ENV,
            *OPTIONAL_ENV,
            "TH_OPENHIS_PROJECT",
            "TH_OPENHIS_PORT",
            "TH_SCENARIO_DESIGN",
            "TH_COMPARISON_PLAN",
            "TH_COMPARISON_PART",
        ):
            env.pop(key, None)
        env.update(plan["environment"])
        if spec and (route := spec.get("route")):
            env.update(
                TH_PROVIDER=route["provider"], TH_DATA_POLICY=route["data_policy"], TH_VLLM_URL=route["endpoint"]
            )
        if openhis is not None:
            local = read_env(openhis)
            project = "twinhospital-exp-smoke-" + cast(dict[str, Any], spec)["first_batch"].replace("_", "-")
            if (
                local.get("TH_OPENHIS_PROJECT") != project
                or local.get("TH_OPENHIS_PORT") != str(cast(dict[str, Any], spec)["port"])
                or any(k in local and local[k] != env.get(k) for k in (*REQUIRED_ENV, *OPTIONAL_ENV))
            ):
                raise ValueError("openhis.env differs from the planned instance or its recorded settings.")
            env.update(local)
        env["TH_SCENARIO_DESIGN"] = plan.get("scenario_design", DESIGN_V3)
        # A recovery wrapper is a new process. Recreate the binding from its own plan and part.
        env.pop("TH_COMPARISON_PLAN", None)
        env.pop("TH_COMPARISON_PART", None)
        if binds_study_inputs(plan, spec):
            env["TH_COMPARISON_PLAN"] = str(self.dir / "plan.json")
            env["TH_COMPARISON_PART"] = cast(dict[str, Any], spec)["part"]
        env["TZ"] = "Asia/Shanghai"
        return env

    def log(self, part, message):
        line = f"{utc_now()} {part}: {message}"
        try:
            path = self.work / "logs" / f"{self.tag}_chains.log"
            path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
            with open(path, "a", encoding="utf-8") as stream:
                stream.write(line + "\n")
        except OSError as error:
            print(f"{line} (log not written: {type(error).__name__})", file=sys.stderr)
        if self.echo:
            print(f"{part}: {message}")

    @contextmanager
    def locked_state(self):
        """state.json under the state lock, written back atomically if the block ends without an error."""
        with open(self.dir / "state.lock", "a") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            state = read_json(self.dir / "state.json")
            yield state
            state["updated_at"] = utc_now()
            write_json(self.dir / "state.json", state)

    def checkpoint(self, name, part):
        """Publish this part's intent before creating a batch or spawning its detached wrapper. Caller holds state.lock."""  # noqa: E501
        state = read_json(self.dir / "state.json")
        state["parts"][name] = part
        state["updated_at"] = utc_now()
        write_json(self.dir / "state.json", state)

    def launch_part(self, spec, part, batch, argv, env, started=None):
        before = dict(part)
        part.update(state="running", batch=batch, pid=None, hold=None, started=started, released=None, amendment=None)
        self.checkpoint(spec["part"], part)
        try:
            handle = self.seams.launch(argv, self.run_log(batch), env)
        except OSError:
            part.update(before)
            self.checkpoint(spec["part"], part)
            raise
        self.handles[batch] = handle
        part["pid"] = handle.pid

    def batch_running(self, batch, wrappers=True):
        return any(runs_batch(argv, batch, wrappers) for argv in self.seams.processes())

    def watcher_running(self):
        return any(is_watcher(argv, self.tag) for argv in self.seams.processes())

    def run_lines(self, batch):
        try:
            return self.run_log(batch).read_text(encoding="utf-8", errors="replace").splitlines()
        except OSError:
            return []

    def batch_done(self, batch):
        return any(line.startswith("BATCH_DONE") for line in self.run_lines(batch))

    def last_wrapper_line(self, batch):
        lines = self.run_lines(batch)
        marked = [line.strip() for line in lines if f"[{batch}]" in line]
        return marked[-1][:300] if marked else error_line("\n".join(lines)) or "no line of the wrapper"

    def start_error(self, batch):
        """Why a run ended before it began: the error line of its run --execute output, or the wrapper's last line."""
        try:
            text = (self.work / batch / "run.log").read_text(encoding="utf-8", errors="replace")
        except OSError:
            text = ""
        return error_line(text) or self.last_wrapper_line(batch)

    def endpoint(self, plan, spec=None):
        """The model endpoint that must answer before a part continues after a provider stop."""
        if spec and spec.get("route"):
            return spec["route"]["endpoint"].rstrip("/")
        env = plan["environment"]
        url = (env.get("TH_VLLM_URL") or "").rstrip("/")
        if url:
            # TH_VLLM_URL is the vLLM server root, as for native_load_sampler.py; the API lives under /v1.
            return url if urlsplit(url).path.endswith("/v1") else url + "/v1"
        return str(read_json(env["TH_PROVIDER"])["endpoint"]).rstrip("/")

    def handoff(self, plan, spec, batch, *args, log=None):
        """handoff.run on BATCH's configuration with the part's OpenHIS environment: (exit status, output)."""
        log = self.work / "logs" / f"{log or batch + '_' + args[0]}.log"
        try:
            env = self.environment(plan, spec, self.work / spec["first_batch"] / "openhis.env")
        except OSError as error:
            return 1, f"{type(error).__name__}: no openhis.env in {spec['first_batch']}"
        argv = [
            sys.executable,
            "-m",
            "twinhospital.handoff.run",
            "--config",
            str(self.work / batch / "run.local.json"),
            *args,
        ]
        status = self.seams.call(argv, log, env)
        try:
            return status, log.read_text(encoding="utf-8", errors="replace")
        except OSError:
            return status, ""

    # The watcher

    def hold(self, name, part, code, detail=None, note=None):
        part.update(
            state="held", errors=0, hold={"code": code, "detail": detail, "batch": part["batch"], "at": utc_now()}
        )
        self.log(name, f"{part['batch']} held: {code}" + (f" ({note})" if note else ""))

    def record(self, part, entry):
        history = part.setdefault("history", [])
        if history and history[-1]["batch"] == entry["batch"]:
            history[-1] = entry
        else:
            history.append(entry)

    def deliverable(self, pause):
        """True when a pending operator stop can reach its batch: the runner has created the batch root and has not
        yet written its summary."""
        if not pause or pause.get("delivered_at"):
            return False
        root = self.batch_root(pause["batch"])
        return root.is_dir() and not (root / "batch_summary.json").exists()

    def deliver_pause(self, name, part):
        """Write a pending operator stop once its batch's runner has created the batch root."""
        pause = part.get("pause")
        if not self.deliverable(pause):
            return False
        write_json(
            self.batch_root(pause["batch"]) / "operator_stop.json",
            {"version": "operator_stop_v1", "reason_code": pause["reason_code"], "requested_at": pause["requested_at"]},
        )
        pause["delivered_at"] = utc_now()
        self.log(name, f"operator stop ({pause['reason_code']}) requested for {pause['batch']}")
        return True

    def deliver_pending(self):
        try:
            parts = read_json(self.dir / "state.json")["parts"].values()
        except (OSError, ValueError, KeyError):
            return
        if any(self.deliverable(part.get("pause")) for part in parts):
            with self.locked_state() as state:
                for name, part in state["parts"].items():
                    self.deliver_pause(name, part)

    def tick(self):
        """Handle every part once, then reap finished children."""
        plan = self.load_plan(executing=True, recovery=True)
        for spec in plan["parts"]:
            name = spec["part"]
            with self.locked_state() as state:
                part = state["parts"][name]
                try:
                    self.handle(plan, spec, part)
                    part["errors"] = 0
                except Exception as error:  # a fault in one part holds that part only, after repeated ticks
                    part["errors"] = part.get("errors", 0) + 1
                    if part["errors"] >= ERROR_LIMIT:
                        self.hold(
                            name,
                            part,
                            "internal_error",
                            f"{type(error).__name__}: {str(error)[:200]}",
                            type(error).__name__,
                        )
                    else:
                        self.log(name, f"{type(error).__name__} while handling {part['batch']}; retried next tick")
        for batch, handle in list(self.handles.items()):
            if handle.poll() is not None:
                del self.handles[batch]

    def handle(self, plan, spec, part):
        name = spec["part"]
        self.deliver_pause(name, part)
        if part["state"] in ("new", "held", "done"):
            return
        batch = part["batch"]
        newly_ended = part["state"] == "running"
        if newly_ended:
            done = self.batch_done(batch)
            # After BATCH_DONE only a runner that outlived its handoff.run counts; the wrapper is exiting.
            if self.batch_running(batch, wrappers=not done):
                return
            if not done and not self.batch_done(batch):  # The wrapper may have printed BATCH_DONE as it exited.
                return self.hold(name, part, "wrapper_exited", self.last_wrapper_line(batch))
            part["state"] = "ended"
        self.handle_ended(plan, spec, part, newly_ended)

    def handle_ended(self, plan, spec, part, newly_ended):
        name, batch = spec["part"], part["batch"]
        root = self.batch_root(batch)
        summary_path = root / "batch_summary.json"
        # 1. A run that never began left no batch root; a runner that exited left no summary.
        if not summary_path.is_file():
            if not root.is_dir():
                if part.get("released") == batch:
                    return self.restart(plan, spec, part)
                return self.hold(name, part, "run_not_started", self.start_error(batch))
            if not newly_ended and self.batch_running(batch, wrappers=False):
                return  # close would end a batch whose runner still works.
            status, output = self.handoff(plan, spec, batch, "close")
            if status or not summary_path.is_file():
                return self.hold(name, part, "close_failed", error_line(output) or f"close exit={status}")
            self.log(name, f"{batch} closed after a runner exit")
        # 2. How the batch stopped.
        wrapper = "\n".join(self.run_lines(batch))
        part.setdefault("output_codes", {})[batch] = {
            stage: int(code)
            for stage, code in re.findall(rf"\[{re.escape(batch)}\] (audit|report) exit=(-?[0-9]+)\b", wrapper)
        }
        kind, reason, halt = stop_kind(read_json(summary_path))
        if newly_ended:
            self.log(
                name,
                f"{batch} ended ({kind}" + (f" {reason}" if reason else "") + (f", halt {halt}" if halt else "") + ")",
            )
        released = part.get("released") == batch
        if kind == "operator" and not released:
            return self.hold(name, part, "operator_stop", reason, reason)
        if part.get("pause"):
            return self.hold(name, part, "paused", part["pause"]["reason_code"], part["pause"]["reason_code"])
        if kind == "budget" and not released:
            return self.hold(name, part, "budget_stop")
        if kind == "provider":
            if not self.seams.endpoint_up(self.endpoint(plan, spec)):
                if part["state"] != "waiting_provider":
                    self.log(name, "waiting for the model endpoint")
                part["state"] = "waiting_provider"
                return
            if part["state"] == "waiting_provider":
                self.log(name, "the model endpoint answers")
            if part.get("provider_counted") != batch:
                part["provider_stops"] = part.get("provider_stops", 0) + 1
                part["provider_counted"] = batch
            if part["provider_stops"] >= PROVIDER_STOP_LIMIT:
                return self.hold(
                    name,
                    part,
                    "provider_stops_repeated",
                    str(part["provider_stops"]),
                    f"{part['provider_stops']} in a row",
                )
        else:
            part["provider_stops"] = 0
        # 3. The recovery plan, after reconciling an instance the batch left quarantined.
        amendment = part.get("amendment")
        outcome, value = self.dry_run(root, amendment)
        if outcome == "reconcile":
            status, output = self.handoff(plan, spec, batch, "reconcile")
            if status == 0:
                done = json_line(output)
                self.log(
                    name,
                    f"{batch} reconciled: {done.get('reconciled_requests', '?')} requests, "
                    f"operations {', '.join(done.get('operations') or []) or '-'}",
                )
                outcome, value = self.dry_run(root, amendment)
            elif LATE_COMMIT in output:
                if part["state"] != "waiting_reconcile":
                    self.log(name, f"{batch} left OpenHIS quarantined; waiting for a late commit before reconciliation")
                part["state"] = "waiting_reconcile"
                return
            else:
                return self.hold(name, part, "reconcile_refused", error_line(output) or f"reconcile exit={status}")
            if outcome == "reconcile":
                return self.hold(name, part, "reconcile_refused", "the batch is still unresolved after reconciliation")
        if outcome == "refused":
            return self.hold(name, part, "plan_refused", value, cast(str, value).split(":", 1)[0])
        started = planned_encounters(root)
        left = 0 if outcome == "done" else value
        self.record(part, {"batch": batch, "started": started, "kind": kind, "halt": halt, "left": left})
        if outcome == "done":
            part.update(state="done", hold=None, amendment=None, released=None, pause=None)
            self.log(name, "every planned assignment has a final result; part finished")
            return
        self.log(
            name, f"{batch}: {left} of {started if started is not None else '?'} assignments without a final result"
        )
        # 4. Progress.
        if amendment is None and started is not None and cast(int, left) >= started:
            if part.get("progress_counted") != batch:
                part["no_progress"] = part.get("no_progress", 0) + 1
                part["progress_counted"] = batch
            if part["no_progress"] >= NO_PROGRESS_LIMIT:
                return self.hold(
                    name,
                    part,
                    "no_progress",
                    str(part["no_progress"]),
                    f"{part['no_progress']} batches in a row without a final result",
                )
        else:
            part["no_progress"] = 0
        # 5. The next batch.
        self.start_next(plan, spec, part, amendment, left)

    def dry_run(self, root, amendment):
        """('plan', assignments) | ('done', None) | ('reconcile', None) | ('refused', detail)."""
        try:
            plan = self.seams.dry_run(root, amendment)
        except ValueError as error:
            message = str(error)
            if RECONCILE_FIRST in message:
                return "reconcile", None
            if NOTHING_TO_RECOVER in message:
                return "done", None
            return "refused", f"{type(error).__name__}: {message[:200]}"
        except Exception as error:
            return "refused", f"{type(error).__name__}: {str(error)[:200]}"
        return "plan", int(plan["planned_assignments"])

    def start_next(self, plan, spec, part, amendment, left):
        name, batch = spec["part"], part["batch"]
        index = part.get("last_index", 0) + 1
        following = f"{self.tag}_{name}_r{index}"
        target = self.work / following
        if target.exists():
            return self.hold(name, part, "next_batch_exists", f"{following} exists")
        args = ["plan-recovery", "--batch", following, "--output", str(target)]
        if amendment:
            args += ["--amendment", amendment]
        # A crash during planning can leave an incomplete directory. Reserve its index before the command.
        part["last_index"] = index
        self.checkpoint(name, part)
        status, output = self.handoff(plan, spec, batch, *args, log=f"{following}_plan")
        if status:
            if not target.exists():
                part["last_index"] = index - 1
            return self.hold(name, part, "plan_recovery_failed", error_line(output) or f"plan-recovery exit={status}")
        try:
            os.chmod(target, 0o700)
            shutil.copyfile(self.work / spec["first_batch"] / "openhis.env", target / "openhis.env")
            os.chmod(target / "openhis.env", 0o600)
        except OSError as error:
            return self.hold(name, part, "plan_recovery_failed", f"{type(error).__name__}: {str(error)[:200]}")
        status, output = self.handoff(plan, spec, following, "check", log=f"{following}_check")
        if status:
            return self.hold(name, part, "check_failed", error_line(output) or f"check exit={status}")
        planned = last_count(output, "planned_encounters")
        try:
            self.launch_part(
                spec,
                part,
                following,
                [sys.executable, "-m", MODULE, "run-batch", self.tag, following],
                self.environment(plan, spec),
                planned if planned is not None else left,
            )
        except OSError as error:
            return self.hold(name, part, "launch_failed", f"{type(error).__name__}: {str(error)[:200]}")
        self.log(
            name,
            f"started {following} ({part['started']} assignments"
            + (f", amendment {amendment}" if amendment else "")
            + ")",
        )

    def restart(self, plan, spec, part):
        """Start a released batch whose run never began.

        A recovery batch is planned again from its source batch under the next index. Its own plan stays unused,
        because the dispatch window that plan-recovery gave it may have closed. A first batch runs again: with
        run-batch if native_batch.sh reached its run, or with native_batch.sh once a person removed its folder.
        """
        name, batch = spec["part"], part["batch"]
        if batch != spec["first_batch"]:
            source = part["history"][-1]["batch"]
            part.update(batch=source, released=source)
            self.log(name, f"{batch} never ran; planning again from {source}")
            return self.handle_ended(plan, spec, part, False)
        folder = self.work / batch
        if folder.exists() and not (folder / ".run_started").exists():
            return self.hold(
                name,
                part,
                "run_not_started",
                f"{batch} stopped before its run; remove its folder and its OpenHIS project, then release the part",
            )
        set_aside(self.run_log(batch))  # The new run's log must not hold the old BATCH_DONE.
        try:
            if folder.exists():
                self.launch_part(
                    spec,
                    part,
                    batch,
                    [sys.executable, "-m", MODULE, "run-batch", self.tag, batch],
                    self.environment(plan, spec),
                    part.get("started"),
                )
            else:
                self.launch_first(plan, spec, part)
        except OSError as error:
            return self.hold(name, part, "launch_failed", f"{type(error).__name__}: {str(error)[:200]}")
        self.log(name, f"started {batch} again")

    def launch_first(self, plan, spec, part):
        """Run the part's first batch with native_batch.sh, which configures and provisions its instance first."""
        if binds_study_inputs(plan, spec):
            if hashlib.sha256(Path(plan["manifest"]).read_bytes()).hexdigest() != plan["source_manifest_sha256"]:
                raise ValueError("The source manifest changed since preparation.")
            folder = self.work / spec["bundle"]
            for filename, key in [
                ("manifest.json", "bundle_manifest_sha256"),
                ("bundle.json", "bundle_receipt_sha256"),
            ]:
                if hashlib.sha256((folder / filename).read_bytes()).hexdigest() != spec[key]:
                    raise ValueError("The part bundle changed since preparation.")
        if route := spec.get("route"):
            for key in ("provider", "data_policy"):
                if hashlib.sha256(Path(route[key]).read_bytes()).hexdigest() != route[key + "_sha256"]:
                    raise ValueError("The prepared provider or data policy changed before the first launch.")
        env = self.environment(plan, spec)
        env["TH_REPO"] = str(REPOSITORY_ROOT)
        argv = [
            "bash",
            "scripts/native_batch.sh",
            spec["first_batch"],
            str(spec["port"]),
            spec["bundle"],
            *plan["configure_options"],
        ]
        self.launch_part(spec, part, spec["first_batch"], argv, env)

    def wait(self, interval):
        """Sleep until the next tick, delivering pending pauses and leaving early on a stop request."""
        deadline = time.monotonic() + interval
        while (remaining := deadline - time.monotonic()) > 0:
            self.seams.sleep(min(5.0, remaining))
            if (self.dir / "stop").exists():
                return
            self.deliver_pending()

    def watch(self, interval=60):
        self.load_plan(executing=True, recovery=True)
        try:
            self.seams.processes()
        except ValueError as error:
            print(error)
            return 1
        with open(self.dir / "watch.lock", "a") as lock:
            try:
                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                print(f"Another watcher runs for {self.tag}.")
                return 1
            self.log("all", f"watcher started (pid {os.getpid()})")
            while True:
                if not (self.dir / "stop").exists():
                    self.tick()
                if (self.dir / "stop").exists():
                    (self.dir / "stop").unlink(missing_ok=True)
                    self.log("all", "stop requested; watcher exits, running batches continue")
                    return 0
                parts = read_json(self.dir / "state.json")["parts"]
                if not any(part["state"] in ACTIVE for part in parts.values()):
                    if all(part["state"] == "done" for part in parts.values()):
                        self.log("all", "all parts finished")
                    else:
                        self.log(
                            "all",
                            "no active part; watcher exits ("
                            + ", ".join(
                                f"{key} {part['state']}" for key, part in parts.items() if part["state"] != "done"
                            )
                            + ")",
                        )
                    return 0
                self.wait(interval)

    def ensure_watcher(self, interval=60):
        if self.watcher_running():
            print(f"A watcher runs for {self.tag}.")
            return None
        # No watcher runs, so a stop request left here was meant for one that has ended.
        (self.dir / "stop").unlink(missing_ok=True)
        (self.work / "logs").mkdir(mode=0o700, parents=True, exist_ok=True)
        handle = self.seams.launch(
            [sys.executable, "-m", MODULE, "watch", self.tag, "--interval", str(interval)],
            self.work / "logs" / f"{self.tag}_watch.log",
            self.environment(self.load_plan()),
            append=True,
        )
        print(f"Watcher started for {self.tag} (pid {handle.pid}).")
        return handle

    # Commands

    def prepare(
        self,
        manifest,
        parts,
        first_port,
        inherit=None,
        split="interleave",
        options=(),
        routes=(),
        scenario_design=None,
        release_root=None,
    ):
        # Prepare checks ports across tags. Keep the check and the published plan under one workspace lock.
        chain_dir = self.work / "chains"
        chain_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
        with (chain_dir / "prepare.lock").open("a") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            return self._prepare(
                manifest, parts, first_port, inherit, split, options, routes, scenario_design, release_root
            )

    def _prepare(self, manifest, parts, first_port, inherit, split, options, routes, scenario_design, release_root):
        options = list(options)
        design, configure_options = design_options(scenario_design, options)
        # An explicit design historically opted a routed part into native partition binding.
        bind_partition = release_root is not None or scenario_design is not None or configure_options != options
        routes = part_routes(routes, parts)
        environment = {key: os.environ[key] for key in (*REQUIRED_ENV, *OPTIONAL_ENV) if os.environ.get(key)}
        required = [key for key in REQUIRED_ENV if not routes or key not in ("TH_PROVIDER", "TH_DATA_POLICY")]
        if routes:
            for key in ("TH_PROVIDER", "TH_DATA_POLICY", "TH_VLLM_URL"):
                environment.pop(key, None)
        missing = [key for key in required if key not in environment]
        if missing:
            raise ValueError("Set " + ", ".join(missing) + " as for native_batch.sh.")
        if "TH_DIAGNOSIS_SQL" in environment and "TH_DIAGNOSIS_ROWS" not in environment:
            raise ValueError("Set TH_DIAGNOSIS_ROWS with TH_DIAGNOSIS_SQL.")
        environment = absolute_paths(environment)
        if Path(environment["TH_WORK"]).resolve() != self.work:
            raise ValueError("TH_WORK differs from the workspace of these chains.")
        for key in required:
            if key == "TH_WORK":
                continue
            if not Path(environment[key]).exists():
                raise ValueError(f"{key} names no existing path.")
        if split not in SPLITS:
            raise ValueError("Split the cases by interleave or contiguous.")
        if parts < 1:
            raise ValueError("Use at least one part.")
        longest = f"{self.tag}_p{parts}_r999"
        if len(longest) > BATCH_NAME_LIMIT:
            raise ValueError(f"The tag is too long: {longest} would exceed {BATCH_NAME_LIMIT} characters.")
        ports = range(first_port, first_port + parts)
        if ports[0] not in PORTS or ports[-1] not in PORTS:
            raise ValueError(f"Ports {ports[0]}-{ports[-1]} must lie in {PORTS[0]}-{PORTS[-1]}.")
        if (self.dir / "plan.json").exists():
            raise ValueError(f"Chains {self.tag} are already prepared.")
        for other in sorted((self.work / "chains").glob("*/plan.json")):
            taken = sorted({row["port"] for row in read_json(other)["parts"]} & set(ports))
            if taken and other.parent.name != self.tag:
                raise ValueError(f"Port {taken[0]} belongs to chains {other.parent.name}.")
        if SET_BY_WRAPPER & {option.split("=", 1)[0] for option in configure_options}:
            raise ValueError("native_batch.sh sets " + ", ".join(sorted(SET_BY_WRAPPER)) + " itself.")
        for k in range(1, parts + 1):
            if (self.work / f"{self.tag}_p{k}").exists():
                raise ValueError(f"{self.tag}_p{k} exists; use a new tag.")
        manifest = Path(manifest).resolve()
        source_manifest = manifest.read_bytes()
        rows = json.loads(source_manifest)["cases"]
        if len({row["case_id"] for row in rows}) != len(rows):
            raise ValueError("A case appears more than once in the input manifest.")
        if len(rows) < parts:
            raise ValueError(f"The manifest has {len(rows)} cases, fewer than {parts} parts.")
        if inherit is not None:
            inherit = Path(inherit).resolve()
            if not inherit.is_dir():
                raise ValueError("--inherit-native names no bundle folder.")
        for folder in (self.work / "logs", self.work / "chains", self.dir):
            folder.mkdir(mode=0o700, parents=True, exist_ok=True)
            os.chmod(folder, 0o700)
        plan_parts = []
        for k, members in enumerate(split_cases(rows, parts, split), 1):
            name, bundle = f"p{k}", f"inputs-{self.tag}-p{k}"
            target, ids = self.work / bundle, [row["case_id"] for row in members]
            expected = {}
            for row in members:
                with (manifest.parent / row["path"]).open("rb") as source:
                    digest = hashlib.file_digest(source, "sha256").hexdigest()
                if row.get("file_sha256") and digest != row["file_sha256"]:
                    raise ValueError("A case file differs from its source manifest.")
                expected[row["case_id"]] = digest
            groups = ", ".join(
                f"{group} {count}" for group, count in sorted(Counter(str(row.get("group")) for row in members).items())
            )
            if target.exists():
                if not bundle_matches(target, expected):
                    raise ValueError(
                        f"{bundle} exists and holds other cases than part {name}; remove it or use a new tag."
                    )
                self.log(name, f"reusing {bundle}: {len(ids)} cases ({groups})")
            else:
                argv = [sys.executable, "-m", "twinhospital.handoff.inputs", "pack"]
                for row in members:
                    argv += ["--case", str(manifest.parent / row["path"])]
                if inherit is not None:
                    argv += ["--inherit-native", str(inherit)]
                argv += ["--assets", environment["TH_OPENHIS_ASSETS"], "--output", str(target)]
                log = self.work / "logs" / f"pack_{self.tag}_{name}.log"
                if self.seams.call(argv, log, dict(os.environ, TZ="Asia/Shanghai")):
                    raise ValueError(f"Packing {bundle} failed; see {log}.")
                restrict(target)
                if not bundle_matches(target, expected):
                    raise ValueError(f"{bundle} does not hold the cases of part {name}.")
                self.log(name, f"packed {bundle}: {len(ids)} cases ({groups})")
            binding = {"route": routes[name]} if routes else {}
            if routes and bind_partition:
                binding = frozen_bundle(target, routes[name])
            plan_parts.append(
                {
                    "part": name,
                    "first_batch": f"{self.tag}_{name}",
                    "port": ports[k - 1],
                    "bundle": bundle,
                    "cases": len(ids),
                    **binding,
                }
            )
        plan = {
            "version": VERSION,
            "tag": self.tag,
            "created_at": utc_now(),
            "manifest": str(manifest),
            "source_manifest_sha256": hashlib.sha256(source_manifest).hexdigest(),
            "scenario_design": design,
            **({"release_root": str(Path(release_root).resolve())} if release_root else {}),
            "split": split,
            "inherit_native": str(inherit) if inherit else None,
            "configure_options": configure_options,
            "environment": environment,
            "parts": plan_parts,
        }
        write_json(
            self.dir / "state.json",
            {
                "version": VERSION,
                "tag": self.tag,
                "updated_at": utc_now(),
                "parts": {spec["part"]: new_part(spec) for spec in plan_parts},
            },
        )
        write_json(self.dir / "plan.json", plan)
        self.log("all", f"prepared {parts} parts ({split}) on ports {ports[0]}-{ports[-1]}")
        return 0

    def start(self, watch=True, only=()):
        plan = self.load_plan(executing=True)
        selected = set(only) if only else {spec["part"] for spec in plan["parts"]}
        if len(only) != len(set(only)) or selected - {spec["part"] for spec in plan["parts"]}:
            raise ValueError("Select distinct part names from the frozen plan.")
        (self.work / "logs").mkdir(mode=0o700, parents=True, exist_ok=True)
        launched = 0
        with self.locked_state() as state:
            for spec in plan["parts"]:
                name, part = spec["part"], state["parts"][spec["part"]]
                if name not in selected or part["state"] != "new":
                    continue
                try:
                    self.launch_first(plan, spec, part)
                except ValueError as error:
                    self.hold(name, part, "launch_refused", str(error))
                    continue
                except OSError as error:
                    self.log(name, f"{spec['first_batch']} not started ({type(error).__name__}); the part stays new")
                    continue
                self.log(name, f"started {spec['first_batch']} on port {spec['port']} ({spec['cases']} cases)")
                launched += 1
        if not launched:
            print("No new part to start.")
        if watch:
            self.ensure_watcher()
        return 0

    def status(self, detail=False):
        plan = self.load_plan()
        parts = read_json(self.dir / "state.json")["parts"]
        width = max(5, *(len(parts[spec["part"]]["batch"]) for spec in plan["parts"]))
        print(f"{'part':<5} {'state':<17} {'batch':<{width}} {'started':>8} {'left':>6}  hold")
        total, left_now, known = 0, 0, True
        for spec in plan["parts"]:
            name, part = spec["part"], parts[spec["part"]]
            started = part.get("started")
            if started is None:
                started = planned_encounters(self.batch_root(part["batch"]))
            history = part.get("history") or []
            left = history[-1]["left"] if history else None
            print(
                f"{name:<5} {part['state']:<17} {part['batch']:<{width}} {show(started):>8} "
                f"{show(left):>6}  {(part.get('hold') or {}).get('code') or '-'}"
            )
            if detail:
                print_detail(part)
            first = planned_encounters(self.batch_root(spec["first_batch"]))
            if first is None:
                known = False
            else:
                total += first
                left_now += first if left is None else left
        counts = Counter(parts[spec["part"]]["state"] for spec in plan["parts"])
        states = ", ".join(f"{key} {value}" for key, value in sorted(counts.items()))
        assignments = (
            f"{total} assignments, {total - left_now} with a final result, {left_now} left"
            if known
            else "assignments known once every first batch has started"
        )
        print(f"total: {len(plan['parts'])} parts ({states}); {assignments}")
        try:
            watcher = "running" if self.watcher_running() else "not running"
        except ValueError:
            watcher = "unknown"
        print(f"watcher: {watcher}")
        # Older state files recorded the planner's counts but no audit or report exit.
        outputs = []
        for part in parts.values():
            codes = part.get("output_codes", {})
            names = {entry["batch"] for entry in part.get("history", [])} | codes.keys()
            outputs.extend(codes.get(name, {}) for name in names)
        for stage in ("audit", "report"):
            exits = [codes.get(stage) for codes in outputs]
            print(
                f"{stage} for ended batches: {exits.count(0)} passed, "
                f"{sum(code is not None and code != 0 for code in exits)} failed, "
                f"{exits.count(None)} without a recorded exit"
            )
        return 0

    def stop(self):
        self.load_plan()
        (self.dir / "stop").touch()
        self.log("all", "stop requested")
        print("The watcher exits after its current tick; running batches continue.")
        return 0

    def pause(self, reason):
        if reason not in STOP_REASONS:
            raise ValueError("Give a reason: " + ", ".join(STOP_REASONS) + ".")
        self.load_plan()
        requested, paused = utc_now(), 0
        with self.locked_state() as state:
            for name, part in state["parts"].items():
                if part["state"] not in ACTIVE:
                    continue
                part["pause"] = {
                    "reason_code": reason,
                    "requested_at": requested,
                    "batch": part["batch"],
                    "delivered_at": None,
                }
                paused += 1
                if part["state"] == "running" and self.deliver_pause(name, part):
                    continue
                if (
                    part["state"] == "running"
                    and not self.batch_done(part["batch"])
                    and not self.batch_root(part["batch"]).is_dir()
                ):
                    self.log(name, f"operator stop pending until {part['batch']} starts")
                else:
                    self.log(name, f"{part['batch']} has ended; the part is held before its next batch")
        if not paused:
            print("No active part to pause.")
        return 0

    def release(self, names=(), everything=False, amendment=None):
        self.load_plan(executing=True, recovery=True, amendment=amendment)
        if amendment is not None:
            from twinhospital.linked.batch_recovery import AMENDMENTS, RESULT_SUPPLEMENT

            if amendment == RESULT_SUPPLEMENT:
                raise ValueError("The result-field supplement cannot replace a primary study batch.")
            if amendment not in AMENDMENTS:
                raise ValueError(f"Unknown amendment {amendment}; registered: " + ", ".join(sorted(AMENDMENTS)) + ".")
            if self.watcher_running():
                raise ValueError(
                    "A watcher runs and keeps the code it started with. Run stop, wait until it exits, "
                    "then release with the amendment."
                )
        released = []
        with self.locked_state() as state:
            names = list(state["parts"]) if everything else list(names)
            unknown = [name for name in names if name not in state["parts"]]
            if unknown:
                raise ValueError("Unknown part: " + ", ".join(unknown) + ".")
            for name in names:
                part = state["parts"][name]
                if part["state"] != "held":
                    if not everything:
                        print(f"{name} is not held ({part['state']}).")
                    continue
                code = part["hold"]["code"]
                part.update(
                    state="ended",
                    hold=None,
                    no_progress=0,
                    provider_stops=0,
                    errors=0,
                    released=part["batch"],
                    amendment=amendment,
                    pause=None,
                )
                self.log(
                    name,
                    f"{part['batch']} released from {code}"
                    + (f"; next plan under amendment {amendment}" if amendment else ""),
                )
                released.append(name)
        if not released:
            print("No held part to release.")
            return 0
        self.ensure_watcher()
        return 0

    def run_batch(self, batch):
        """Run a configured and checked batch, then status, audit and report, as native_batch.sh ends: a recovery
        batch, or a first batch again after its run never began."""

        def note(message):
            print(f"{utc_now()} [{batch}] {message}".rstrip(), flush=True)

        plan = self.load_plan(executing=True, recovery=bool(re.fullmatch(re.escape(self.tag) + r"_p\d+_r\d+", batch)))
        folder = self.work / batch
        config = folder / "run.local.json"
        if not re.fullmatch(re.escape(self.tag) + r"_p\d+(?:_r\d+)?", batch) or not config.is_file():
            note("no run configuration")
            return 1
        spec = next(
            (
                part
                for part in plan["parts"]
                if batch == part["first_batch"] or re.fullmatch(re.escape(part["first_batch"]) + r"_r[0-9]+", batch)
            ),
            None,
        )
        if spec is None:
            note("batch does not belong to a prepared part")
            return 1
        try:
            env = self.environment(plan, spec, folder / "openhis.env")
        except OSError:
            note("no openhis.env")
            return 1

        def handoff(log, *args):
            argv = [sys.executable, "-m", "twinhospital.handoff.run", "--config", str(config), *args]
            return self.seams.call(argv, folder / log, env)

        mark = folder / ".run_started"
        mark.touch()
        note("run started")
        note(f"run exit={handoff('run.log', 'run', '--execute')}")
        note(f"status exit={handoff('status.log', 'status')}")
        status = handoff("audit.log", "audit", "--observe-native")
        try:
            closures = re.findall(
                r"Live ED closures verified: [0-9]+", (folder / "audit.log").read_text(errors="replace")
            )
        except OSError:
            closures = []
        note(f"audit exit={status} {' '.join(closures)}")
        report = []
        if env.get("TH_REFERENCE"):
            report += ["--reference", env["TH_REFERENCE"]]
        if env.get("TH_MEDICATION_REFERENCE"):
            report += ["--medication-reference", env["TH_MEDICATION_REFERENCE"]]
        note(f"report exit={handoff('report.log', 'report', *report)}")
        note("simulator .py files modified during the run: " + " ".join(modified_since(mark)))
        print("BATCH_DONE", flush=True)
        return 0


def json_line(text):
    """The last JSON object line of a command's output, or {}."""
    for line in reversed((text or "").splitlines()):
        if line.startswith("{"):
            try:
                return json.loads(line)
            except ValueError:
                continue
    return {}


def show(value):
    return "-" if value is None else str(value)


def print_detail(part):
    hold, pause = part.get("hold"), part.get("pause")
    if hold:
        print(
            f"      hold {hold['code']} on {hold['batch']} since {hold['at']}"
            + (f": {hold['detail']}" if hold.get("detail") else "")
        )
    if pause:
        print(
            f"      pause {pause['reason_code']} requested {pause['requested_at']}, "
            + (f"delivered {pause['delivered_at']}" if pause.get("delivered_at") else "not delivered")
        )
    if part.get("amendment"):
        print(f"      next plan under amendment {part['amendment']}")
    if part.get("released"):
        print(f"      operator and budget stops of {part['released']} released")
    print(
        f"      provider stops in a row {part.get('provider_stops', 0)}, "
        f"batches without progress {part.get('no_progress', 0)}"
    )


def modified_since(mark):
    """Simulator .py files modified after MARK, relative to the repository, outside .venv."""
    since, found = Path(mark).stat().st_mtime, []
    for root, directories, files in chain(os.walk(PACKAGE_DIR), os.walk(DEPLOY_DIR)):
        directories[:] = [name for name in directories if name != ".venv"]
        for name in files:
            path = Path(root, name)
            try:
                if name.endswith(".py") and path.stat().st_mtime > since:
                    found.append(str(path.relative_to(REPOSITORY_ROOT)))
            except OSError:
                continue
    return sorted(found)


def build_parser():
    parser = argparse.ArgumentParser(
        prog="python -m twinhospital.tools.batch_chains", description=cast(str, __doc__).split("\n\n")[0]
    )
    commands = parser.add_subparsers(dest="command", required=True)

    def command(name, text):
        sub = commands.add_parser(name, help=text, description=text)
        sub.add_argument("tag", metavar="TAG")
        return sub

    prepare = command(
        "prepare",
        "Split a manifest into parts and pack one bundle per part. Options after -- go to handoff.inputs configure.",
    )
    prepare.add_argument("--manifest", type=Path, required=True)
    prepare.add_argument("--parts", type=int, required=True)
    prepare.add_argument("--first-port", type=int, required=True)
    prepare.add_argument("--release-root", type=Path, help="Repository path from which these parts will run.")
    prepare.add_argument("--scenario-design", help="Freeze the ED design for every partition (default emergency-v3).")
    prepare.add_argument(
        "--part-route",
        action="append",
        nargs=3,
        default=[],
        metavar=("PART", "PROVIDER", "POLICY"),
        help="Existing provider and data-policy files for this part. Repeat for all parts.",
    )
    prepare.add_argument("--inherit-native", type=Path, help="Packed bundle whose native catalogues the parts inherit.")
    prepare.add_argument("--split", choices=SPLITS, default="interleave")
    start = command("start", "Run selected new parts with native_batch.sh, then start the watcher.")
    start.add_argument("--only", metavar="PART", nargs="+", default=[], help="Start only these frozen parts.")
    start.add_argument("--no-watch", action="store_true")
    command("watch", "Keep every part going until it is done or held.").add_argument(
        "--interval", type=int, default=60, help="Seconds between ticks (default 60)."
    )
    command("status", "One line per part with its state, batch, counts and hold code.").add_argument(
        "--detail", action="store_true", help="Add hold details from the private state."
    )
    command("stop", "Let the watcher exit after its current tick. Running batches continue.")
    command("pause", "Request an operator stop of every running part's batch.").add_argument(
        "--reason", choices=STOP_REASONS, required=True
    )
    release = command("release", "Resume held parts from their ended batches.")
    release.add_argument("parts", nargs="*", metavar="PART")
    release.add_argument("--all", action="store_true")
    release.add_argument("--amendment", help="Registered code amendment for the next plan of each released part.")
    command("run-batch", "Internal: run a checked batch, then status, audit and report.").add_argument("batch")
    return parser


def main(argv=None, seams=None):
    os.umask(0o077)
    argv = list(sys.argv[1:] if argv is None else argv)
    options = []
    if "--" in argv:
        argv, options = argv[: argv.index("--")], argv[argv.index("--") + 1 :]
    parser = build_parser()
    args = parser.parse_args(argv)
    if options and args.command != "prepare":
        parser.error("options after -- apply only to prepare")
    if args.command == "release" and bool(args.parts) == args.all:
        parser.error("name the held parts or give --all")
    if args.command == "watch" and args.interval < 1:
        parser.error("--interval must be at least 1")
    try:
        chains = Chains(args.tag, seams=seams, echo=args.command not in {"watch", "run-batch"})
        if args.command == "prepare":
            return chains.prepare(
                args.manifest,
                args.parts,
                args.first_port,
                args.inherit_native,
                args.split,
                options,
                args.part_route,
                args.scenario_design,
                args.release_root,
            )
        if args.command == "start":
            return chains.start(watch=not args.no_watch, only=args.only)
        if args.command == "watch":
            return chains.watch(args.interval)
        if args.command == "status":
            return chains.status(args.detail)
        if args.command == "stop":
            return chains.stop()
        if args.command == "pause":
            return chains.pause(args.reason)
        if args.command == "release":
            return chains.release(args.parts, args.all, args.amendment)
        return chains.run_batch(args.batch)
    except (ValueError, OSError) as error:
        print(f"{type(error).__name__}: {error}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
