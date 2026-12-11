"""Record the authenticated OpenHIS identity at each native write without changing its receipt."""

from twinhospital.linked.native_his import ROLE_SETTINGS

WRITE_ACCOUNTS = {
    "registration.create": "cashier",
    "encounter.begin_consultation": "doctor",
    "consultation.save": "doctor",
    "order.save": "doctor",
    "order.attest": "doctor",
    "note.save": "doctor",
    "note.revise": "doctor",
    "note.attest": "doctor",
    "encounter.record_disposition": "doctor",
    "charge.settle": "cashier",
    "dispense.prepare": "pharmacist",
    "dispense.issue": "pharmacist",
}

# Each completed write must have a matching authenticated POST or a replay of that POST.
WRITE_PATHS = {
    "registration.create": "/outpatientRegistration/payRegisterFee",
    "encounter.begin_consultation": "/doctorStationEncounterManage/startOutpatientReception",
    "consultation.save": "/doctorStationDiagnosis/saveDoctorDiagnosis",
    "order.save": "/doctorStationAdvice/saveDoctorStationAdviceDraftBatch",
    "order.attest": "/doctorStationAdvice/signDoctorStationAdviceBatch",
    "note.save": "/document/save",
    "note.revise": "/document/save",
    "note.attest": "/document/changeLockState",
    "encounter.record_disposition": "/document/changeLockState",
    "charge.settle": "/outpatientCharge/confirmOutpatientChargeSettlement",
    "dispense.prepare": "/outpatientPharmacyDispense/savePrepareOutpatientMedicationDispense",
    "dispense.issue": "/outpatientPharmacyDispense/dispenseOutpatientMedications",
}
NOTE_PATHS = frozenset({"/document/create", "/document/save", "/document/submit", "/document/changeLockState"})
ADDITIONAL_PATHS = {
    "registration.create": {"/patient/createPatient", "/outpatientRegistration/preRegisterSettlement"},
    "charge.settle": {"/outpatientCharge/preSettleOutpatientCharges"},
    "note.save": NOTE_PATHS,
    "note.revise": NOTE_PATHS,
    "note.attest": NOTE_PATHS,
    "encounter.record_disposition": NOTE_PATHS,
}

# These v4 operations read OpenHIS or persist only in the local gateway.
NO_HOSPITAL_WRITE = {
    "diagnosis.catalogue",
    "dispense.read",
    "handoff.read",
    "handoff.save",
    "history.import",
    "history.index",
    "history.query",
    "history.read",
    "order.history",
    "personnel.registry",
    "queue.enter",
    "queue.read",
}


class RecordingClient:
    def __init__(self, client, role, log, persist):
        self.client, self.role, self.log, self.persist = client, role, log, persist

    def __getattr__(self, name):
        return getattr(self.client, name)

    def post(self, path, payload=None):
        from twinhospital.linked.native_observation import WRITES

        if path not in WRITES:
            return self.client.post(path, payload)
        identity = self.client.identity
        row = {
            "path": path,
            "session": self.role,
            "username": identity.get("userName"),
            "user_id": str(identity.get("id") or ""),
            "practitioner_id": str(identity.get("practitionerId") or ""),
            "active": identity.get("isActive") is True and not identity.get("isLockedOut"),
        }
        if identity.get("name"):
            row["name"] = identity["name"]
            row["surname"] = identity.get("surname") or ""
        self.log.append(row)
        self.persist()
        response = self.client.post(path, payload)
        if isinstance(response, dict) and path in {"/document/save", "/document/submit"}:
            row["document"] = {key: response.get(key) for key in ("id", "createdBy", "updatedBy", "savedByName")}
            self.persist()
        return response


def matches_session(row, account, doctor_id):
    pid = doctor_id if account == "doctor" else ROLE_SETTINGS[account][2]
    return (
        row["session"] == account
        and row["username"] == ROLE_SETTINGS[account][0]
        and bool(row["user_id"])
        and row["practitioner_id"] == pid
        and row["active"] is True
    )
