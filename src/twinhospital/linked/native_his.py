"""Current whale OpenHIS adapter for an isolated local experiment.

Only the allowlisted application APIs are callable. HTTP writes are never retried
blindly: request intent is journalled before dispatch. Native effects and runtime
sidecar protections are reported separately. Application LOCKED is not a CA signature.
"""

from __future__ import annotations

import base64
import calendar
import copy
import datetime as dt
import hashlib
import json
import os
import secrets
import threading
from pathlib import Path
from typing import Any, cast
from urllib.parse import urlsplit
from zoneinfo import ZoneInfo

import requests

from twinhospital.linked.chart import HistoryChart
from twinhospital.linked.file_lock import acquire_exclusive
from twinhospital.linked.native_readback import VALID_SIGNED_REQUEST_STATES
from twinhospital.paths import DEPLOY_DIR


class NativeError(RuntimeError):
    pass


class NativeBlocked(NativeError):
    pass


class NativeTransportError(NativeError):
    pass


class NativeUnauthorized(NativeError):
    def __init__(self, path):
        super().__init__("HTTP 401 on " + path)
        self.path = path


class NativeRejected(NativeError):
    def __init__(self, path, message):
        super().__init__(message)
        self.path = path


# OpenHIS creates a user-scoped login-session row during context selection.
_AUTH_CONTEXT_LOCK = threading.Lock()


def isolated_port():
    port = int(os.environ.get("TH_OPENHIS_PORT", "28081"))
    project = os.environ.get("TH_OPENHIS_PROJECT", "twinhospital-exp")
    if port != 28081 and not (28082 <= port <= 28199 and project.startswith("twinhospital-exp-smoke-")):
        raise NativeBlocked("An alternate loopback port requires a dedicated isolated smoke project.")
    return port


def digest(value):
    return hashlib.sha256(
        json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode()
    ).hexdigest()


def write_private(path, value, *, indent: int | None = 2):
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    # indent=None writes one line through the C encoder, about 4x faster: the state files are rewritten after every operation.  # noqa: E501
    text = json.dumps(value, ensure_ascii=False, indent=indent)
    temp = path.with_name(path.name + "." + secrets.token_hex(5) + ".tmp")
    fd = os.open(temp, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as f:
        f.write(text)
        f.flush()
        os.fsync(f.fileno())
    os.replace(temp, path)


HOSPITAL_TIME_ZONE = ZoneInfo("Asia/Shanghai")


def now():
    return dt.datetime.now(HOSPITAL_TIME_ZONE).replace(tzinfo=None).isoformat(timespec="seconds")


ALLOWED = {
    "/auth/login",
    "/auth/selectTenant",
    "/auth/selectHospital",
    "/auth/selectOrganizationUnit",
    "/auth/getAvailableOrganizations",
    "/patient/createPatient",
    "/patient/getPatient",
    "/patient/getPatientPage",
    "/outpatientRegistration/loadRegisterFormInit",
    "/outpatientRegistration/listPractitioners",
    "/outpatientRegistration/listBookableSlotHints",
    "/outpatientRegistration/preRegisterSettlement",
    "/outpatientRegistration/payRegisterFee",
    "/outpatientRegistration/pageClinicRegisters",
    "/doctorStationEncounterManage/startOutpatientReception",
    "/doctorStationEncounterManage/pageOutpatientInfoForDoctorStation",
    "/doctorStationAdvice/initDoctorStationAdvice",
    "/doctorStationAdvice/pageDoctorStationAdviceCatalog",
    "/doctorStationAdvice/listDoctorStationAdvice",
    "/doctorStationAdvice/getEncounterAdviceDefaultContract",
    "/doctorStationAdvice/saveDoctorStationAdviceDraftBatch",
    "/doctorStationAdvice/signDoctorStationAdviceBatch",
    "/doctorStationAdvice/withdrawDoctorStationAdviceBatch",
    "/doctorStationDiagnosis/getConditionDefinitionMetadata",
    "/doctorStationDiagnosis/saveDoctorDiagnosis",
    "/doctorStationDiagnosis/getEncounterDiagnosis",
    "/documentType/getList",
    "/document/getList",
    "/document/create",
    "/document/save",
    "/document/getContent",
    "/document/submit",
    "/document/changeLockState",
    "/outpatientCharge/loadPendingChargeItems",
    "/outpatientCharge/preSettleOutpatientCharges",
    "/outpatientCharge/confirmOutpatientChargeSettlement",
    "/outpatientCharge/printChargeReceipt",
    "/outpatientRefund/listOriginalPayChannelCodes",
    "/outpatientPharmacyDispense/loadPharmacyDispensePageInit",
    "/outpatientPharmacyDispense/pageEncounterMedicationDispenseSlips",
    "/outpatientPharmacyDispense/savePrepareOutpatientMedicationDispense",
    "/outpatientPharmacyDispense/dispenseOutpatientMedications",
    "/outpatientPharmacyDispenseRecord/pageOutpatientPharmacyDispenseRecords",
}


class OpenHISClient:
    def __init__(self, base_url="http://127.0.0.1:28081/api/app", *, timeout=45, session=None):
        u = urlsplit(base_url)
        if (
            u.scheme != "http"
            or u.hostname not in ("127.0.0.1", "localhost", "::1")
            or u.port != isolated_port()
            or u.path.rstrip("/") != "/api/app"
            or u.query
            or u.fragment
            or u.username
        ):
            raise NativeBlocked("Native adapter accepts only the isolated loopback /api/app endpoint")
        self.base = base_url.rstrip("/")
        self.timeout = timeout
        self.session = session or requests.Session()
        self.session.trust_env = False
        self.token = None
        self.identity = {}
        self.session_expires_at = None

    def session_needs_renewal(self):
        return (
            self.session_expires_at is not None and dt.datetime.now(dt.UTC).timestamp() + 60 >= self.session_expires_at
        )

    def post(self, path, payload=None):
        if path not in ALLOWED:
            raise NativeBlocked("Operation not allowlisted: " + path)
        headers = {"Content-Type": "application/json"}
        if self.token:
            headers["Authorization"] = "Bearer " + self.token
        try:
            response = self.session.post(
                self.base + path, json=payload or {}, headers=headers, timeout=self.timeout, allow_redirects=False
            )
            if response.status_code == 401:
                raise NativeUnauthorized(path)
            if response.status_code in {502, 503, 504}:
                raise NativeTransportError("Temporary HTTP " + str(response.status_code) + " on " + path)
            if response.status_code != 200:
                raise NativeError("HTTP " + str(response.status_code) + " on " + path)
            body = response.json()
        except (requests.RequestException, ValueError) as e:
            raise NativeTransportError("Unconfirmed response from " + path) from e
        if not isinstance(body, dict) or body.get("success") is not True:
            code = body.get("errorCode", "UNKNOWN") if isinstance(body, dict) else "INVALID_RESPONSE"
            msg = str(body.get("message", ""))[:240] if isinstance(body, dict) else ""
            error = path + " rejected " + str(code) + ": " + msg
            if isinstance(body, dict) and body.get("success") is False:
                raise NativeRejected(path, error)
            raise NativeError(error)
        return body.get("data")

    def login(self, username, password, *, tenant="1", hospital="322663105141149696", organization=None):
        with _AUTH_CONTEXT_LOCK:
            data = self.post("/auth/login", {"userName": username, "password": password})
            self.token = cast(dict[str, Any], data)["accessToken"]
            self.identity = cast(dict[str, Any], data).get("user", {})
            self.post("/auth/selectTenant", {"tenantId": str(tenant)})
            self.post("/auth/selectHospital", {"hospitalId": str(hospital)})
            if organization:
                self.post("/auth/selectOrganizationUnit", {"organizationUnitId": str(organization)})
        # The expiry claim schedules renewal. OpenHIS still authenticates every request.
        self.session_expires_at = None
        try:
            encoded = self.token.split(".")[1]
            claims = json.loads(base64.urlsafe_b64decode(encoded + "=" * (-len(encoded) % 4)))
            expiry = claims.get("exp") if isinstance(claims, dict) else None
            if type(expiry) in (int, float):
                self.session_expires_at = expiry
        except (IndexError, ValueError):
            pass
        return {
            "authenticated": True,
            "user_id": str(self.identity.get("id")),
            "practitioner_id": str(self.identity.get("practitionerId") or ""),
        }


ROLE_SETTINGS = {
    "doctor": ("zhangsining", "322663218269917184", "8200000000000000204"),
    "cashier": ("songzixi", "322663815429754880", "8200000000000000209"),
    "pharmacist": ("zhengzhihe", "8100000000000000018", "8200000000000000210"),
    "pharmacist_preparer": ("zhaozhiyan", "8100000000000000018", "8200000000000000215"),
}
SIGNED_REQUEST_POLICY_VERSION = "native-signed-request-state-2"


class NativeOpenHISPort:
    backend_name = "openhis_whale_native"

    def __init__(
        self,
        state_dir,
        *,
        credentials_path=None,
        base_url="http://127.0.0.1:28081/api/app",
        clients=None,
        catalog_mapping=None,
        diagnosis_mapping=None,
        document_type="OUTPATIENT",
        defer_consultation_start=False,
        audit_accounts=False,
        observation_deploy=None,
    ):
        self.root = Path(state_dir)
        self.root.mkdir(parents=True, exist_ok=True, mode=0o700)
        self.state_path = self.root / "native_state.json"
        self.journal = self.root / "native_operations.jsonl"
        self.state = (
            json.loads(self.state_path.read_bytes())
            if self.state_path.exists()
            else {"bindings": {}, "idempotency": {}, "cases": {}}
        )
        self.clients = clients or {}
        self.credentials_path = (
            Path(credentials_path)
            if credentials_path
            else DEPLOY_DIR / "openhis-experiment/runtime/accounts/credentials.json"
        )
        self.diagnosis_mapping = (
            diagnosis_mapping
            if diagnosis_mapping is not None
            else json.loads((DEPLOY_DIR / "openhis-experiment/diagnosis_mapping.json").read_text())
        )
        self.defer_consultation_start = defer_consultation_start
        self.base_url = base_url
        self.catalog_mapping = catalog_mapping or {}
        self.document_type = document_type
        self.audit_accounts = audit_accounts
        self.observation_deploy = observation_deploy
        self._account_log = None
        self._lock = threading.RLock()

    def _client(self, role, *, rejected_client=None) -> Any:
        if role == "pharmacist_preparer":
            raise NativeBlocked("The designated preparing practitioner has no workflow login")
        with self._lock:
            cached = self.clients.get(role)
            if (
                cached is None
                or cached is getattr(rejected_client, "client", rejected_client)
                or (isinstance(cached, OpenHISClient) and cached.session_needs_renewal())
            ):
                if self.credentials_path.stat().st_mode & 0o077:
                    raise NativeBlocked("Credentials must have mode 0600")
                credentials = json.loads(self.credentials_path.read_text())
                username, org, pid = ROLE_SETTINGS[role]
                c = OpenHISClient(self.base_url)
                c.login(username, credentials[username], organization=org)
                self.clients[role] = c
            client = self.clients[role]
            if self._account_log is not None:
                from twinhospital.linked.native_accounts import RecordingClient

                return RecordingClient(client, role, self._account_log, self._save)
            return client

    def write_accounts(self):
        return {
            key: row["write_accounts"] for key, row in self.state["idempotency"].items() if row.get("write_accounts")
        }

    def recover_payment_draft(self, binding, charge_ids):
        """A lost pre-settlement response cannot authorize creating another payment draft."""
        from twinhospital.linked.native_observation import IsolatedObservationDB, q

        db = IsolatedObservationDB(self.observation_deploy)
        rows = db.value(
            "SELECT coalesce(json_agg(json_build_object('paymentDraftId',id::text,'displayAmount',display_amount,"
            "'charges',charge_item_ids)), '[]') FROM fin_payment_reconciliation WHERE NOT is_deleted "
            f"AND status_enum='DRAFT' AND encounter_id={q(binding['encounter_id'])} "
            f"AND patient_id={q(binding['patient_id'])} AND enterer_id={q(ROLE_SETTINGS['cashier'][2])}"
        )
        matches = [r for r in rows if sorted(r["charges"].split(",")) == sorted(charge_ids)]
        if len(matches) != 1:
            raise NativeTransportError("Unconfirmed payment draft could not be uniquely read back")
        return matches[0]

    def _save(self):
        write_private(self.state_path, self.state, indent=None)

    def _event(self, event):
        fd = os.open(self.journal, os.O_CREAT | os.O_APPEND | os.O_WRONLY, 0o600)
        with os.fdopen(fd, "a", encoding="utf-8") as f:
            f.write(json.dumps(event, ensure_ascii=False) + "\n")

    def _binding(self, ctx):
        key = ctx["run_id"] + ":" + ctx["case_id"]
        b = self.state["bindings"].get(key)
        if not b:
            raise NativeBlocked("Encounter not registered for this case/run")
        for field in ("patient_id", "encounter_id"):
            if ctx.get(field) and str(ctx[field]) != str(b[field]):
                raise NativeBlocked("Cross-patient/encounter target rejected")
        return b

    def execute(self, operation, payload=None, context=None):
        if isinstance(operation, dict):
            action = operation
            context = payload if context is None else context
            operation = action.get("operation") or action.get("name")
            payload = action.get("payload", {})
        payload = payload or {}
        ctx = dict(context or {})
        if not ctx.get("run_id") or not ctx.get("case_id"):
            raise NativeBlocked("Missing case/run identity")
        op = str(operation)
        from twinhospital.linked.native_pharmacy import OPERATORS

        if op in OPERATORS:
            actor, _ = OPERATORS[op]
            if ctx.get("actor_id") != actor + "-1" or ctx.get("role") != actor or not ctx.get("idempotency_key"):
                raise NativeBlocked("Pharmacy operation requires its designated NPC session and idempotency key")
        key = ctx.get("idempotency_key") or digest([ctx["run_id"], ctx["case_id"], op, payload])
        finger = digest([op, payload, ctx.get("patient_id"), ctx.get("encounter_id"), ctx.get("role")])
        with self._lock:
            lockfd = os.open(self.root / "native.lock", os.O_CREAT | os.O_RDWR, 0o600)
            try:
                acquire_exclusive(lockfd)
                if self.state_path.exists():
                    self.state = json.loads(self.state_path.read_bytes())
                old = self.state["idempotency"].get(key)
                if old:
                    if old["fingerprint"] != finger:
                        raise NativeBlocked("Idempotency key reused with changed payload")
                    if old["state"] == "complete" and op != "dispense.read":
                        result = copy.deepcopy(old["result"])
                        result["status"] = "replayed"
                        return result
                    order = (
                        self._binding(ctx).get("orders", {}).get(payload.get("order_id"), {})
                        if op in {"order.attest", "order.review"}
                        else {}
                    )
                    resumable = {"order.attest": "prepared", "order.review": "signed"}
                    observe_note = op == old.get("operation") and op in {
                        "note.attest",
                        "note.revise",
                        "encounter.record_disposition",
                    }
                    observe_registration = op == old.get("operation") == "registration.create"
                    if not (observe_note or observe_registration or op in OPERATORS) and (
                        not order.get("course") or order.get("status") != resumable.get(op)
                    ):
                        raise NativeBlocked("Previous request is unresolved; reconcile native state before retry")
                role = ctx.get("role", "")
                if op in (
                    "order.save",
                    "order.attest",
                    "note.attest",
                    "consultation.save",
                    "encounter.begin_consultation",
                    "encounter.record_disposition",
                ) and role not in ("doctor", "physician", "attending_physician"):
                    raise NativeBlocked("Only physician role may write or attest clinical outputs")
                if op == "order.review" and role != "pharmacist":
                    raise NativeBlocked("Only the pharmacy role may write a pharmacy review")
                if op in ("note.save", "note.revise") and role not in (
                    "doctor",
                    "physician",
                    "attending_physician",
                    "scribe",
                ):
                    raise NativeBlocked("Draft recording role not authorized")
                if op in ("history.index", "history.query", "history.read") and role not in (
                    "doctor",
                    "physician",
                    "attending_physician",
                    "pharmacist",
                ):
                    raise NativeBlocked("Hospital history is restricted to clinical staff views")
                if op == "history.import" and role not in (
                    "administrator",
                    "administrative",
                    "doctor",
                    "physician",
                    "attending_physician",
                ):
                    raise NativeBlocked("History import is restricted to the encounter runtime")
                if op != "registration.create":
                    self._binding(ctx)
                pending: dict[str, Any] = {"state": "in_flight", "fingerprint": finger, "operation": op}
                if self.audit_accounts:
                    pending["write_accounts"] = (old or {}).get("write_accounts", [])
                if op == "registration.create" and (old is None or old.get("registration_v2")):
                    pending["registration_v2"] = True
                self.state["idempotency"][key] = pending
                self._save()
                try:
                    self._account_log = pending.get("write_accounts")
                    result = self._dispatch(
                        op, payload, ctx, recovering=old is not None and not pending.get("registration_v2")
                    )
                    self.state["idempotency"][key].update(state="complete", result=result)
                    self._save()
                except Exception as e:
                    self.state["idempotency"][key].update(state="unresolved", error=type(e).__name__)
                    self._save()
                    self._event(
                        {
                            "at": now(),
                            "run_id": ctx["run_id"],
                            "case_id": ctx["case_id"],
                            "operation": op,
                            "idempotency_key": key,
                            "request_hash": digest(payload),
                            "status": "unresolved",
                            "error_type": type(e).__name__,
                            "error": str(e)[:300],
                        }
                    )
                    raise
                finally:
                    self._account_log = None
                self._event(
                    {
                        "at": now(),
                        "run_id": ctx["run_id"],
                        "case_id": ctx["case_id"],
                        "operation": op,
                        "idempotency_key": key,
                        "request_hash": digest(payload),
                        "result": result,
                    }
                )
                return result
            finally:
                os.close(lockfd)

    def _result(self, data, readback, *, native=True, source="native_service_and_runtime_gateway"):
        return {
            "status": "executed",
            "data": data,
            "readback": readback,
            "readback_verified": True,
            "native_effect": native,
            "protection_source": source,
            "backend": self.backend_name,
        }

    def _read_valid_signed_order(self, b, order):
        ids = [str(x) for x in order.get("native_ids", [])]
        if not ids or len(set(ids)) != len(ids):
            raise NativeBlocked("Signed native request identities invalid")
        pair = {"patientId": b["patient_id"], "encounterId": b["encounter_id"]}
        rows = self._client("doctor").post("/doctorStationAdvice/listDoctorStationAdvice", pair).get("content", [])
        selected = [r for r in rows if str(r.get("requestId")) in ids]
        if len(selected) != len(ids) or len({str(r.get("requestId")) for r in selected}) != len(ids):
            raise NativeBlocked("Signed native requests not completely observed")
        principal = ROLE_SETTINGS["doctor"][2]
        for row in selected:
            if (
                str(row.get("patientId")) != b["patient_id"]
                or str(row.get("encounterId")) != b["encounter_id"]
                or row.get("statusEnum") not in VALID_SIGNED_REQUEST_STATES
                or not row.get("reqAuthoredTime")
                or not row.get("prescriptionNo")
                or str(row.get("authoredById")) != principal
                or (row.get("signedById") and str(row["signedById"]) != principal)
            ):
                raise NativeBlocked("Native request is not in an authorized payable signed state")
        return selected

    def _dispatch(self, op, p, ctx, *, recovering=False):
        from twinhospital.linked import native_pharmacy

        if op in native_pharmacy.OPERATORS:
            return native_pharmacy.dispatch(self, op, p, ctx)
        if op == "registration.create":
            return self._register(p, ctx, legacy_recovery=recovering)
        b = self._binding(ctx)
        pair = {"patientId": b["patient_id"], "encounterId": b["encounter_id"]}
        store = b.setdefault("artifacts", {})
        if op == "encounter.begin_consultation":
            c = self._client("doctor")
            principal = str(c.identity.get("practitionerId") or "")
            if principal != ROLE_SETTINGS["doctor"][2]:
                raise NativeBlocked("Authenticated doctor principal mismatch")
            c.post(
                "/doctorStationEncounterManage/startOutpatientReception",
                {"encounterId": b["encounter_id"], "doctorId": principal, "operatorId": principal},
            )
            rb = self.read_encounter(ctx)
            if rb.get("statusEnum") != "IN_PROGRESS" or str(rb.get("doctorId")) != principal:
                raise NativeError("Native reception transition/operator not observed")
            b["consultation_started"] = True
            return self._result(
                {"status": "in_progress", "encounter_id": b["encounter_id"], "doctor_id": principal}, rb
            )
        if op == "encounter.record_disposition":
            from twinhospital.linked.ed_destination import record_native

            return record_native(self, p, b, pair)
        if op == "diagnosis.catalogue":
            return self._diagnosis_catalogue(pair, p)
        if op == "consultation.save":
            return self._save_consultation(p, ctx, b, pair)
        if op in ("history.import", "handoff.save"):
            name = {"history.import": "history", "handoff.save": "handoff", "consultation.save": "consultation"}[op]
            store[name] = copy.deepcopy(p)
            self._save()
            read = json.loads(self.state_path.read_bytes())["bindings"][ctx["run_id"] + ":" + ctx["case_id"]][
                "artifacts"
            ][name]
            if op == "history.import" and "fhir_history" in read.get("history", {}):
                receipt = {
                    "artifact": "history",
                    "source_hash": digest(read["history"]),
                    "resources": len(read["history"]["fhir_history"]["entry"]),
                }
                return self._result(receipt, receipt, native=False, source="persistent_runtime_sidecar")
            return self._result(read, read, native=False, source="persistent_runtime_sidecar")
        if op in ("history.index", "history.query"):
            # Chart selection is bound to the encounter, never a caller-provided ID.
            allowed = (
                {"history"}
                if op == "history.index"
                else {"section", "encounter_key", "term", "offset", "limit", "release_before_seconds"}
            )
            if set(p) - allowed:
                raise NativeBlocked("Unsupported chart query fields")
            if op == "history.index" and "history" in p:
                if store.get("history") is not None and store["history"].get("history") != p["history"]:
                    raise NativeBlocked("A chart index cannot replace the imported history")
                store["history"] = {"history": copy.deepcopy(p["history"])}
                self._save()
            read = json.loads(self.state_path.read_bytes())["bindings"][ctx["run_id"] + ":" + ctx["case_id"]][
                "artifacts"
            ].get("history")
            if not isinstance(read, dict) or not isinstance(read.get("history"), dict):
                raise NativeBlocked("History not imported for this encounter")
            chart = HistoryChart(read["history"])
            chart_hash = digest(read["history"])
            if op == "history.index":
                value = chart.initial_view()
                field = "history"
                store["history_index"] = {
                    "source_hash": chart_hash,
                    "chart_version": value.get("schema_version", "bounded_history_v1"),
                }
                self._save()
            else:
                value = chart.query(**p)
                field = "page"
            return self._result(
                {field: value},
                {"artifact": "history", "source_hash": chart_hash, "read_from_persisted_sidecar": True},
                native=False,
                source="persistent_runtime_sidecar",
            )
        if op in ("history.read", "handoff.read"):
            name = op.split(".")[0]
            value = store.get(name)
            if value is None:
                raise NativeBlocked("Artifact not persisted")
            if name == "history" and "fhir_history" in value.get("history", {}):
                chart = HistoryChart(value["history"]).initial_view()
                return self._result(
                    {"history": chart},
                    {"artifact": "history", "read_from_persisted_sidecar": True},
                    native=False,
                    source="persistent_runtime_sidecar",
                )
            return self._result(value, value, native=False, source="persistent_runtime_sidecar")
        if op in ("note.save", "note.revise"):
            return self._save_note(p, ctx, b, pair, recover_revision=recovering and op == "note.revise")
        if op == "note.attest":
            return self._attest_note(p, b, pair)
        if op == "order.save":
            return self._save_order(p, ctx, b, pair)
        if op == "order.attest":
            order = b["orders"].get(p.get("order_id"))
            if not order:
                raise NativeBlocked("Unknown order")
            c = self._client("doctor")
            c.post(
                "/doctorStationAdvice/signDoctorStationAdviceBatch",
                {
                    **pair,
                    "signTargets": [
                        {"productTableName": "med_medication_definition", "requestId": rid}
                        for rid in order["native_ids"]
                    ],
                },
            )
            try:
                selected = self._read_valid_signed_order(b, order)
            except NativeBlocked as exc:
                raise NativeError("Native signed order not verified after signature request") from exc
            order["status"] = "signed"
            return self._result(
                {"order_id": p["order_id"], "status": "signed", "native_ids": order["native_ids"]}, selected
            )
        raise NativeBlocked("Unsupported operation " + op)

    def _registration_row(self, client, progress, *, legacy=False):
        day = dt.date.fromisoformat(progress["date"])
        primary = progress.get("draft") or progress.get("payment") or {}
        expected = primary.get("encounterId")
        rows = client.post(
            "/outpatientRegistration/pageClinicRegisters",
            {
                "dateFrom": (day - dt.timedelta(days=int(legacy))).isoformat(),
                "dateTo": (day + dt.timedelta(days=1)).isoformat(),
                "patientId": progress["patient_id"],
                "pageNo": 1,
                "pageSize": 100,
            },
        )
        matches = [
            row for row in rows.get("content", []) if not expected or str(row.get("encounterId")) == str(expected)
        ]
        if not matches:
            raise NativeTransportError("Registered encounter has not been read back for this patient and date")
        if len(matches) != 1 or matches[0].get("statusEnum") in {"CANCELLED", "ENTERED_IN_ERROR"}:
            raise NativeBlocked("Existing registration is ambiguous or cancelled; reconcile it before continuing")
        return matches[0]

    def _registration_form(self, client):
        organization = ROLE_SETTINGS["doctor"][1]
        init = client.post(
            "/outpatientRegistration/loadRegisterFormInit",
            {
                "organizationId": organization,
                "practitionerId": ROLE_SETTINGS["doctor"][2],
            },
        )
        contract = next(
            (
                x["value"]
                for x in init.get("contractOptions", [])
                if init.get("contractCategoryById", {}).get(str(x["value"])) in ("SELF_PAY", "SELF")
                or x.get("label") == "自费"
            ),
            None,
        )
        if not contract:
            raise NativeBlocked("No verified self-pay contract")
        service = next(
            (x["value"] for x in init.get("serviceTypeOptions", []) if str(x["value"]) == "322957264586018816"), None
        )
        if not service:
            raise NativeBlocked("Expected ordinary outpatient service unavailable")
        return str(contract), service

    def _registration_patient(self, client, demographics, key, progress):
        code = hashlib.sha256(key.encode()).hexdigest()
        if "identity" not in progress:
            age = int(demographics.get("age", demographics.get("age_years", 55)) or 55)
            year = dt.date.fromisoformat(progress["date"]).year - min(max(age, 18), 89)
            for attempt in range(12):
                token = hashlib.sha256((key + ":identity:" + str(attempt)).encode()).hexdigest()
                month = int(token[4:8], 16) % 12 + 1
                day = int(token[8:12], 16) % calendar.monthrange(year, month)[1] + 1
                birth = f"{year:04d}-{month:02d}-{day:02d}"
                base = "99" + str(int(token[:4], 16) % 10000).zfill(4) + birth.replace("-", "")
                base += str(int(token[12:18], 16) % 999 + 1).zfill(3)
                weights = [7, 9, 10, 5, 8, 4, 2, 1, 6, 3, 7, 9, 10, 5, 8, 4, 2]
                identity = base + "10X98765432"[sum(int(n) * w for n, w in zip(base, weights)) % 11]  # noqa: B905
                matches = client.post("/patient/getPatientPage", {"pageNo": 1, "pageSize": 100, "keyword": identity})
                if not matches.get("content"):
                    break
            else:
                raise NativeBlocked("Synthetic identity allocation exhausted; no record adopted")
            patient = {
                "name": "虚构实验" + code[:10],
                "genderEnum": "FEMALE"
                if str(demographics.get("sex", demographics.get("gender", ""))).lower() in ("f", "female", "女")
                else "MALE",
                "birthDate": birth + " 00:00:00",
                "idCard": identity,
                "phone": "000" + str(int(code[:8], 16) % 100000000).zfill(8),
                "activeFlag": True,
                "patientIdInfoList": [],
            }
            progress["identity"] = identity
            self._save()
            created = client.post("/patient/createPatient", patient)
            patient_id = created.get("patientId", created.get("id")) if isinstance(created, dict) else created
            if patient_id is None:
                raise NativeTransportError("Patient creation receipt has no patient ID")
            progress["patient_id"] = str(patient_id)
            self._save()
        if "patient_id" not in progress:
            matches = client.post(
                "/patient/getPatientPage",
                {
                    "pageNo": 1,
                    "pageSize": 100,
                    "keyword": progress["identity"],
                },
            ).get("content", [])
            matches = [row for row in matches if row.get("name") == "虚构实验" + code[:10]]
            if len(matches) > 1:
                raise NativeBlocked("Patient creation is ambiguous; reconcile it before continuing")
            if not matches:
                raise NativeTransportError("Patient creation has not been read back")
            progress["patient_id"] = str(matches[0].get("patientId", matches[0].get("id")))
        patient = client.post("/patient/getPatient", {"value": progress["patient_id"]})
        if patient.get("idCard") != progress["identity"] or patient.get("name") != "虚构实验" + code[:10]:
            raise NativeBlocked("Registration patient identity could not be verified")
        return patient

    def _read_legacy_registration(self, client, ctx, key):
        if not self.journal.is_file():
            raise NativeBlocked("An older unresolved registration has no read-back evidence")
        observed = None
        with self.journal.open() as journal:
            for line in journal:
                event = json.loads(line)
                if (event.get("run_id"), event.get("case_id"), event.get("operation"), event.get("error")) == (
                    ctx["run_id"],
                    ctx["case_id"],
                    "registration.create",
                    "Registered encounter not observed",
                ):
                    observed = event
        if observed is None:
            raise NativeBlocked("The older registration has no confirmed attempt to recover by read-back")
        code = hashlib.sha256(key.encode()).hexdigest()
        name = "虚构实验" + code[:10]
        phone = "000" + str(int(code[:8], 16) % 100000000).zfill(8)
        matches = client.post(
            "/patient/getPatientPage",
            {
                "pageNo": 1,
                "pageSize": 100,
                "keyword": name,
            },
        ).get("content", [])
        matches = [row for row in matches if row.get("name") == name]
        if len(matches) != 1:
            raise NativeBlocked("The older synthetic patient cannot be identified uniquely")
        patient_id = str(matches[0].get("patientId", matches[0].get("id")))
        patient = client.post("/patient/getPatient", {"value": patient_id})
        if patient.get("name") != name or patient.get("phone") != phone or not patient.get("idCard"):
            raise NativeBlocked("The older synthetic patient identity could not be verified")
        contract, _ = self._registration_form(client)
        return {
            "date": observed["at"][:10],
            "identity": patient["idCard"],
            "patient_id": patient_id,
            "contract": contract,
            "draft_started": True,
            "payment_started": True,
            "legacy": True,
        }

    def _register(self, payload, ctx, *, legacy_recovery=False):
        client = self._client("cashier")
        demographics = payload.get("demographics", {})
        key = ctx["run_id"] + ":" + ctx["case_id"]
        if key in self.state["bindings"]:
            raise NativeBlocked("Case/run already registered")
        registrations = self.state.setdefault("registrations", {})
        if key not in registrations:
            registrations[key] = (
                self._read_legacy_registration(client, ctx, key)
                if legacy_recovery
                else {"date": dt.datetime.now(HOSPITAL_TIME_ZONE).date().isoformat()}
            )
            self._save()
        progress = registrations[key]
        patient = self._registration_patient(client, demographics, key, progress)
        patient_id = progress["patient_id"]
        if not progress.get("draft_started"):
            contract, service = self._registration_form(client)
            progress["contract"] = contract
            request = {
                "patientId": patient_id,
                "name": patient["name"],
                "gender": patient["genderEnum"],
                "birthDate": patient["birthDate"][:10],
                "idCardNo": progress["identity"],
                "phone": patient["phone"],
                "organizationId": ROLE_SETTINGS["doctor"][1],
                "practitionerId": ROLE_SETTINGS["doctor"][2],
                "serviceTypeId": service,
                "contractId": contract,
                "ybRegisterFee": False,
                "ybUseAcctPay": False,
            }
            slots = client.post(
                "/outpatientRegistration/listBookableSlotHints",
                {
                    "organizationId": request["organizationId"],
                    "practitionerId": request["practitionerId"],
                    "healthcareServiceId": service,
                    "registrationDate": progress["date"],
                },
            )
            slot = next((row for row in slots.get("hints", []) if (row.get("remainingCount") or 0) > 0), None)
            if slot:
                request["slotId"] = slot["slotId"]
            progress["draft_started"] = True
            self._save()
            progress["draft"] = client.post("/outpatientRegistration/preRegisterSettlement", request)
            self._save()

        if not progress.get("payment_started"):
            draft = progress.get("draft")
            if not draft or not draft.get("paymentDraftId"):
                row = self._registration_row(client, progress)
                if not row.get("paymentDraftId") or row.get("amount") is None or row.get("paymentId"):
                    raise NativeBlocked("Registration draft could not be verified as unpaid")
                draft = {
                    "encounterId": row["encounterId"],
                    "paymentDraftId": row["paymentDraftId"],
                    "totalAmount": row["amount"],
                }
                progress["draft"] = draft
            progress["payment_started"] = True
            self._save()
            progress["payment"] = client.post(
                "/outpatientRegistration/payRegisterFee",
                {
                    "paymentDraftId": str(draft["paymentDraftId"]),
                    "paymentDetails": [{"payChannelCode": "CASH", "payAmount": draft["totalAmount"]}],
                },
            )
            self._save()

        record = self._registration_row(client, progress, legacy=progress.get("legacy", False))
        payment_id = record.get("paymentId")
        if not payment_id or record.get("statusEnum") == "PLANNED":
            raise NativeTransportError("Registration payment has not been read back")
        encounter_id = str(record["encounterId"])
        payment = progress.get("payment") or {
            "encounterId": encounter_id,
            "paymentId": payment_id,
            "evidence": "observed_registration_payment",
        }
        if str(payment.get("paymentId")) != str(payment_id):
            raise NativeBlocked("Registration payment read-back did not match the existing payment")
        b = {
            "case_id": ctx["case_id"],
            "run_id": ctx["run_id"],
            "patient_id": patient_id,
            "encounter_id": encounter_id,
            "contract_id": progress["contract"],
            "patient_key": payload.get("patient_key"),
            "registration_name": patient["name"],
            "registration_business_date": progress["date"],
            "artifacts": {},
            "orders": {},
            "registration_payment_id": str(payment_id),
            "registration_demographics_provenance": {
                "name": "constructed_unique_identifier",
                "id_card": "constructed_nonclinical_identifier",
                "phone": "constructed_nonclinical_identifier",
                "date_of_birth": "constructed_hash_date_for_registration_only",
                "source_age": demographics.get("age", demographics.get("age_years")),
                "source_age_status": demographics.get("age_status"),
                "must_not_use_for_clinical_age": True,
            },
        }
        if not self.defer_consultation_start:
            doctor = self._client("doctor")
            doctor.post(
                "/doctorStationEncounterManage/startOutpatientReception",
                {
                    "encounterId": encounter_id,
                    "doctorId": ROLE_SETTINGS["doctor"][2],
                    "operatorId": ROLE_SETTINGS["doctor"][2],
                },
            )
            b["consultation_started"] = True
        self.state["bindings"][key] = b
        self.state["cases"].setdefault(ctx["case_id"], []).append(key)
        del registrations[key]
        return self._result(
            {"patient_id": patient_id, "encounter_id": encounter_id},
            {"patient": patient, "registration": record, "registration_payment": payment},
        )

    def read_encounter(self, ctx):
        # Fresh native observer read, not an idempotency-cached response.
        b = self._binding(ctx)
        name = b.get("registration_name")
        if not name:
            raise NativeBlocked("Versioned registration name required for scoped native encounter read")
        c = self._client("doctor")
        rows = c.post(
            "/doctorStationEncounterManage/pageOutpatientInfoForDoctorStation",
            {"staffPractitionerId": ROLE_SETTINGS["doctor"][2], "keyword": name, "pageNo": 1, "pageSize": 10},
        )
        found = next(
            (
                x
                for x in rows.get("content", [])
                if str(x.get("encounterId")) == b["encounter_id"] and str(x.get("patientId")) == b["patient_id"]
            ),
            None,
        )
        if not found:
            raise NativeError("Bound native encounter not observed")
        return found

    def _diagnosis_catalogue(self, pair, p=None):
        p = p or {}
        if set(p) - {"codes"}:
            raise NativeBlocked("Unsupported diagnosis catalogue query fields")
        requested = p.get("codes")
        missing = []
        candidate_pairs = []
        exact_keys = set()
        if requested is None:
            selected = [m for m in self.diagnosis_mapping.values() if m.get("default_visible", True)]
        else:
            if (
                not isinstance(requested, list)
                or len(requested) > 32
                or any(
                    not isinstance(d, dict)
                    or not {"code", "system"} <= set(d) <= {"code", "system", "display"}
                    or any(not isinstance(value, str) or not value.strip() for value in d.values())
                    for d in requested
                )
            ):
                raise NativeBlocked("Diagnosis lookup requires at most 32 explicit code/system pairs")
            selected = []
            for entry in requested:
                code = entry["code"]
                mapping = self.diagnosis_mapping.get(code)
                if mapping is None and "." not in code and len(code) > 3:
                    mapping = self.diagnosis_mapping.get(code[:3] + "." + code[3:])
                if mapping and mapping["system"] == entry["system"]:
                    if mapping not in selected:
                        selected.append(mapping)
                    exact_keys.add((mapping["system"], mapping["code"]))
                elif mapping:
                    if mapping not in selected:
                        selected.append(mapping)
                    missing.append({**entry, "reason": "exact_code_present_in_other_declared_system"})
                    candidate_pairs.append((entry, (mapping["system"], mapping["code"])))
                else:
                    from twinhospital.linked.diagnosis_codes import display_candidates

                    matches = display_candidates(entry, self.diagnosis_mapping.values())
                    for item in matches:
                        if item not in selected:
                            selected.append(item)
                        candidate_pairs.append((entry, (item["system"], item["code"])))
                    missing.append(
                        {
                            **entry,
                            "reason": "display_candidates_for_review"
                            if matches
                            else "not_in_configured_source_vocabulary",
                        }
                    )
        c = self._client("doctor")
        verified = {}
        evidence = []
        for mapping in selected:
            code = mapping["code"]
            rows = c.post(
                "/doctorStationDiagnosis/getConditionDefinitionMetadata",
                {"keyword": code, "pageNo": 1, "pageSize": 100},
            )
            page = 1
            seen = set()
            while True:
                content = rows.get("content", rows.get("records", []))
                found = next(
                    (
                        x
                        for x in content
                        if str(x.get("conditionDefinitionId", x.get("id"))) == mapping["conditionDefinitionId"]
                    ),
                    None,
                )
                if found or len(content) < 100:
                    break
                identities = {str(x.get("conditionDefinitionId", x.get("id"))) for x in content}
                if not identities - seen:
                    raise NativeError("Native diagnosis catalogue pagination did not advance")
                seen.update(identities)
                page += 1
                rows = c.post(
                    "/doctorStationDiagnosis/getConditionDefinitionMetadata",
                    {"keyword": code, "pageNo": page, "pageSize": 100},
                )
            if not found:
                raise NativeBlocked("Native diagnosis definition not found: " + code)
            if found.get("conditionCode") != code:
                raise NativeBlocked("Native diagnosis code mismatch")
            verified[(mapping["system"], code)] = {
                k: mapping[k] for k in ("code", "display", "system", "code_version") if k in mapping
            }
            evidence.append(found)
        items = [item for key, item in verified.items() if requested is None or key in exact_keys]
        candidates = [
            {
                "requested": copy.deepcopy(entry),
                "matches": [copy.deepcopy(verified[key])],
                "selection": "physician_must_confirm_current_encounter_concept_and_system_not_an_automatic_crosswalk",
            }
            for entry, key in candidate_pairs
        ]
        return self._result(
            {
                "items": items,
                "unmapped": missing,
                "total_catalogue_entries": len(self.diagnosis_mapping),
                "coding_candidates": candidates,
                "catalogue_is_shortlist": requested is None,
            },
            evidence,
        )

    def _save_consultation(self, p, ctx, b, pair):
        diagnoses = p.get("content", {}).get("diagnoses")
        if not isinstance(diagnoses, list) or not diagnoses:
            raise NativeBlocked("Physician-generated structured diagnoses required for native settlement")
        if sum(x.get("primary") is True for x in diagnoses) != 1:
            raise NativeBlocked("Exactly one primary diagnosis required")
        c = self._client("doctor")
        children = []
        for index, d in enumerate(diagnoses):
            m = self.diagnosis_mapping.get(d.get("code"))
            if not m or d.get("system") != m["system"] or d.get("certainty") not in ("working", "confirmed"):
                raise NativeBlocked("Unmapped/invalid physician diagnosis")
            children.append(
                {
                    "conditionDefinitionId": m["conditionDefinitionId"],
                    "conditionCode": m["code"],
                    "conditionDefinitionName": m["display"],
                    "mainDiagnosisFlag": 1 if d["primary"] else 0,
                    "diagnosisSortNo": index + 1,
                    "verificationStatusEnum": 1 if d["certainty"] == "working" else 4,
                    "diagnosisDesc": json.dumps(d, ensure_ascii=False),
                }
            )
        saved = c.post("/doctorStationDiagnosis/saveDoctorDiagnosis", {**pair, "diagnosisChildList": children})  # noqa: F841
        rb = c.post("/doctorStationDiagnosis/getEncounterDiagnosis", pair)
        rows = rb.get("diagnosisList", rb.get("content", []))
        observed = {str(x.get("conditionDefinitionId")) for x in rows}
        if observed != {x["conditionDefinitionId"] for x in children}:
            raise NativeError("Native consultation diagnoses not verified")
        b.setdefault("artifacts", {})["consultation"] = copy.deepcopy(p)
        self._save()
        sidecar = json.loads(self.state_path.read_bytes())["bindings"][ctx["run_id"] + ":" + ctx["case_id"]][
            "artifacts"
        ]["consultation"]
        return self._result(
            {**sidecar, "native_fields": ["diagnoses"], "sidecar_fields": ["content", "transcript"]},
            {"native_diagnoses": rb, "sidecar_content_hash": digest(sidecar)},
        )

    def _read_bound_note(self, client, note, pair):
        actual = client.post("/document/getContent", {"documentId": note["native_id"]})
        if str(actual["id"]) != note["native_id"] or any(str(actual[key]) != value for key, value in pair.items()):
            raise NativeBlocked("Native document identity or encounter mismatch")
        return actual

    def _save_note(self, p, ctx, b, pair, *, recover_revision=False):
        c = self._client("doctor")
        note = b.get("note")
        logical = p["note_id"]
        if note:
            if logical != note["logical_id"] or note["status"] == "locked":
                raise NativeBlocked("Cannot overwrite locked/other note")
            if p.get("expected_version") != note["version"]:
                raise NativeBlocked("Stale note version")
        else:
            if recover_revision:
                raise NativeBlocked("No known document for the interrupted revision")
            from twinhospital.linked.ed_destination import FORM_TYPE

            types = c.post("/documentType/getList", {"enabled": True})
            eligible = [x for x in types if x.get("categoryCode") == "OUTPATIENT" and x.get("code") != FORM_TYPE]
            selected = next(
                (x for x in eligible if x.get("code") == self.document_type), eligible[0] if eligible else None
            )
            if not selected:
                raise NativeBlocked("No outpatient document type")
            made = c.post("/document/create", {**pair, "documentTypeCode": selected["code"]})
            note = {"logical_id": logical, "native_id": str(made["id"]), "version": 0, "status": "draft"}
            b["note"] = note
        content = {
            "type": "doc",
            "content": [
                {
                    "type": "paragraph",
                    "content": [{"type": "text", "text": json.dumps(p["content"], ensure_ascii=False, sort_keys=True)}],
                }
            ],
        }
        target_hash = digest(p["content"])
        rb = None
        if recover_revision:
            from twinhospital.linked.native_readback import document_body

            observed = self._read_bound_note(c, note, pair)
            parent_hash = note["content_hash"]
            actual_hash = digest(document_body(observed))
            if (
                observed.get("status") != "DRAFT"
                or parent_hash == target_hash
                or actual_hash not in {parent_hash, target_hash}
            ):
                raise NativeBlocked("Cannot reconcile the interrupted note revision against its saved content")
            if actual_hash == target_hash:
                rb = observed
        if rb is None:
            text = json.dumps(content, ensure_ascii=False, sort_keys=True)
            c.post("/document/save", {"documentId": note["native_id"], "content": text, "saveVersion": True})
            rb = self._read_bound_note(c, note, pair)
        got = rb.get("content")
        got = json.loads(got) if isinstance(got, str) else got
        if got != content:
            raise NativeError("Document content read-back mismatch")
        note["version"] += 1
        note["content_hash"] = target_hash
        note["status"] = "draft"
        return self._result(
            {
                "note_id": logical,
                "document_id": note["native_id"],
                "version": note["version"],
                "status": "draft",
                "version_protection": "runtime_gateway",
                "native_writer_role": "doctor",
                "content_author_role": ctx.get("role"),
            },
            rb,
        )

    def _attest_note(self, payload, binding, pair):
        from twinhospital.linked.native_readback import document_body

        note = binding.get("note")
        if not note or payload.get("note_id") != note["logical_id"] or payload.get("version") != note["version"]:
            raise NativeBlocked("Note version/identity mismatch")

        client = self._client("doctor")
        identity = {"documentId": note["native_id"]}

        def read_note():
            actual = self._read_bound_note(client, note, pair)
            if digest(document_body(actual)) != note["content_hash"]:
                raise NativeBlocked("Persisted note content differs from the version to sign")
            return actual

        readback = read_note()
        status = readback.get("status")
        if status not in {"DRAFT", "SUBMITTED", "LOCKED"}:
            raise NativeBlocked("Unexpected native document state before signing")
        if status == "DRAFT":
            client.post("/document/submit", identity)
        if status != "LOCKED":
            client.post("/document/changeLockState", {**identity, "action": "LOCK"})
            readback = read_note()
        if readback.get("status") != "LOCKED":
            raise NativeError("Native note lock not observed")
        note["status"] = "locked"
        self._save()
        return self._result(
            {
                "status": "locked",
                "version": note["version"],
                "document_id": note["native_id"],
                "attestation_kind": "physician_role_application_lock",
            },
            readback,
        )

    def _save_order(self, p, ctx, b, pair):
        logical = p["order_id"]
        items = p.get("items") or []
        if logical in b["orders"]:
            raise NativeBlocked("Order exists; use new revision ID")
        name_only = (
            isinstance(items, list)
            and bool(items)
            and all(isinstance(item, dict) and set(item) == {"name", "drug_code"} for item in items)
        )
        if not name_only:
            raise NativeBlocked("Expected catalogue medication names and codes")
        billing_quantity = {"value": 1, "unit": "catalogue_unit", "source": "system_default"}
        names, definitions = set(), set()
        medications = []
        for item in items:
            name, code = item["name"], item["drug_code"]
            mapping = self.catalog_mapping.get(code, {}) if isinstance(code, str) else {}
            definition = mapping.get("medicationDefinitionId")
            unit = mapping.get("quantity_unit_code")
            if (
                not isinstance(name, str)
                or not name.strip()
                or name in names
                or not definition
                or not unit
                or str(definition) in definitions
            ):
                raise NativeBlocked("Each named medication requires a distinct mapped product with a billing unit")
            names.add(name)
            definitions.add(str(definition))
            # OpenHIS defaults the draft to one unit, but its charge assembler
            # reads the raw request. Its route and frequency columns reject NULL.
            medications.append(
                {
                    "medicationDefinitionId": str(definition),
                    "quantity": billing_quantity["value"],
                    "unitCode": unit,
                    "methodCode": "",
                    "rateCode": "",
                }
            )
        encoded = {"medications": medications, "frequency_normalizations": [], "dose_unit_mappings": []}
        c = self._client("doctor")
        lines = []
        frequency_normalizations = encoded["frequency_normalizations"]
        dose_unit_mappings = encoded["dose_unit_mappings"]
        for med in encoded["medications"]:
            med.update(contractId=b["contract_id"], remark="TwinHospital synthetic experiment " + ctx["run_id"])
            lines.append(
                {"lineOp": "CREATE", "productTableName": "med_medication_definition", "medicationPayload": med}
            )
        made = c.post("/doctorStationAdvice/saveDoctorStationAdviceDraftBatch", {**pair, "lines": lines})
        ids = [str(x) for x in made.get("newMedicationRequestIds", [])]
        rows = c.post("/doctorStationAdvice/listDoctorStationAdvice", pair).get("content", [])
        selected = [x for x in rows if str(x.get("requestId")) in ids]
        by_id = {str(row["requestId"]): row for row in selected}
        if len(ids) != len(items) or len(selected) != len(items) or set(by_id) != set(ids) or len(by_id) != len(ids):
            raise NativeError("Prescription lines not observed")
        selected = [by_id[rid] for rid in ids]
        for row, item, mapped in zip(selected, items, lines):  # noqa: B905
            med = mapped["medicationPayload"]
            expected_fields = {
                "patientId": pair["patientId"],
                "encounterId": pair["encounterId"],
                "productDefinitionId": med["medicationDefinitionId"],
            }
            expected_fields.update(adviceDisplayName=item["name"], unitCode=med["unitCode"])
            for field, expected in expected_fields.items():
                if str(row.get(field)) != str(expected):
                    raise NativeError("Prescription " + field + " read-back mismatch")
        b["orders"][logical] = {
            "native_ids": ids,
            "status": "draft",
            "parent_order_id": p.get("parent_order_id"),
            "items": items,
            "frequency_normalizations": frequency_normalizations,
            "dose_unit_mappings": dose_unit_mappings,
        }
        result = {
            "order_id": logical,
            "status": "draft",
            "native_ids": ids,
            "frequency_normalizations": frequency_normalizations,
            "dose_unit_mappings": dose_unit_mappings,
            "instruction_evidence": None,
        }
        result["named_items"] = copy.deepcopy(items)
        result["billing_quantity"] = billing_quantity
        return self._result(result, selected)

    def snapshot(self, case_id):
        return {
            "backend": self.backend_name,
            "case_id": case_id,
            "bindings": [copy.deepcopy(self.state["bindings"][k]) for k in self.state["cases"].get(case_id, [])],
            "native_claim_scope": "native API read-back; version/idempotency/role gateway are separately recorded",
        }
