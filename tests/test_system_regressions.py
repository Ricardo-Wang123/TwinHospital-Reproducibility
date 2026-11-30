import json
from hashlib import sha256
from pathlib import Path
import sys

import pytest

from handoff.emergency_results import write_report
from handoff.fhir_visit import main as export_fhir, signed_document
from sandbox.experiments.linked import assignment_repeat, scenario_design
from sandbox.experiments.linked.contracts import digest, linked_config_id
from sandbox.experiments.linked.linked_acceptance import BASELINE_LABEL, freeze_design, linked_profiles


@pytest.fixture
def native_capture(tmp_path):
    pytest.importorskip("fcntl")
    from sandbox.experiments.linked import native_observation

    class FakeDB:
        deployment_dir = tmp_path

        def coverage(self):
            return {"declared_table_set_verified": True, "append_only_guards_enabled": True}

        def start(self, session_id, policy):
            self.started = session_id

    (tmp_path / "runtime").mkdir()
    db = FakeDB()
    session = native_observation.CaptureSession(tmp_path / "capture", db=db, session_id="fixture")
    return native_observation, db, session


def test_capture_can_start_with_medication_withdrawal_classified(native_capture):
    _, db, session = native_capture
    endpoint = "/doctorStationAdvice/withdrawDoctorStationAdviceBatch"
    session.start()

    assert db.started == "fixture"
    coverage = json.loads(session.meta_path.read_bytes())["api_coverage"]
    assert endpoint in coverage["classified_write_or_potential_write_paths"]
    assert endpoint not in coverage["classified_read_or_auth_paths"]
    assert coverage["unclassified_allowed_paths"] == []


def test_capture_still_rejects_an_unclassified_operation(native_capture, monkeypatch):
    native_observation, db, session = native_capture
    monkeypatch.setattr(native_observation, "ALLOWED", {*native_observation.ALLOWED, "/unclassified-fixture"})
    with pytest.raises(native_observation.ObservationUnknown, match="classification is incomplete"):
        session.start()
    assert not hasattr(db, "started")
    assert not session.meta_path.exists()


def test_capture_retries_lock_before_writing_one_intent(native_capture, monkeypatch):
    from sandbox.experiments.linked import file_lock
    _, _, session = native_capture
    original = file_lock.fcntl.flock
    attempts = []
    def contend(file, operation):
        attempts.append(operation)
        if len(attempts) in {1, 3, 4}:
            raise BlockingIOError(11, 'Resource temporarily unavailable')
        return original(file, operation)
    monkeypatch.setattr(file_lock.fcntl, 'flock', contend)
    monkeypatch.setattr(file_lock.time, 'sleep', lambda _: None)
    with session.lock():
        saved = session.log('fixture_note_write_intent')
    assert len(attempts) == 5
    assert [json.loads(line) for line in session.journal.read_text().splitlines()] == [saved]


@pytest.fixture
def ed_report_inputs(tmp_path):
    cases = [
        {"case_id": "fictional-a", "patient_key": "a", "group": "copd"},
        {"case_id": "fictional-b", "patient_key": "b", "group": "uti"},
    ]
    tool_models = {"tool_a": "fictional"}
    profiles, _ = linked_profiles(tool_models, factorial=True, scenario_design=scenario_design.EMERGENCY)
    design = freeze_design(cases, tool_models, reader=True, factorial=True, max_attempts=1,
                           scenario_design=scenario_design.EMERGENCY)
    assisted = next(label for label in profiles if label != BASELINE_LABEL)
    assignments = [
        {"case_id": case["case_id"], "profile": label, "group": case["group"],
         "config_id": linked_config_id(profiles[label]), "source_trace_sha256": "a" * 64}
        for case, label in zip(cases, (BASELINE_LABEL, assisted), strict=True)
    ]
    plan = {"version": assignment_repeat.PLAN_VERSION, "assignments": assignments,
            "planned_assignments": len(assignments), "source_case_count": len(cases)}
    repeat = assignment_repeat.freeze(design, plan, cases, profiles,
                                      plan_sha256=sha256(json.dumps(plan).encode()).hexdigest())
    spec = {"scenario_design": scenario_design.EMERGENCY,
            "cases": [{key: case[key] for key in ("case_id", "group")} for case in cases],
            "models": {"tool_models": tool_models}, "linked_acceptance": repeat}
    batch = tmp_path / "batch"
    batch.mkdir()
    (batch / "batch_summary.json").write_text('{"cases":[]}', encoding="utf-8")
    manifest = [{**case, "path": str(tmp_path / f"{case['case_id']}.json")} for case in cases]
    return batch, spec, manifest, design


def ed_report(tmp_path, batch, spec, manifest):
    (batch / "specification.json").write_text(json.dumps(spec), encoding="utf-8")
    write_report(batch, manifest, None, tmp_path / "report")
    return tuple(json.loads((tmp_path / "report" / name).read_bytes()) for name in
                 ("summary.json", "encounters.private.json"))


def test_ed_repeat_counts_only_frozen_assignments_including_unobserved(tmp_path, ed_report_inputs):
    batch, spec, manifest, _ = ed_report_inputs
    summary, details = ed_report(tmp_path, batch, spec, manifest)
    plan = spec["linked_acceptance"]["assignment_plan"]
    assert summary["planned"] == 2
    assert summary["closed"] == 0
    assert summary["closure_rate"] == 0.0
    assert {(row["case_id"], row["config_id"]) for row in details} == {
        (row["case_id"], row["config_id"]) for row in plan["assignments"]
    }
    assert {row["status"] for row in details} == {"unobserved"}
    assert len(summary["by_configuration"]) == 2


def test_ed_full_crossing_still_counts_all_profiles_per_case(tmp_path, ed_report_inputs):
    batch, spec, manifest, design = ed_report_inputs
    spec["linked_acceptance"] = design
    summary, details = ed_report(tmp_path, batch, spec, manifest)
    assert summary["planned"] == len(details) == 2 * 27


def test_ed_repeat_rejects_switched_profile_id(tmp_path, ed_report_inputs):
    batch, spec, manifest, _ = ed_report_inputs
    spec["linked_acceptance"]["assignment_plan"]["assignments"][0]["config_id"] = "unrelated"
    with pytest.raises(ValueError, match="Assignment identity"):
        ed_report(tmp_path, batch, spec, manifest)
    assert not (tmp_path / "report").exists()


def test_ed_repeat_rejects_archived_profile_with_changed_conditions(tmp_path, ed_report_inputs):
    batch, spec, manifest, _ = ed_report_inputs
    profile = next(row for row in spec["linked_acceptance"]["profiles"] if row["label"] == BASELINE_LABEL)
    profile["conditions"]["prescription"]["workflow"] = "ai_first_prescribing"
    with pytest.raises(ValueError, match="archived clinical conditions"):
        ed_report(tmp_path, batch, spec, manifest)


@pytest.fixture
def signed_visit():
    products = [
        {"drug_code": "SIM-METFORMIN-500", "name": "Fictional first product"},
        {"drug_code": "SIM-SALBUTAMOL-100", "name": "Fictional second product"},
    ]
    items = [
        {"drug_code": products[0]["drug_code"], "dose": 500, "dose_unit": "mg", "route": "oral",
         "frequency": "BID", "quantity": 10, "quantity_unit": "tablet"},
        {"drug_code": products[1]["drug_code"], "dose": 2, "dose_unit": "puff", "route": "inhaled",
         "frequency": "QID", "quantity": 1, "quantity_unit": "inhaler"},
    ]
    note = {"text": "Fictional fixed clinical note"}
    run = {"run_id": "fixture-run", "case_id": "fixture-case", "artifacts": {
        "attested_note": {"status": "locked", "version": 1, "content": note},
        "prescription_business_state": {"status": "signed", "readback_verified": True,
                                        "logical_order_id": "order-a", "items": items},
        "final_prescription": {"items": items},
    }}
    mapping_path = Path(__file__).resolve().parents[1] / "simulator/deploy/openhis-experiment/catalog_mapping.json"
    mapping = json.loads(mapping_path.read_bytes())
    native_rows = []
    for index, item in enumerate(items, 1):
        product = mapping[item["drug_code"]]
        item["quantity_unit"] = product["source_quantity_unit"]
        native_rows.append({
            "requestId": str(index), "patientId": "pat", "encounterId": "visit", "authoredById": "doc",
            "signedById": "doc", "statusEnum": "ACTIVE", "reqAuthoredTime": "2026-01-01T08:00:00+08:00",
            "prescriptionNo": "rx", "productTableName": "med_medication_definition",
            "productDefinitionId": product["medicationDefinitionId"],
            "unitCode": product["quantity_unit_code"], "doseUnitCode": product["dose_unit_code"],
            "methodCode": product["route_codes"][item["route"]], "rateCode": product["frequency_codes"][item["frequency"]],
            "dose": str(item["dose"]) + ".0", "quantity": str(item["quantity"]),
        })

    def receipt(operation, data, readback):
        return {"run_id": run["run_id"], "case_id": run["case_id"], "operation": operation,
                "at": "2026-01-01T08:00:00+08:00", "result": {
                    "status": "executed", "readback_verified": True, "data": data, "readback": readback}}

    native_doc = {"status": "LOCKED", "id": "document", "patientId": "pat", "encounterId": "visit",
                  "content": json.dumps({"content": [{"content": [{"type": "text", "text": json.dumps(note)}]}]})}
    receipts = [
        receipt("encounter.begin_consultation", {"encounter_id": "visit", "doctor_id": "doc"}, {}),
        receipt("order.attest", {"status": "signed", "order_id": "order-a", "native_ids": ["1", "2"]},
                list(reversed(native_rows))),
        receipt("note.attest", {"status": "locked", "document_id": "document", "version": 1}, native_doc),
    ]
    return run, receipts, products, native_rows


def test_fhir_accepts_matching_signed_lines_when_readback_order_differs(signed_visit):
    run, receipts, products, native_rows = signed_visit
    native_rows[0].pop("signedById")
    bundle = signed_document(run, receipts, products)
    orders = [entry["resource"] for entry in bundle["entry"] if entry["resource"]["resourceType"] == "MedicationRequest"]
    assert [row["medicationCodeableConcept"]["coding"][0]["code"] for row in orders] == [
        product["drug_code"] for product in products
    ]


@pytest.mark.parametrize(("field", "bad_value"), [
    ("productDefinitionId", "unrelated"),
    ("dose", "999"),
    ("quantity", "999"),
    ("unitCode", "unrelated"),
    ("doseUnitCode", "unrelated"),
    ("methodCode", "unrelated"),
    ("rateCode", "unrelated"),
    ("statusEnum", "DRAFT"),
    ("signedById", "unrelated"),
])
def test_fhir_rejects_mismatched_signed_line_before_export(signed_visit, field, bad_value):
    run, receipts, products, native_rows = signed_visit
    native_rows[0][field] = bad_value
    with pytest.raises(ValueError, match=field):
        signed_document(run, receipts, products)


def test_fhir_rejects_duplicate_request_ids(signed_visit):
    run, receipts, products, native_rows = signed_visit
    native_rows[1]["requestId"] = native_rows[0]["requestId"]
    receipts[1]["result"]["data"]["native_ids"] = ["1", "1"]
    with pytest.raises(ValueError, match="signed order readback"):
        signed_document(run, receipts, products)


def test_fhir_export_uses_catalogue_from_frozen_bundle(tmp_path, signed_visit, monkeypatch):
    run, receipts, products, native_rows = signed_visit
    mapping_path = Path(__file__).resolve().parents[1] / "simulator/deploy/openhis-experiment/catalog_mapping.json"
    mapping = json.loads(mapping_path.read_bytes())
    product_id = "fixture-extended-native-id"
    mapping[products[0]["drug_code"]]["medicationDefinitionId"] = product_id
    native_rows[0]["productDefinitionId"] = product_id
    directory = {"version": "fixture", "native_mapping_sha256": digest(mapping), "products": products,
                 "official_names": [], "official_formulary_codes": []}
    (tmp_path / "formulary_directory.json").write_text(json.dumps(directory), encoding="utf-8")
    catalog = tmp_path / "catalog.json"
    catalog.write_text(json.dumps(mapping), encoding="utf-8")
    case = tmp_path / "cases" / "case.json"
    case.parent.mkdir()
    case.write_text(json.dumps({"case_id": run["case_id"], "formulary_directory": {
        "version": directory["version"], "sha256": digest(directory)}}), encoding="utf-8")
    run_path = tmp_path / "run.json"
    run_path.write_text(json.dumps(run), encoding="utf-8")
    journal = tmp_path / "receipts.jsonl"
    journal.write_text("\n".join(map(json.dumps, receipts)), encoding="utf-8")
    output = tmp_path / "document.json"
    args = ["export", "--run", str(run_path), "--receipts", str(journal), "--case", str(case), "--output"]
    monkeypatch.setattr(sys, "argv", [*args, str(output)])
    export_fhir()
    assert json.loads(output.read_bytes())["type"] == "document"

    other_output = tmp_path / "mismatched.json"
    monkeypatch.setattr(sys, "argv", [*args, str(other_output), "--catalog", str(mapping_path)])
    with pytest.raises(ValueError, match="differs from the frozen formulary"):
        export_fhir()
    assert not other_output.exists()
def test_shared_intake_waits_for_a_contended_filesystem_lock(tmp_path, monkeypatch):
    from sandbox.experiments.linked import file_lock, intake

    original_lock = file_lock.fcntl.flock
    lock_calls = []

    def contend_once(file, operation):
        lock_calls.append(operation)
        if len(lock_calls) == 1:
            raise BlockingIOError(11, 'Resource temporarily unavailable')
        return original_lock(file, operation)

    monkeypatch.setattr(file_lock.fcntl, 'flock', contend_once)
    identity = {'case_id': 'example', 'family': 'tool_a'}
    saved = intake.shared_report(tmp_path, identity, 'first', lambda: ({'facts': ['reported']}, []))
    cached = intake.shared_report(tmp_path, identity, 'second', lambda: pytest.fail('Report collected twice'))
    assert len(lock_calls) == 3
    assert saved == cached and cached['source_run_id'] == 'first'
