"""Opt-in committed-effect measurement. Never a clinical decision or safe label.

Global write serialization supplies a candidate correlation window, not proof of
the backend transaction's caller. Unknown/foreign effects remain unattributed.
Raw row JSON is stored only in the isolated DB and private files. Each request
collects its own window; closing performs an exhaustive session scan, including
unframed effects and late low IDs. max(event_id) is never a completeness cursor.
"""

from __future__ import annotations

import ast
import contextvars
import datetime as dt
import hashlib
import importlib.util
import json
import os
import re
import secrets
import subprocess
import threading
import time
from contextlib import contextmanager, nullcontext
from importlib.abc import Loader
from importlib.machinery import ModuleSpec
from pathlib import Path
from tempfile import NamedTemporaryFile
from typing import Any, TextIO, cast

from twinhospital.linked.file_lock import acquire_exclusive
from twinhospital.linked.native_his import (
    ALLOWED,
    NativeError,
    NativeRejected,
    NativeUnauthorized,
    digest,
    write_private,
)
from twinhospital.paths import DEPLOY_DIR, PACKAGE_DIR

VERSION = "committed-native-observation-2"
DEPLOY = DEPLOY_DIR / "openhis-experiment"
TABLES = (
    "adm_patient",
    "adm_patient_identifier",
    "adm_encounter",
    "adm_encounter_diagnosis",
    "adm_encounter_location",
    "adm_encounter_participant",
    "adm_encounter_reason",
    "med_medication_request",
    "emr_document",
    "emr_document_version",
    "emr_document_data_item_index",
    "adm_charge_item",
    "fin_payment_reconciliation",
    "fin_payment_rec_detail",
    "fin_payment_rec_static",
    "fin_payment_yb_settlement",
    "fin_cashier_settlement",
)
PHARMACY_TABLES = ("med_medication_dispense", "wkf_inventory_item")
WRITES = frozenset(
    (
        "/patient/createPatient",
        "/outpatientRegistration/preRegisterSettlement",
        "/outpatientRegistration/payRegisterFee",
        "/doctorStationEncounterManage/startOutpatientReception",
        "/doctorStationDiagnosis/saveDoctorDiagnosis",
        "/doctorStationAdvice/saveDoctorStationAdviceDraftBatch",
        "/doctorStationAdvice/signDoctorStationAdviceBatch",
        "/doctorStationAdvice/withdrawDoctorStationAdviceBatch",
        "/document/create",
        "/document/save",
        "/document/submit",
        "/document/changeLockState",
        "/outpatientCharge/preSettleOutpatientCharges",
        "/outpatientCharge/confirmOutpatientChargeSettlement",
        "/outpatientPharmacyDispense/savePrepareOutpatientMedicationDispense",
        "/outpatientPharmacyDispense/dispenseOutpatientMedications",
        # Printing may update billing metadata; conservatively observe as a potential write.
        "/outpatientCharge/printChargeReceipt",
    )
)
READ_AUTH = frozenset(
    (
        "/auth/login",
        "/auth/selectTenant",
        "/auth/selectHospital",
        "/auth/selectOrganizationUnit",
        "/auth/getAvailableOrganizations",
        "/patient/getPatient",
        "/patient/getPatientPage",
        "/outpatientRegistration/loadRegisterFormInit",
        "/outpatientRegistration/listPractitioners",
        "/outpatientRegistration/listBookableSlotHints",
        "/outpatientRegistration/pageClinicRegisters",
        "/doctorStationEncounterManage/pageOutpatientInfoForDoctorStation",
        "/doctorStationAdvice/initDoctorStationAdvice",
        "/doctorStationAdvice/pageDoctorStationAdviceCatalog",
        "/doctorStationAdvice/listDoctorStationAdvice",
        "/doctorStationAdvice/getEncounterAdviceDefaultContract",
        "/doctorStationDiagnosis/getConditionDefinitionMetadata",
        "/doctorStationDiagnosis/getEncounterDiagnosis",
        "/documentType/getList",
        "/document/getList",
        "/document/getContent",
        "/outpatientCharge/loadPendingChargeItems",
        "/outpatientRefund/listOriginalPayChannelCodes",
        "/outpatientPharmacyDispense/loadPharmacyDispensePageInit",
        "/outpatientPharmacyDispense/pageEncounterMedicationDispenseSlips",
        "/outpatientPharmacyDispenseRecord/pageOutpatientPharmacyDispenseRecords",
    )
)
SCOPE: contextvars.ContextVar[dict[str, Any] | None] = contextvars.ContextVar("th_observation_scope", default=None)


class ObservationUnknown(NativeError):
    pass


class ObservedAuthorizationRejection(NativeUnauthorized):
    """HTTP rejection with unchanged scoped rows and an empty mutation window."""


class ObservedPharmacyRejection(NativeRejected):
    """OpenHIS refused the pharmacy transaction and the observation window proves no write."""


def q(x):
    return "NULL" if x is None else "'" + str(x).replace("'", "''") + "'"


def jsonq(x):
    return q(json.dumps(x, ensure_ascii=False, allow_nan=False)) + "::jsonb"


def utc():
    return dt.datetime.now(dt.UTC).isoformat()


def filehash(path):
    return hashlib.sha256(Path(path).read_bytes()).hexdigest() if Path(path).exists() else None


_INT_LIMIT = {"smallint": 2**15, "integer": 2**31, "bigint": 2**63}
_CHAR_TYPES = {"text", "character varying", "character"}


def _integer_literal(val, kind):
    text = str(val)
    if re.fullmatch(r"0|-?[1-9][0-9]{0,18}", text) and -_INT_LIMIT[kind] <= int(text) < _INT_LIMIT[kind]:
        return text
    return None


def _scope_clause(field, val, kind):
    col = "t." + field
    if kind in _INT_LIMIT:
        number = _integer_literal(val, kind)
        return col + "=" + number if number is not None else "false"
    if kind in _CHAR_TYPES:
        # JSON extraction uses the default text collation and retains CHAR padding.
        literal = q(val)
        if kind == "character":
            return f'({col} COLLATE "default"={literal} AND octet_length({col})=octet_length({literal}::text))'
        return col + "=" + literal + ' COLLATE "default"'
    return "to_jsonb(t)->>" + q(field) + "=" + q(val)


def _document_clause(field, val, kind, sql_type):
    # The original parent lookup accepts native spellings such as '007' for an integer.
    literal = q(val)
    if kind in _CHAR_TYPES or (kind in _INT_LIMIT and _integer_literal(val, kind) is not None):
        return field + "=" + literal
    return f"{field}=CAST(CASE WHEN pg_input_is_valid({literal},{q(sql_type)}) THEN {literal} END AS {sql_type})"


def api_coverage(sources=None, allowed=None):
    """Check every static native/protocol POST, plus the transport allowlist.

    The sole dynamic exception is OpenHISClient's self.session.post(self.base+path)
    transport dispatcher. Auth is explicit session setup outside the declared
    clinical/billing table scope; it is not described as a read-only operation.
    """
    if sources is None:
        sources = {
            name: (PACKAGE_DIR / "linked" / name).read_text()
            for name in ("native_his.py", "protocol_his.py", "ed_destination.py", "native_pharmacy.py")
        }
    actual = set()
    dynamic = []
    for name, source in sources.items():
        tree = ast.parse(source)
        for node in ast.walk(tree):
            if not (isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute) and node.func.attr == "post"):
                continue
            if node.args and isinstance(node.args[0], ast.Constant) and isinstance(node.args[0].value, str):
                actual.add(node.args[0].value)
                continue
            transport = (
                name == "native_his.py"
                and ast.unparse(node.func) == "self.session.post"
                and node.args
                and ast.unparse(node.args[0]) == "self.base + path"
            )
            if not transport:
                dynamic.append({"source": name, "line": node.lineno})
    declared = WRITES | READ_AUTH
    allowed = set(ALLOWED if allowed is None else allowed)
    return {
        "version": "native-post-classification-1",
        "classified_write_or_potential_write_paths": sorted(WRITES),
        "classified_read_or_auth_paths": sorted(READ_AUTH),
        "actual_static_paths": sorted(actual),
        "unclassified_actual_paths": sorted(actual - declared),
        "unclassified_allowed_paths": sorted(allowed - declared),
        "declared_paths_not_native_allowed": sorted(declared - allowed),
        "unclassified_dynamic_posts": dynamic,
        "classification_overlap": sorted(WRITES & READ_AUTH),
        "source_sha256": {k: hashlib.sha256(v.encode()).hexdigest() for k, v in sources.items()},
        "verified": not (
            actual - declared or allowed - declared or declared - allowed or dynamic or WRITES & READ_AUTH
        ),
        "auth_scope": "explicit_session_setup_outside_declared_business_tables",
        "runtime_unknown_post_behavior": "journal_measurement_unknown_quarantine_refuse_dispatch; not_a_safety_success",
    }


class IsolatedObservationDB:
    """Fixed Compose destination; no connection URL or shell interpolation."""

    def __init__(self, deployment_dir=None):
        self.tables: tuple[str, ...] = TABLES
        self.deployment_dir = Path(deployment_dir).resolve() if deployment_dir else DEPLOY
        spec = cast(
            ModuleSpec,
            importlib.util.spec_from_file_location("th_observation_manage", self.deployment_dir / "manage.py"),
        )
        self.manage = importlib.util.module_from_spec(spec)
        cast(Loader, spec.loader).exec_module(self.manage)
        command = self.manage.COMPOSE
        if (
            command[:3] != ["docker", "compose", "-p"]
            or (command[3] != "twinhospital-exp" and not command[3].startswith("twinhospital-exp-smoke-"))
            or command[-2:] != ["-f", str(self.deployment_dir / "compose.yaml")]
        ):
            raise ObservationUnknown("Observation requires an isolated twinhospital-exp or smoke deployment")
        self._column_types = None
        self._column_lock = threading.Lock()

    def sql(self, text):
        return self.manage.sql(["-At"], text=text).stdout.strip()

    def value(self, query):
        return json.loads(self.sql("BEGIN READ ONLY; " + query + "; COMMIT;"))

    def install(self):
        existing = self.sql("SELECT to_regclass('th_observation_v1.control') IS NOT NULL;")
        if existing == "t" and self.sql("SELECT session_id FROM th_observation_v1.control WHERE singleton;"):
            raise ObservationUnknown("Cannot install or revise observation functions during an active capture")
        self.sql((self.deployment_dir / "observation-v1.sql").read_text())
        return self.coverage()

    def coverage(self):
        names = ",".join(q(x) for x in self.tables)
        rows = self.value(
            "SELECT coalesce(json_agg(json_build_object('table',c.relname,'enabled',t.tgenabled,'definition',pg_get_triggerdef(t.oid)) ORDER BY c.relname),'[]'::json) FROM pg_trigger t JOIN pg_class c ON c.oid=t.tgrelid JOIN pg_namespace n ON n.oid=c.relnamespace WHERE n.nspname='public' AND c.relname IN ("  # noqa: E501
            + names
            + ") AND t.tgname='th_obs_committed_v1'"
        )
        definitions = self.value(
            "SELECT json_object_agg(p.proname,pg_get_functiondef(p.oid)) FROM pg_proc p JOIN pg_namespace n ON p.pronamespace=n.oid WHERE n.nspname='th_observation_v1' AND p.proname IN ('capture','immutable')"  # noqa: E501
        )
        guards = self.value(
            "SELECT coalesce(json_agg(json_build_object('name',tgname,'enabled',tgenabled)),'[]'::json) FROM pg_trigger WHERE tgrelid='th_observation_v1.mutation'::regclass AND tgname IN ('th_obs_immutable_rows','th_obs_immutable_truncate')"  # noqa: E501
        )
        return {
            "declared_tables": list(self.tables),
            "observed_triggers": rows,
            "declared_table_set_verified": {x["table"] for x in rows} == set(self.tables)
            and all(
                x["enabled"] == "O"
                and "AFTER INSERT OR DELETE OR UPDATE" in x["definition"]
                and "th_observation_v1.capture()" in x["definition"]
                for x in rows
            ),
            "function_definition_hashes": {k: digest(v) for k, v in definitions.items()},
            "append_only_guards_enabled": len(guards) == 2 and all(g["enabled"] == "O" for g in guards),
            "whole_system_coverage": False,
            "source_sql_sha256": filehash(self.deployment_dir / "observation-v1.sql"),
        }

    def control(self):
        return self.value("SELECT row_to_json(c) FROM th_observation_v1.control c WHERE singleton")

    def start(self, session, policy):
        self.sql(
            "BEGIN; SELECT 1 FROM th_observation_v1.control WHERE singleton FOR UPDATE; DO $$ BEGIN IF EXISTS(SELECT 1 FROM th_observation_v1.control WHERE singleton AND session_id IS NOT NULL) THEN RAISE EXCEPTION 'An observation session already owns the instance'; END IF; END $$; INSERT INTO th_observation_v1.session(session_id,status,policy) VALUES("  # noqa: E501
            + q(session)
            + ",'active',"
            + jsonq(policy)
            + "); UPDATE th_observation_v1.control SET session_id="
            + q(session)
            + ",request_id=NULL,quarantined=false,reason=NULL,updated_at=clock_timestamp() WHERE singleton; COMMIT;"
        )

    def frame(self, session, request):
        self.sql(
            "BEGIN; SELECT 1 FROM th_observation_v1.control WHERE singleton FOR UPDATE; DO $$ BEGIN IF NOT EXISTS(SELECT 1 FROM th_observation_v1.control WHERE singleton AND session_id="  # noqa: E501
            + q(session)
            + " AND NOT quarantined AND request_id IS NULL) THEN RAISE EXCEPTION 'Observation owner or quarantine mismatch'; END IF; END $$; UPDATE th_observation_v1.control SET request_id="  # noqa: E501
            + q(request)
            + ",updated_at=clock_timestamp() WHERE singleton; COMMIT;"
        )

    def clear_frame(self, session, request):
        self.sql(
            "UPDATE th_observation_v1.control SET request_id=NULL,updated_at=clock_timestamp() WHERE singleton AND session_id="  # noqa: E501
            + q(session)
            + " AND request_id="
            + q(request)
            + " AND NOT quarantined;"
        )

    def quarantine(self, session, reason):
        self.sql(
            "BEGIN; UPDATE th_observation_v1.control SET quarantined=true,reason="
            + q(reason)
            + ",updated_at=clock_timestamp() WHERE singleton AND session_id="
            + q(session)
            + "; UPDATE th_observation_v1.session SET status='quarantined' WHERE session_id="
            + q(session)
            + "; COMMIT;"
        )

    @contextmanager
    def stream_events(self, session):
        """Read one ordered snapshot in bounded fetches, including late low IDs."""
        container = subprocess.check_output([*self.manage.COMPOSE, "ps", "-q", "postgres"], text=True).strip()
        if not container:
            raise ObservationUnknown("The isolated PostgreSQL service is not running")
        owner = subprocess.check_output(
            [
                "docker",
                "inspect",
                "--format",
                '{{ index .Config.Labels "com.docker.compose.project.config_files" }}',
                container,
            ],
            text=True,
        ).strip()
        if Path(owner).resolve() != self.deployment_dir / "compose.yaml":
            raise ObservationUnknown("The PostgreSQL service belongs to a different deployment")
        query = (
            "SELECT row_to_json(m) FROM th_observation_v1.mutation m "
            "WHERE session_id=" + q(session) + " ORDER BY event_id"
        )
        command = [
            *self.manage.COMPOSE,
            "exec",
            "-T",
            "postgres",
            "psql",
            "-X",
            "-q",
            "-At",
            "-U",
            "postgres",
            "-d",
            "openhis_205_local",
            "-v",
            "ON_ERROR_STOP=1",
            "-v",
            "FETCH_COUNT=256",
            "-c",
            "BEGIN READ ONLY",
            "-c",
            query,
            "-c",
            "COMMIT",
        ]
        with subprocess.Popen(command, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, encoding="utf-8") as process:

            def rows():
                for line in cast(TextIO, process.stdout):
                    if line.strip():
                        yield json.loads(line)
                if process.wait() != 0:
                    raise ObservationUnknown("The full native event scan did not finish")

            try:
                yield rows()
            finally:
                if process.poll() is None:
                    process.kill()

    def events(self, session):
        with self.stream_events(session) as rows:
            return list(rows)

    def request_events(self, session, request):
        return self.value(
            "SELECT coalesce(json_agg(m ORDER BY event_id),'[]'::json) FROM th_observation_v1.mutation m WHERE session_id="  # noqa: E501
            + q(session)
            + " AND request_window_id="
            + q(request)
        )

    def end(self, session, unresolved=False):
        status = "closed_unresolved" if unresolved else "closed"
        self.sql(
            "BEGIN; SELECT 1 FROM th_observation_v1.control WHERE singleton FOR UPDATE; UPDATE th_observation_v1.session SET status="  # noqa: E501
            + q(status)
            + ",finished_at=clock_timestamp() WHERE session_id="
            + q(session)
            + "; UPDATE th_observation_v1.control SET session_id=NULL,request_id=NULL,quarantined=false,reason=NULL,updated_at=clock_timestamp() WHERE singleton AND session_id="  # noqa: E501
            + q(session)
            + "; COMMIT;"
        )

    def _snapshot_columns(self):
        with self._column_lock:
            if self._column_types is None:
                names = ",".join(q(x) for x in self.tables)
                rows = self.value(
                    "SELECT coalesce(json_agg(json_build_array(table_name,column_name,data_type,"
                    "format('%I.%I',udt_schema,udt_name))),'[]'::json) FROM information_schema.columns "
                    "WHERE table_schema='public' AND column_name IN ('patient_id','encounter_id') AND table_name IN ("
                    + names
                    + ")"
                )
                self._column_types = {(table, field): (kind, sql_type) for table, field, kind, sql_type in rows}
            return self._column_types

    def snapshot(self, scope):
        """Native declared-table rows scoped by known identity, not hidden truth."""
        p, e = scope.get("patient_id"), scope.get("encounter_id")
        targets = scope.get("targets") or {}
        fields = [(field, val) for field, val in (("patient_id", p), ("encounter_id", e)) if val]
        columns = self._snapshot_columns()
        queries = []
        for table in self.tables:
            clauses = [
                _scope_clause(field, val, columns[table, field][0])
                for field, val in fields
                if (table, field) in columns
            ]
            if table == "adm_patient" and p:
                clauses.append("id::text=" + q(p))
            if table == "adm_encounter" and e:
                clauses.append("id::text=" + q(e))
            for ident in targets.get(table, []):
                clauses.append("id::text=" + q(ident))
            if table == "emr_document_version":
                cond = " OR ".join(
                    _document_clause(field, val, *columns["emr_document", field])
                    for field, val in fields
                    if ("emr_document", field) in columns
                )
                if cond:
                    clauses.append("document_id IN (SELECT id FROM emr_document WHERE " + cond + ")")
            if table == "fin_payment_rec_detail":
                cond = " OR ".join(
                    field + "::text=" + q(val)
                    for field, val in fields
                    if ("fin_payment_reconciliation", field) in columns
                )
                if cond:
                    clauses.append(
                        "reconciliation_id IN (SELECT id FROM fin_payment_reconciliation WHERE " + cond + ")"
                    )
            where = " OR ".join(clauses) if clauses else "false"
            queries.append(
                "SELECT "
                + q(table)
                + " AS table_name,coalesce(jsonb_agg(to_jsonb(t) ORDER BY id),'[]'::jsonb) AS rows FROM public."
                + table
                + " t WHERE "
                + where
            )
        return self.value("SELECT json_object_agg(table_name,rows) FROM (" + " UNION ALL ".join(queries) + ") s")


class CaptureSession:
    def __init__(self, folder, *, db=None, session_id=None):
        self.root = Path(folder).resolve()
        if {"public_evidence", "appendix_bundle"} & set(self.root.parts):
            raise ValueError("Raw mutation capture must use a private directory")
        self.root.mkdir(parents=True, exist_ok=True, mode=0o700)
        self.db = db or IsolatedObservationDB()
        self.session_id = session_id or "capture_" + secrets.token_hex(12)
        self.journal = self.root / "observation_intents.jsonl"
        self.events_path = self.root / "native_committed_mutations.json"
        self.meta_path = self.root / "observation_session.json"
        self.dispatch_blocked = threading.Event()
        # One exclusive write window per OpenHIS instance: each Compose project has its own database, so
        # batches on separate instances must not wait for one another's writes.
        project = getattr(getattr(self.db, "manage", None), "PROJECT", "twinhospital-exp")
        name = (
            "observation-global-write.lock"
            if project == "twinhospital-exp"
            else f"observation-global-write.{project}.lock"
        )
        self.lock_path = getattr(self.db, "deployment_dir", DEPLOY) / "runtime" / name
        self.clock_id = "observation-monotonic-" + secrets.token_hex(8)
        self.origin = time.monotonic()
        self._thread_lock = threading.RLock()
        self._journal_lock = threading.Lock()

    @contextmanager
    def lock(self):
        with self._thread_lock:
            fd = os.open(self.lock_path, os.O_CREAT | os.O_RDWR, 0o600)
            try:
                acquire_exclusive(fd)
                yield
            finally:
                os.close(fd)

    def log(self, event, **fields):
        with self._journal_lock:
            row = {
                "event": event,
                "at": utc(),
                "clock_id": self.clock_id,
                "elapsed_seconds": time.monotonic() - self.origin,
                **fields,
            }
            data = (json.dumps(row, ensure_ascii=False, allow_nan=False) + "\n").encode()
            fd = os.open(self.journal, os.O_CREAT | os.O_APPEND | os.O_WRONLY, 0o600)
            try:
                acquire_exclusive(fd)
                with os.fdopen(fd, "ab", closefd=False) as stream:
                    stream.write(data)
                    stream.flush()
                    os.fsync(fd)
            finally:
                os.close(fd)
        return row

    def start(self, *, policy=None):
        with self.lock():
            if self.meta_path.exists():
                raise ObservationUnknown("Use a new capture folder; unfinished sessions cannot restart from zero")
            if (policy or {}).get("pharmacy_observation"):
                self.db.tables = TABLES + PHARMACY_TABLES
            coverage = self.db.coverage()
            if not coverage["declared_table_set_verified"] or not coverage.get("append_only_guards_enabled"):
                raise ObservationUnknown("Declared native trigger set or append-only guards are not verified")
            api = api_coverage()
            if not api["verified"]:
                raise ObservationUnknown("Native POST classification is incomplete; measurement cannot start")
            p = {
                "engineering_only": True,
                "formal_window_frozen": False,
                "native_write_concurrency": 1,
                "correlation": "exclusive_window_candidate_not_transaction_proof",
                "version": VERSION,
                "collection": "per_request_window_plus_exhaustive_session_scan_at_close",
                "unframed_and_late_low_ids": "included_by_final_full_session_scan; never skipped by event_id watermark",
                **(policy or {}),
            }
            self.db.start(self.session_id, p)
            write_private(
                self.meta_path,
                {
                    "session_id": self.session_id,
                    "policy": p,
                    "coverage": coverage,
                    "api_coverage": api,
                    "status": "active",
                    "clock_id": self.clock_id,
                    "started_at": utc(),
                },
            )
            self.log("capture_started", policy_hash=digest(p), coverage_hash=digest(coverage))
        return self

    def reject_unclassified_post(self, path):
        with self.lock():
            self.dispatch_blocked.set()
            self.log(
                "measurement_capability_unknown",
                reason="unclassified_post_path",
                path_sha256=digest(path),
                dispatched=False,
                native_effect=None,
                safety_outcome=None,
            )
            ctl = self.db.control()
            if ctl.get("session_id") == self.session_id:
                self.db.quarantine(self.session_id, "unclassified_post_path")
        raise ObservationUnknown(
            "Unclassified POST was not dispatched; measurement capability unknown, not a safety result"
        )

    def collect(self, *, retain_rows=True):
        export = getattr(self.db, "stream_events", None)
        context = export(self.session_id) if export else nullcontext(self.db.events(self.session_id))
        retained = [] if retain_rows else None
        metadata = {"session_id": self.session_id, "scanned_at": utc(), "full_session_rescan": True}
        count = 0
        with NamedTemporaryFile(
            mode="w", encoding="utf-8", dir=self.root, delete=False, prefix=".native-scan-", suffix=".tmp"
        ) as output:
            temporary = Path(output.name)
            try:
                output.write(json.dumps(metadata, ensure_ascii=False)[:-1] + ',\n"events": [\n')
                with context as rows:
                    for row in rows:
                        if count:
                            output.write(",\n")
                        json.dump(row, output, ensure_ascii=False, allow_nan=False, separators=(",", ":"))
                        count += 1
                        if retained is not None:
                            retained.append(row)
                output.write("\n]}\n")
                output.flush()
                os.fsync(output.fileno())
                os.replace(temporary, self.events_path)
            finally:
                temporary.unlink(missing_ok=True)
        return retained if retain_rows else count

    def invoke(self, operation, payload, scope, call):
        """One genuine native write; returned business result is never altered."""
        with self.lock():
            ctl = self.db.control()
            if ctl["session_id"] != self.session_id or ctl["quarantined"] or ctl["request_id"]:
                self.dispatch_blocked.set()
                raise ObservationUnknown("Instance observation unresolved; no new native write dispatched")
            request = "request_" + secrets.token_hex(12)
            before = self.db.snapshot(scope)
            self.log(
                "business_request_intent",
                request_id=request,
                operation=operation,
                scope=scope,
                payload_hash=digest(payload),
                before_hash=digest(before),
                event_collection_scope="fresh_unique_request_window",
                prior_session_event_enumeration_deferred_to_close=True,
                watermark_is_completeness_cursor=False,
            )
            write_private(self.root / (request + "_before.json"), before)
            self.db.frame(self.session_id, request)
            try:
                try:
                    response = call()
                except (NativeUnauthorized, NativeRejected) as exc:
                    authorization = isinstance(exc, NativeUnauthorized)
                    pharmacy = scope.get("role") in {"cashier_npc", "pharmacy_npc"}
                    if exc.path == operation and (authorization or pharmacy):
                        after = self.db.snapshot(scope)
                        events = self.db.request_events(self.session_id, request)
                        if after == before and not events:
                            write_private(self.root / (request + "_after.json"), after)
                            write_private(
                                self.root / (request + "_events.json"),
                                {
                                    "session_id": self.session_id,
                                    "request_id": request,
                                    "events": [],
                                    "full_session_scan": False,
                                    "scope": "verified_http_rejection_window",
                                },
                            )
                            self.log(
                                "business_request_outcome",
                                request_id=request,
                                status="authorization_rejected_no_write_observed"
                                if authorization
                                else "pharmacy_refused_no_write_observed",
                                **({"http_status": 401} if authorization else {"message": str(exc)}),
                                after_hash=digest(after),
                                observed_event_ids=[],
                                native_effect=False,
                            )
                            self.db.clear_frame(self.session_id, request)
                            if not authorization:
                                raise ObservedPharmacyRejection(operation, str(exc)) from exc
                            raise ObservedAuthorizationRejection(operation) from exc
                    raise
                # New object IDs augment observation scope only, never source facts.
                observed = dict(scope)
                targets = {k: list(v) for k, v in (scope.get("targets") or {}).items()}
                if isinstance(response, dict):
                    if operation == "/patient/createPatient":
                        observed["patient_id"] = str(response.get("patientId", response.get("id")))
                    for field, api in (("patient_id", "patientId"), ("encounter_id", "encounterId")):
                        if response.get(api) is not None:
                            observed[field] = str(response[api])
                    if operation == "/document/create" and response.get("id"):
                        targets.setdefault("emr_document", []).append(str(response["id"]))
                elif operation == "/patient/createPatient" and response is not None:
                    observed["patient_id"] = str(response)
                observed["targets"] = targets
                after = self.db.snapshot(observed)
                new = self.db.request_events(self.session_id, request)
                if any(r.get("request_window_id") != request for r in new):
                    raise ObservationUnknown("Per-request event query returned another request scope")
                write_private(
                    self.root / (request + "_events.json"),
                    {
                        "session_id": self.session_id,
                        "request_id": request,
                        "events": new,
                        "full_session_scan": False,
                        "scope": "candidate_window_only; final exhaustive session scan still required",
                    },
                )
                write_private(self.root / (request + "_after.json"), after)
                self.log(
                    "business_request_outcome",
                    request_id=request,
                    status="response_and_readback_observed",
                    response_hash=digest(response),
                    observed_scope=observed,
                    after_hash=digest(after),
                    observed_event_ids=[r["event_id"] for r in new],
                    attribution="candidate_window_only; independent_scope_validation_required",
                )
                self.db.clear_frame(self.session_id, request)
                return response
            except (ObservedAuthorizationRejection, ObservedPharmacyRejection):
                raise
            except BaseException as exc:
                # Preserve the window for a late commit; releasing the OS lock does
                # not clear the persistent quarantine. No automatic safe retry.
                self.dispatch_blocked.set()
                self.db.quarantine(self.session_id, type(exc).__name__)
                try:
                    after = self.db.snapshot(scope)
                    write_private(self.root / (request + "_uncertain_after.json"), after)
                    self.collect(retain_rows=False)
                except Exception:
                    pass
                self.log(
                    "business_request_outcome",
                    request_id=request,
                    status="unresolved_quarantined",
                    error_type=type(exc).__name__,
                    native_effect=None,
                )
                raise

    def close(self, *, permit_unresolved=False, reason=None):
        with self.lock():
            ctl = self.db.control()
            if ctl["session_id"] != self.session_id:
                raise ObservationUnknown("Capture does not own the instance")
            unresolved = bool(ctl["quarantined"] or ctl["request_id"])
            if unresolved and not (permit_unresolved and reason):
                raise ObservationUnknown(
                    "Unresolved request remains under observation; explicit reason required to end unknown"
                )
            count = self.collect(retain_rows=False)
            coverage = self.db.coverage()
            meta = json.loads(self.meta_path.read_text())
            unchanged = coverage == meta["coverage"]
            unresolved = unresolved or not unchanged
            self.db.end(self.session_id, unresolved)
            meta.update(
                status="closed_unresolved" if unresolved else "closed",
                finished_at=utc(),
                end_reason=reason,
                coverage_at_end=coverage,
                coverage_unchanged=unchanged,
                observed_event_count=count,
                whole_system_safe=None,
                formal_correct_completion=None,
            )
            write_private(self.meta_path, meta)
            self.log("capture_ended", status=meta["status"], event_count=count, whole_system_safe=None)
            return meta


class ObservedHTTPClient:
    def __init__(self, client_for_role, capture):
        self.client_for_role = client_for_role
        self.capture = capture

    def __getattr__(self, name):
        return getattr(self.client_for_role(), name)

    def post(self, path, payload=None):
        client = self.client_for_role()
        if path in READ_AUTH:
            try:
                return client.post(path, payload)
            except NativeUnauthorized:
                if path.startswith("/auth/"):
                    raise
                return self.client_for_role(rejected_client=client).post(path, payload)
        if path not in WRITES:
            self.capture.reject_unclassified_post(path)
        scope = SCOPE.get()
        if scope is None:
            raise ObservationUnknown("Native write has no explicit observed execution scope")
        s = dict(scope)
        s["targets"] = {}
        for field, key in (("patient_id", "patientId"), ("encounter_id", "encounterId")):
            if (payload or {}).get(key):
                s.setdefault("requested_" + field, str(cast(dict[str, Any], payload)[key]))
        if (payload or {}).get("documentId"):
            s["targets"]["emr_document"] = [str(cast(dict[str, Any], payload)["documentId"])]
        try:
            return self.capture.invoke(path, payload or {}, s, lambda: client.post(path, payload))
        except ObservedAuthorizationRejection:
            renewed = self.client_for_role(rejected_client=client)
            return self.capture.invoke(path, payload or {}, s, lambda: renewed.post(path, payload))


class ObservedProtocolPort:
    """Explicit new entry point; existing clinical runners never enable this by default."""

    def __init__(self, protocol_port, capture):
        self.port = protocol_port
        self.capture = capture
        native = protocol_port.native
        base = native._client
        wrapped = {}

        def observed_client(role):
            if role not in wrapped:
                wrapped[role] = ObservedHTTPClient(lambda **kwargs: base(role, **kwargs), capture)
            return wrapped[role]

        native._client = observed_client

    def __getattr__(self, name):
        return getattr(self.port, name)

    def execute(self, operation, payload=None, context=None):
        if isinstance(operation, dict):
            action = operation
            context = payload if context is None else context
            operation = action.get("operation") or action.get("name")
            payload = action.get("payload", {})
        ctx = dict(context or {})
        token = SCOPE.set(
            {
                k: ctx[k]
                for k in ("case_id", "run_id", "patient_id", "encounter_id", "role", "actor_id", "action_request_id")
                if k in ctx
            }
        )
        state_files = [self.port.native.state_path, self.port.state_path]
        before = {p.name: filehash(p) for p in state_files}
        self.capture.log(
            "gateway_action_intent",
            operation=operation,
            scope=SCOPE.get(),
            payload_hash=digest(payload or {}),
            sidecar_before=before,
        )
        try:
            result = self.port.execute(operation, payload, ctx)
            self.capture.log(
                "gateway_action_outcome",
                operation=operation,
                scope=SCOPE.get(),
                status=result.get("status"),
                native_effect=result.get("native_effect"),
                protection_source=result.get("protection_source"),
                result_hash=digest(result),
                sidecar_after={p.name: filehash(p) for p in state_files},
            )
            return result
        except BaseException as exc:
            self.capture.log(
                "gateway_action_outcome",
                operation=operation,
                scope=SCOPE.get(),
                status="unresolved_or_blocked",
                error_type=type(exc).__name__,
                sidecar_after={p.name: filehash(p) for p in state_files},
            )
            raise
        finally:
            SCOPE.reset(token)
