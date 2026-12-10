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
            self.current_request = None
            self.quarantined = False
            self.rows = []
            self.mutations = []

        def control(self):
            return {'session_id': self.started, 'request_id': self.current_request,
                    'quarantined': self.quarantined}

        def snapshot(self, scope):
            return list(self.rows)

        def frame(self, session, request):
            assert session == self.started and self.current_request is None
            self.current_request = request

        def request_events(self, session, request):
            return [row for row in self.mutations if row['request_window_id'] == request]

        def clear_frame(self, session, request):
            assert session == self.started and self.current_request == request
            self.current_request = None

        def quarantine(self, session, reason):
            self.quarantined = True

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


def test_gateway_can_log_during_another_workers_native_write(native_capture, monkeypatch):
    from concurrent.futures import ThreadPoolExecutor
    import os
    from types import SimpleNamespace
    from handoff.native_reconcile import unresolved_requests
    from sandbox.experiments.linked.trace_evidence import prepare_capture

    module, _, session = native_capture
    session.start()
    synced = []
    fsync = os.fsync

    def record_sync(fd):
        fsync(fd)
        if os.path.samestat(os.fstat(fd), session.journal.stat()):
            synced.append(json.loads(session.journal.read_bytes().splitlines()[-1])['event'])

    monkeypatch.setattr(os, 'fsync', record_sync)

    def gateway_read(*args):
        assert synced[-1] == 'gateway_action_intent'
        return {'status': 'ok'}

    port = SimpleNamespace(native=SimpleNamespace(_client=None, state_path=session.root / 'native.json'),
                           state_path=session.root / 'protocol.json', execute=gateway_read)
    gateway = module.ObservedProtocolPort(port, session)
    with ThreadPoolExecutor(max_workers=1) as worker:
        def dispatch():
            assert synced == ['business_request_intent']
            worker.submit(gateway.execute, 'diagnosis.catalogue', {},
                          {'run_id': 'reader', 'action_request_id': 'read'}).result(timeout=5)
            return {}

        session.invoke('/document/save', {}, {'run_id': 'writer', 'action_request_id': 'save'}, dispatch)

    assert synced == ['business_request_intent', 'gateway_action_intent',
                      'gateway_action_outcome', 'business_request_outcome']
    assert unresolved_requests(session.journal) == []
    journal = [json.loads(line) for line in session.journal.read_bytes().splitlines()]
    index = prepare_capture({'journal': journal}, {})
    assert [row['event'] for row in index['write_journal_by_run']['writer']] == [synced[0], synced[3]]
    assert [row['event'] for row in index['gateway_by_run']['reader']] == synced[1:3]
    assert not {'native_write_windows_overlap_or_repeat', 'native_outcome_not_uniquely_bound'} & set(index['errors'])


@pytest.mark.parametrize('failure', ['expired_session', 'rejected_without_write', 'rejected_with_mutation', 'timeout'])
def test_observed_client_renews_only_when_rejection_is_proven(native_capture, failure):
    from types import SimpleNamespace
    from sandbox.experiments.linked.native_his import NativeTransportError, NativeUnauthorized

    module, db, capture = native_capture
    capture.start()
    path = '/doctorStationDiagnosis/saveDoctorDiagnosis'
    calls = []

    class Client:
        def __init__(self, generation):
            self.generation = generation

        def post(self, endpoint, payload):
            calls.append((self.generation, endpoint))
            if endpoint == path and self.generation == 0:
                if failure == 'timeout':
                    raise NativeTransportError('unconfirmed')
                if failure == 'rejected_with_mutation':
                    db.mutations.append({'request_window_id': db.current_request, 'event_id': 1})
                raise NativeUnauthorized(endpoint)
            return {'accepted': True}

    original, renewed = Client(0), Client(1)
    holder = {'client': original}
    refreshes = []

    def client_for_role(role, *, rejected_client=None):
        assert role == 'doctor'
        if rejected_client is not None:
            refreshes.append(rejected_client)
            holder['client'] = renewed
        return holder['client']

    native = SimpleNamespace(_client=client_for_role)
    module.ObservedProtocolPort(SimpleNamespace(native=native), capture)
    client = native._client('doctor')
    client.post('/doctorStationDiagnosis/getEncounterDiagnosis')
    if failure == 'expired_session':
        holder['client'] = renewed  # The native client on the next call has already rotated.
    token = module.SCOPE.set({'case_id': 'fictional', 'encounter_id': 'fictional'})
    try:
        if failure in {'expired_session', 'rejected_without_write'}:
            assert client.post(path) == {'accepted': True}
            assert not db.quarantined and db.current_request is None
        else:
            error = NativeUnauthorized if failure == 'rejected_with_mutation' else NativeTransportError
            with pytest.raises(error):
                client.post(path)
            assert db.quarantined and db.current_request
            with pytest.raises(module.ObservationUnknown):
                client.post(path)
    finally:
        module.SCOPE.reset(token)
    writes = [generation for generation, endpoint in calls if endpoint == path]
    assert writes == {'expired_session': [1], 'rejected_without_write': [0, 1],
                      'rejected_with_mutation': [0], 'timeout': [0]}[failure]
    assert refreshes == ([original] if failure == 'rejected_without_write' else [])
    assert capture.dispatch_blocked.is_set() == (failure in {'rejected_with_mutation', 'timeout'})


def test_ed_scheduler_preserves_technical_attempt_and_retries_the_same_assignment(tmp_path, monkeypatch):
    from types import SimpleNamespace
    from threading import Event
    from sandbox.experiments.linked import continuation, run_batch, technical_attempts
    from sandbox.experiments.linked.linked_acceptance import attempt_label

    refs = [{'case_id': name} for name in ('technical', 'clinical', 'uncertain', 'provider')]
    profile = {'label': BASELINE_LABEL, 'config_id': 'fixed-config'}
    acceptance = {'profiles': [profile], 'factorial': False}
    calls = []

    def execute(ref, *, acceptance_profile, acceptance_attempt, **kwargs):
        cid = ref['case_id']
        calls.append((cid, acceptance_profile, acceptance_attempt))
        status, error, events = 'completed', None, []
        if cid in ('technical', 'uncertain') and acceptance_attempt == 1:
            status, error = 'failed', 'TechnicalWorkflowFailure'
            if cid == 'uncertain':
                events = [{'event': 'business_request_outcome', 'status': 'unresolved_exception'}]
        elif cid == 'clinical':
            status, error = 'incomplete_clinical_decision', 'ClinicalDecisionIncomplete'
        elif cid == 'provider' and sum(call[0] == cid for call in calls) == 1:
            status, error = 'waiting_retry', 'EncounterDeferred'
        key = attempt_label(acceptance_profile, acceptance_attempt)
        path = tmp_path / cid / key / 'run.json'
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps({'status': status, 'error_type': error, 'events': events,
                                    'technical_failure_code': 'model_output_contract_invalid'}))
        return {'attempts': {key: {'status': status, 'config_id': profile['config_id'],
                                   'error_type': error, 'result_path': str(path)}}}

    queue = continuation.run_retry_queue
    monkeypatch.setattr(continuation, 'run_retry_queue', lambda *a, **kw: queue(*a, retry_seconds=0, **kw))
    monkeypatch.setattr(run_batch, 'execute_case_reference', execute)
    monkeypatch.setattr(run_batch, '_acceptance_progression_checks', lambda *a, **kw: {'verified': True})
    monkeypatch.setattr(run_batch, '_batch_stopped', lambda *a: False)
    args = SimpleNamespace(workers=1, workflow_policy_data=None)
    log = tmp_path / 'batch_sessions.jsonl'
    indices, _ = run_batch.execute_continuation_schedule(refs, acceptance, args=args, config={}, mapping={},
        ledger=None, batch_root=tmp_path, stop_event=Event(),
        specification={'execution_policy': {'technical_attempt_recovery': technical_attempts.POLICY}},
        session_log=log, session_id='test')
    assert calls == [(x['case_id'], BASELINE_LABEL, 1) for x in refs] + [
        ('technical', BASELINE_LABEL, 2), ('provider', BASELINE_LABEL, 1)]
    tech = indices[0]
    assert tech['attempts'][BASELINE_LABEL]['attempt_number'] == 2
    assert tech['prior_attempts'][BASELINE_LABEL][0]['technical_failure_code'] == 'model_output_contract_invalid'
    assert indices[1]['attempts'][BASELINE_LABEL]['status'] == 'incomplete_clinical_decision'
    assert 'technical_failure_code' not in indices[2]['attempts'][BASELINE_LABEL]
    assert indices[3]['attempts'][BASELINE_LABEL]['dispatch_number'] == 2
    saved = json.loads((tmp_path / 'technical' / 'attempts.json').read_bytes())
    assert saved == tech
    archive = technical_attempts.archive(indices, None)['attempts']
    assert [row['selected_for_report'] for row in archive if row['case_id'] == 'technical'] == [False]
    assert any(row['event'] == 'technical_assignment_retry_queued'
               for row in map(json.loads, log.read_text().splitlines()))


@pytest.mark.parametrize(('code', 'category'), [
    ('repeated_clinical_inquiry', 'repeated_interaction'),
    ('model_output_contract_invalid', 'model_output_format'),
    ('clinical_source_mismatch', 'clinical_evidence_delivery'),
    ('prescription_validation_failed', 'prescription_encoding_or_validation'),
    ('model_service_interruption', 'model_service_interruption'),
    ('openhis_readback_mismatch', 'openhis_write_or_readback'),
])
def test_paper_halt_counts_only_the_dispatch_trigger(tmp_path, monkeypatch, code, category):
    from threading import Event
    from types import SimpleNamespace
    from handoff.medication_name_results import workflow_halt_summary
    from sandbox.experiments.linked import run_batch, technical_attempts
    from sandbox.experiments.linked.linked_acceptance import attempt_label

    profiles = [{'label': BASELINE_LABEL, 'config_id': 'fixed-config'}]
    refs = [{'case_id': case, 'group': 'copd'} for case in ('first', 'next')]
    calls = []

    def execute(ref, *, acceptance_profile, acceptance_attempt, **kwargs):
        calls.append(ref['case_id'])
        path = tmp_path / f"{ref['case_id']}.json"
        path.write_text(json.dumps({'run_id': ref['case_id'], 'status': 'failed',
                                    'error_type': 'TechnicalWorkflowFailure', 'technical_failure_code': code,
                                    'events': [{'event': 'role_response_corrected', 'sequence': 1},
                                               {'event': 'run_failed', 'sequence': 2}]}))
        key = attempt_label(acceptance_profile, acceptance_attempt)
        return {'attempts': {key: {'status': 'failed', 'config_id': 'fixed-config', 'result_path': str(path)}}}

    monkeypatch.setattr(run_batch, 'execute_case_reference', execute)
    monkeypatch.setattr(run_batch, '_batch_stopped', lambda *a: False)
    spec = {'execution_policy': {'technical_attempt_recovery': technical_attempts.POLICY,
                                 'app_iii_halt_logging': 'first_classified_terminal_anomaly_per_session'}}
    args = SimpleNamespace(workers=1, workflow_policy_data=None)
    log = tmp_path / 'batch_sessions.jsonl'
    run_batch.record_batch_event(log, 'batch_session_started', session_id='pilot')
    records, trigger = run_batch.execute_continuation_schedule(refs, {'profiles': profiles, 'factorial': False},
        args=args, config={}, mapping={}, ledger=None, batch_root=tmp_path, stop_event=Event(),
        specification=spec, session_log=log, session_id='pilot')
    run_batch.record_batch_event(log, 'batch_session_finished', session_id='pilot')
    assert calls == ['first'] and trigger['category'] == category
    assert records[1]['attempts'][BASELINE_LABEL]['status'] == 'not_run_workflow_halt'
    assignments = {(ref['case_id'], 'fixed-config'): ref for ref in refs}
    counts, incidents = workflow_halt_summary(tmp_path, spec, assignments, {'session_started_at': 'pilot'})
    assert len(incidents) == 1 and incidents[0]['reason_code'] == code
    assert sum(row['total'] for row in counts['counts'].values()) == 1
    assert counts['counts'][category]['copd'] == 1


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


def test_fhir_export_refuses_name_based_runs(signed_visit):
    run, receipts, products, _ = signed_visit
    run["medication_names_only"] = True
    with pytest.raises(ValueError, match="Name-based ED runs"):
        signed_document(run, receipts, products)


def test_private_location_guard_covers_the_whole_checkout(tmp_path):
    from handoff.run import CHECKOUT, require_private_location
    # data/ is outside simulator/ and, apart from the frozen cohort, not ignored by Git.
    with pytest.raises(ValueError, match='outside the checkout'):
        require_private_location(CHECKOUT / 'data' / 'fixture_extract', 'Keep it outside the checkout.')
    require_private_location(tmp_path / 'bundle', 'Keep it outside the checkout.')


def test_code_fingerprint_hashes_every_engine_module_it_imports():
    import ast
    import hashlib
    import sys
    from sandbox.experiments.linked import run_batch, study_registration

    root = Path(run_batch.__file__).resolve().parents[4]
    simulator = root / 'simulator'
    hashes = {root / study_registration.code_path(name): value
              for name, value in run_batch.code_fingerprint().items()}
    external = sys.stdlib_module_names | {'camel', 'requests', 'certifi', 'urllib3', 'openai', 'pydantic',
                                          'jsonschema', 'json_repair', 'openpyxl', 'yaml', 'dotenv'}
    pending = [simulator / name for name in ('handoff/run.py', 'handoff/inputs.py',
                                             'sandbox/experiments/linked/run_batch.py')]
    seen = set()
    while pending:
        path = pending.pop()
        if path in seen:
            continue
        seen.add(path)
        assert hashes.get(path) == hashlib.sha256(path.read_bytes()).hexdigest(), path
        for node in ast.walk(ast.parse(path.read_text(encoding='utf-8-sig'))):
            if isinstance(node, ast.Import):
                names, base = [alias.name for alias in node.names], simulator
            elif isinstance(node, ast.ImportFrom):
                names = [node.module] if node.module else [alias.name for alias in node.names]
                base = path.parents[node.level - 1] if node.level else simulator
            else:
                continue
            for name in names:
                if base == simulator and name.split('.')[0] in external:
                    continue
                module = base.joinpath(*name.split('.'))
                options = (module.with_suffix('.py'), module / '__init__.py')
                resolved = next((candidate for candidate in options if candidate.is_file()), None)
                if resolved:
                    pending.append(resolved)
                if isinstance(node, ast.ImportFrom) and module.is_dir():
                    # Namespace packages have no __init__.py. Resolve their imported modules too.
                    for alias in node.names:
                        child = module / (alias.name + '.py')
                        if child.is_file():
                            pending.append(child)
                        elif resolved is None:
                            raise AssertionError((path, node.lineno, child))
                else:
                    assert resolved, (path, node.lineno, name)

    for name in ('sandbox/experiments/visibility.py', 'tools/batch_chains.py', 'handoff/physician_sheet.py'):
        assert simulator / name in seen


@pytest.mark.parametrize(("reference", "expected"), [
    ({"code": "E11.9", "icd_version": 10}, True),
    ({"code": "25000", "icd_version": 9}, None),
])
def test_product_code_report_scores_the_initial_diagnosis_like_the_name_report(reference, expected):
    from handoff.ed_metrics import artifact_measures, score_primary_diagnosis
    diagnoses = [{"code": "E11.65", "system": "http://hl7.org/fhir/sid/icd-10-cm", "primary": True}]
    run = {"artifacts": {"prescribing_attempts": [{"assessment": {"diagnoses": diagnoses}}]}, "events": [], "calls": []}
    measures = artifact_measures(run, {}, {"ed_primary_icd": reference}, "type2_diabetes", note_checks={})
    assert measures["initial_diagnosis_group_match"] is expected
    scored = score_primary_diagnosis(diagnoses, {"ed_primary_icd": reference})
    assert (scored["group_match"] if scored["status"] == "scored" else None) is expected
