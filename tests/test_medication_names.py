from copy import deepcopy
from itertools import product
import json

import pytest

from handoff.medication_name_results import compare_names, write_medication_name_report
from sandbox.experiments.linked.chart import HistoryChart
from sandbox.experiments.linked.clinical import LinkedEncounterRunner
from sandbox.experiments.linked.contracts import WorkflowFailure, digest, runtime_case
from sandbox.experiments.linked.emergency import verified_closure
from sandbox.experiments.linked.formulary_search import FormularyDirectory
from sandbox.experiments.linked.linked_acceptance import linked_profiles
from sandbox.experiments.linked.medication_names import response_errors
from sandbox.experiments.linked.native_his import ROLE_SETTINGS, NativeOpenHISPort
from sandbox.experiments.linked.scenario_design import EMERGENCY, execution_checks


DIAGNOSIS = {'code': 'R69', 'system': 'http://hl7.org/fhir/sid/icd-10-cm', 'display': 'Fixture condition'}
MODELS = {'role_model': 'fixture-role', 'tool_models': {'tool_a': 'fixture-tool'}}


def catalogue():
    return {'version': 'fixture', 'native_mapping_sha256': 'fixture',
            'official_names': ['ExampleMed', 'EXAMPLEMED'], 'official_formulary_codes': ['fixture'],
            'products': [{'drug_code': f'MIM-{i}', 'name': name, 'source_formulary_code': 'fixture'}
                         for i, name in enumerate(['ExampleMed', 'ExampleMed', 'EXAMPLEMED', 'EXAMPLEMED'])]}


def test_exact_name_membership_and_reference_replacement():
    directory = FormularyDirectory(catalogue())
    assert directory.search_names('ExampleMed')['names'] == ['ExampleMed', 'EXAMPLEMED']
    assert directory.search_names('examplemed', 1)['total'] == 2
    request = {'action': 'sign_medication_names', 'available_medication_names': list(directory.orderable_names)}
    answer = {'action': request['action'], 'reason': 'Fixture decision'}
    assert response_errors(request, {**answer, 'medication_names': ['examplemed']})
    assert response_errors(request, {**answer, 'medication_names': ['ExampleMed', 'ExampleMed']})
    assert not response_errors(request, {**answer, 'medication_names': ['ExampleMed', 'EXAMPLEMED']})
    mimic = {'medication_evidence': {'fixture': {'ed_orders': [{'drug': ['examplemed']}]}}}
    old = compare_names(['ExampleMed'], mimic, directory.orderable_names)
    assert old['unavailable_reference_names'] == ['examplemed'] and old['missing_selectable'] == []
    assert old['exact_match'] is None
    assert compare_names(['ExampleMed'], {'medication_names': ['EXAMPLEMED']},
                         directory.orderable_names)['exact_match'] is False
    assert compare_names(['ExampleMed'], {'medication_names': ['ExampleMed']},
                         directory.orderable_names)['exact_match'] is True


class RecordedRole:
    def __init__(self, role, family):
        self.model_name = MODELS['tool_models'][family] if family else MODELS['role_model']
        self.role = role

    def respond(self, observation):
        action = observation['action']
        if action == 'prepare_consultation':
            return {'action': 'report_read', 'evidence_quote': 'Fixture complaint'} if observation.get(
                'source_quote_required') else {'action': 'report_read'}
        if action == 'collect':
            if observation['elicited_facts']:
                return {'action': 'summary', 'fact_ids': ['symptom'], 'risk_fact_ids': []}
            return {'action': 'ask', 'question': 'What brought you in?'}
        if action == 'answer':
            return {'action': 'answer', 'expressed_fact_ids': ['symptom'], 'unanswered': False}
        if action == 'first_intake_followup':
            return {'action': 'ask', 'question': 'Could you describe the symptom?'}
        if action == 'request_ed_source_inventory':
            return {'action': 'request_available_sources'}
        if action == 'assess':
            return {'action': 'assessment_complete', 'assessment': 'Fixture assessment', 'plan': 'Fixture plan',
                    'diagnoses': [{**DIAGNOSIS, 'primary': True, 'certainty': 'working'}],
                    'medication_reconciliation': {'status': 'partial', 'basis': 'Fixture chart', 'unresolved': []},
                    'allergy_assessment': {'status': 'none_known', 'basis': 'Fixture chart'}}
        if action in {'propose_medication_names', 'sign_medication_names'}:
            name = 'EXAMPLEMED' if observation.get('pharmacist_return') else 'ExampleMed'
            if name not in observation['available_medication_names']:
                return {'action': 'search_formulary', 'queries': [name], 'offset': 0}
            return {'action': action, 'medication_names': [name], 'reason': 'Fixture decision'}
        if action == 'review_medication_names':
            decision = 'return' if observation['signed_medication_names'] == ['ExampleMed'] else 'approve'
            return {'action': action, 'decision': decision, 'reason': 'Fixture review'}
        if action == 'decide_ed_disposition':
            return {'action': 'ed_disposition', 'code': 'admit', 'reason': 'Fixture disposition'}
        if action in {'write_brief', 'dictate_addendum', 'document'}:
            return {'action': {'write_brief': 'clinical_brief', 'dictate_addendum': 'clinical_addendum',
                               'document': 'draft'}[action],
                    'content': {'text': 'Subjective\nFixture complaint\nObjective\nFixture findings\n'
                                        'Assessment\nFixture assessment\nPlan\nEXAMPLEMED. Admit.',
                                'source_sequences': []}}
        if action == 'finalize_note':
            return {'decision': 'accept', 'reason': 'Fixture signed'}
        raise AssertionError(action)


class RecordedActors:
    def session(self, scope, role, family):
        return RecordedRole(role, family)


class RecordedHIS:
    """A deterministic readback fixture for the entire ED workflow."""

    def __init__(self):
        self.order = None

    def execute(self, operation, payload, context):
        readback = {}
        if operation == 'registration.create':
            data = {'patient_id': 'fixture-patient', 'encounter_id': 'fixture-encounter'}
        elif operation in {'queue.enter', 'encounter.begin_consultation'}:
            data = {'encounter_id': context['encounter_id']}
        elif operation == 'history.import':
            self.chart = HistoryChart(payload['history'])
            data = {}
        elif operation == 'history.index':
            data = {'history': self.chart.initial_view()}
        elif operation == 'history.query':
            data = {'page': self.chart.query(**payload)}
        elif operation == 'diagnosis.catalogue':
            data = {'items': [DIAGNOSIS]}
        elif operation == 'handoff.save':
            self.report = payload['content']
            data = {}
        elif operation == 'handoff.read':
            data = {'content': self.report}
        elif operation == 'consultation.save':
            data = {}
        elif operation == 'order.save':
            assert self.order is None and payload['items'] == [{'name': 'EXAMPLEMED', 'drug_code': 'MIM-2'}]
            self.order = payload['order_id']
            data = {'order_id': self.order, 'status': 'draft', 'native_ids': ['request-1'],
                    'named_items': deepcopy(payload['items']),
                    'billing_quantity': {'value': 1, 'unit': 'catalogue_unit', 'source': 'system_default'}}
            self.order_row = {'requestId': 'request-1', 'patientId': context['patient_id'],
                              'encounterId': context['encounter_id'], 'productDefinitionId': 'product-2',
                              'adviceDisplayName': 'EXAMPLEMED', 'quantity': 1, 'unitCode': 'tablet'}
            readback = [self.order_row]
        elif operation == 'personnel.registry':
            data = {'signatory_id': 'fixture-doctor'}
        elif operation == 'order.attest':
            assert payload == {'order_id': self.order, 'signatory_id': 'fixture-doctor'}
            data = {'order_id': self.order, 'status': 'signed', 'native_ids': ['request-1']}
            readback = [{**self.order_row, 'statusEnum': 'ACTIVE', 'reqAuthoredTime': '2026-01-01T00:00:00',
                         'prescriptionNo': 'rx-1'}]
        elif operation in {'note.save', 'note.revise'}:
            self.note = deepcopy(payload['content'])
            data = {'version': payload['expected_version'] + 1}
        elif operation == 'note.attest':
            data = {'status': 'locked', 'version': payload['version'], 'document_id': 'fixture-note'}
            readback = {'status': 'LOCKED', 'id': 'fixture-note', 'patientId': context['patient_id'],
                        'encounterId': context['encounter_id'],
                        'content': {'content': [{'content': [{'text': json.dumps(self.note)}]}]}}
        else:
            raise AssertionError(operation)
        return {'status': 'executed', 'data': data, 'readback': readback,
                'readback_verified': True, 'native_effect': True}


def name_case(directory):
    return {'case_id': 'example', 'patient_key': 'example', 'data_kind': 'mimic_derived', 'group': 'copd',
            'split': 'test', 'encounter_setting': 'emergency', 'ed_prescribing_target': DIAGNOSIS,
            'formulary': [], 'formulary_directory': directory.descriptor,
            'patient_initial': {'patient_facts': [{'fact_id': 'symptom', 'topic': 'reported_symptom',
                                                  'value': 'Fixture complaint', 'status': 'reported'}]},
            'his_initial': {'time_basis': {'ed_prescribing_schedule': 'single_prescription_v1',
                'ed_order_checkpoints': [{'decision_seconds': 1, 'release_before_seconds': 1}]}}}


@pytest.mark.parametrize('request_order', [('ask', 'read_history'), ('read_history', 'ask')])
def test_doctor_receives_prescribing_clarifications_before_signature(tmp_path, request_order):
    question = 'What additional detail can you confirm?'
    patient_detail = 'Fictional patient clarification.'
    chart_detail = 'Fictional chart medicine'
    requests = {
        'ask': {'action': 'ask', 'question': question},
        'read_history': {'action': 'read_history', 'section': 'historical_orders',
                         'term': chart_detail, 'offset': 0, 'limit': 5},
    }

    class ClarificationActors:
        def session(self, scope, role, family):
            return ClarificationRole(role, family, scope.endswith(':prescribing_names_signature_0'))

    class ClarificationRole(RecordedRole):
        def __init__(self, role, family, first_signature):
            super().__init__(role, family)
            self.requests = iter(request_order if first_signature else ())

        def respond(self, observation):
            if observation['action'] == 'sign_medication_names':
                action = next(self.requests, None)
                if action:
                    return requests[action]
            if observation['action'] == 'answer' and observation['question'] == question:
                return {'action': 'answer', 'expressed_fact_ids': ['clarification'], 'unanswered': False}
            return super().respond(observation)

    directory = FormularyDirectory(catalogue())
    case = name_case(directory)
    case['patient_initial']['patient_facts'].append({
        'fact_id': 'clarification', 'topic': 'reported_symptom', 'value': patient_detail, 'status': 'reported',
    })
    case['his_initial']['historical_orders'] = [{'drug_name': chart_detail}]
    profiles, _ = linked_profiles(MODELS['tool_models'], factorial=True, scenario_design=EMERGENCY)
    runner = LinkedEncounterRunner(ClarificationActors(), RecordedHIS(), medication_directory=directory,
                                   close_prescription_loop=True, medication_names_only=True, output_dir=tmp_path)
    run = runner.run_case(case, run_id='prescribing-clarifications', **next(iter(profiles.values())))
    assert run['status'] == 'completed', run.get('failure_reason')
    assert verified_closure(run)['medication_names'] == ['EXAMPLEMED']
    first_signature = next(call for call in run['calls']
                           if call['response'].get('action') == 'sign_medication_names')
    context = first_signature['observation']['clinical_context']
    assert any(turn['speaker_role'] == 'patient' and turn['text'] == patient_detail
               for turn in context['conversation'])
    assert chart_detail in json.dumps(context['hospital_history']['queried_pages'])
    assert [row['request']['action'] for row in context['prescribing_clarifications']] == list(request_order)


def test_complete_name_workflows_and_rescoring(tmp_path):
    directory = FormularyDirectory(catalogue())
    case = name_case(directory)
    profiles, _ = linked_profiles(MODELS['tool_models'], factorial=True, scenario_design=EMERGENCY)
    batch = tmp_path / 'pilot'
    batch.mkdir()
    bundle = tmp_path / 'inputs'
    (bundle / 'cases').mkdir(parents=True)
    (bundle / 'formulary_directory.json').write_text(json.dumps(catalogue()))
    case_path = bundle / 'cases' / 'example.json'
    case_path.write_text(json.dumps(case))
    attempts = {}
    profile_rows = []
    for label, conditions in profiles.items():
        backend = RecordedHIS()
        runner = LinkedEncounterRunner(RecordedActors(), backend, medication_directory=directory,
                                       close_prescription_loop=True, medication_names_only=True,
                                       output_dir=batch / 'example' / label / 'runs',
                                       limits={'max_note_revisions': 2})
        run = runner.run_case(case, run_id=f'pilot:example:{label}', **conditions)
        details = {task: condition.to_dict() for task, condition in conditions.items()}
        profile = {'label': label, 'conditions': details, 'config_id': run['config_id']}
        assert run['status'] == 'completed', (label, run.get('failure_reason'))
        assert run['native_complete'] is True
        assert run['artifacts']['ed_closure']['medication_names'] == ['EXAMPLEMED']
        assert run['artifacts']['ed_closure']['native_request_ids'] == ['request-1']
        assert all(execution_checks(run, profile, MODELS).values()), (label, execution_checks(run, profile, MODELS))
        attempts[label] = {'status': run['status'], 'config_id': run['config_id'],
                           'result_path': str(next(runner.output_dir.glob('*/run.json')))}
        profile_rows.append(profile)
    (batch / 'batch_summary.json').write_text(json.dumps({'cases': [{'case_id': 'example', 'attempts': attempts}]}))
    (batch / 'specification.json').write_text(json.dumps({'medication_names_only': True, 'models': MODELS,
        'cases': [{'case_id': 'example', 'group': 'copd', 'runtime_input_hash': digest(runtime_case(case))}],
        'linked_acceptance': {'profiles': profile_rows, 'planned_unique_encounters': 27}}))
    original = tmp_path / 'mimic.json'
    original.write_text(json.dumps({'example': {
        'medication_evidence': {'fixture': {'ed_orders': [{'drug': ['ExampleMed']}]}}}}))
    clinician = tmp_path / 'clinician.json'
    clinician.write_text(json.dumps({'example': {'medication_names': ['EXAMPLEMED']}}))
    rows = [{**case, 'path': str(case_path)}]
    first = write_medication_name_report(batch, rows, original, tmp_path / 'results')
    second = write_medication_name_report(batch, rows, clinician, tmp_path / 'results')
    assert first['medication_name_list_and_note_completed'] == second['medication_name_list_and_note_completed'] == 27
    assert first['exact_name_list_matches'] == 0 and second['exact_name_list_matches'] == 27

    # A signed note alone, even with the correct name text, does not satisfy closure.
    event = next(e for e in run['events'] if e.get('operation') == 'order.attest' and e['event'] == 'business_operation')
    event['response']['readback'][0]['statusEnum'] = 'DRAFT'
    with pytest.raises(WorkflowFailure, match='native medication is unsigned'):
        verified_closure(run)


def test_native_order_issues_names_without_serializing_dosage(tmp_path):
    chart_pair = {'patientId': 'patient', 'encounterId': 'encounter'}
    rows = []

    class DoctorClient:
        def post(self, path, payload):
            if path.endswith('/saveDoctorStationAdviceDraftBatch'):
                assert [line['medicationPayload'] for line in payload['lines']] == [
                    {'medicationDefinitionId': '200', 'quantity': 1, 'unitCode': 'tablet', 'contractId': 'contract',
                     'methodCode': '', 'rateCode': '',
                     'remark': 'TwinHospital synthetic experiment fixture'}]
                rows.append({**chart_pair, 'productDefinitionId': '200', 'requestId': '10',
                             'statusEnum': 'DRAFT', 'quantity': 1, 'unitCode': 'tablet', 'dose': None,
                             'adviceDisplayName': 'EXAMPLEMED'})
                return {'newMedicationRequestIds': ['10']}
            if path.endswith('/signDoctorStationAdviceBatch'):
                assert payload['signTargets'] == [{'requestId': '10', 'productTableName': 'med_medication_definition'}]
                rows[0].update(statusEnum='ACTIVE', reqAuthoredTime='2026-01-01T00:00:00', prescriptionNo='rx-1',
                               authoredById=ROLE_SETTINGS['doctor'][2])
                return {}
            assert path.endswith('/listDoctorStationAdvice')
            return {'content': deepcopy(rows)}

    port = NativeOpenHISPort(tmp_path, clients={'doctor': DoctorClient()}, diagnosis_mapping={},
                            catalog_mapping={'MIM-2': {'medicationDefinitionId': '200', 'quantity_unit_code': 'tablet'}})
    context = {'run_id': 'fixture', 'case_id': 'case', 'role': 'doctor',
               'patient_id': 'patient', 'encounter_id': 'encounter'}
    port.state['bindings']['fixture:case'] = {'patient_id': 'patient', 'encounter_id': 'encounter',
                                              'contract_id': 'contract', 'orders': {}}
    order = {'order_id': 'order-1', 'items': [{'name': 'EXAMPLEMED', 'drug_code': 'MIM-2'}]}
    saved = port.execute('order.save', order, context)['data']
    assert saved['named_items'] == order['items']
    assert saved['billing_quantity'] == {'value': 1, 'unit': 'catalogue_unit', 'source': 'system_default'}
    assert port.execute('order.attest', {'order_id': 'order-1'}, context)['readback'][0]['statusEnum'] == 'ACTIVE'
