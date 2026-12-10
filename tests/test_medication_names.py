from copy import deepcopy
from itertools import product
import json

import pytest

from handoff.ed_metrics import compare_initial_ed_diagnosis
from handoff.emergency_results import PRIMARY_SCOPE, product_ingredients
from handoff.medication_name_results import (compare_names, compare_primary_ingredients,
                                             name_discrepancy_summary, write_medication_name_report)
from sandbox.experiments.linked.chart import HistoryChart
from sandbox.experiments.linked.clinical import LinkedEncounterRunner
from sandbox.experiments.linked.contracts import WorkflowFailure, digest, runtime_case
from sandbox.experiments.linked.emergency import note_order_disposition_check, stored_note_body, verified_closure
from sandbox.experiments.linked.document_fact_verification import POLICY as DOCUMENT_POLICY, dictated_facts, score_intake, score_soap, verified_audits
from sandbox.experiments.linked.intake import intake_summary
from sandbox.experiments.linked.formulary_search import FormularyDirectory
from sandbox.experiments.linked.linked_acceptance import linked_profiles
from sandbox.experiments.linked.medication_names import response_errors
from sandbox.experiments.linked.medication_rationale import PLAN_START, carry_into_note, note_rationales_match
from sandbox.experiments.linked.native_his import ROLE_SETTINGS, NativeOpenHISPort
from sandbox.experiments.linked.scenario_design import EMERGENCY, execution_checks


DIAGNOSIS = {'code': 'R69', 'system': 'http://hl7.org/fhir/sid/icd-10-cm', 'display': 'Fixture condition'}
MODELS = {'role_model': 'fixture-role', 'tool_models': {'tool_a': 'fixture-tool'}}


@pytest.mark.parametrize(('reference', 'code', 'status', 'group_match', 'exact'), [
    ({'code': 'E1165', 'icd_version': 10}, 'E11.65', 'scored', True, True),
    ({'code': 'E1165', 'icd_version': 10}, 'E11.9', 'scored', True, False),
    ({'code': 'E1165', 'icd_version': 10}, 'I50.9', 'scored', False, False),
    ({'code': '5990', 'icd_version': 9}, 'N39.0', 'different_icd_system', True, None),
])
def test_initial_ed_diagnosis_keeps_group_and_exact_code_separate(reference, code, status, group_match, exact):
    run = {'calls': [{
        'sequence': 1, 'status': 'completed', 'role': 'doctor',
        'observation': {'action': 'assess'}, 'response': {'action': 'assessment_complete', 'diagnoses': [
            {**DIAGNOSIS, 'code': code, 'primary': True},
            {**DIAGNOSIS, 'code': 'E11.65', 'primary': False},
        ]},
    }]}
    comparison = compare_initial_ed_diagnosis(run, {'ed_primary_icd': reference})
    assert (comparison['status'], comparison['group_match'], comparison['exact_code_match']) == (
        status, group_match, exact)


def catalogue():
    return {'version': 'fixture', 'native_mapping_sha256': 'fixture',
            'official_names': ['ExampleMed', 'EXAMPLEMED'], 'official_formulary_codes': ['fixture'],
            'products': [{'drug_code': f'MIM-{i}', 'name': name, 'source_formulary_code': 'fixture'}
                         for i, name in enumerate(['ExampleMed', 'ExampleMed', 'EXAMPLEMED', 'EXAMPLEMED'])]}


def test_name_discrepancies_count_additions_per_prescription():
    directory = {'A', 'B', 'C', 'D'}
    reference = {'medication_names': ['A', 'B']}
    comparisons = [compare_names(names, reference, directory)
                   for names in (['A', 'B'], ['A'], ['A', 'B', 'C', 'D'], ['A', 'C'])]
    unavailable = {'medication_evidence': {'fixture': {'ed_orders': [{'drug': ['Z']}]}}}
    comparisons.append(compare_names(['A'], unavailable, directory))
    assert name_discrepancy_summary(comparisons) == {
        'eligible_prescriptions': 4,
        'prescriptions_with_additional_names': 2,
        'additional_prescription_rate': 0.5,
        'categories': {'exact': 1, 'omission_only': 1, 'additional_only': 1, 'omission_and_additional': 1},
        'rates': {'exact': 0.25, 'omission_only': 0.25, 'additional_only': 0.25, 'omission_and_additional': 0.25},
    }
    assert name_discrepancy_summary(comparisons[-1:])['additional_prescription_rate'] is None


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
    assert old['unavailable_reference_names'] == [] and old['missing_selectable'] == []
    assert old['exact_match'] is True
    assert compare_names(['ExampleMed'], {'medication_names': ['EXAMPLEMED']},
                         directory.orderable_names)['exact_match'] is True
    assert compare_names(['ExampleMed'], {'medication_names': ['ExampleMed']},
                         directory.orderable_names)['exact_match'] is True


def test_signature_requires_a_visible_source_for_each_selected_name():
    obs = {'action': 'sign_medication_names', 'available_medication_names': ['ExampleMed', 'OtherMed'],
           'medication_rationale_sources': {'E1': {'excerpt': 'Fixture finding'}}}
    response = {'action': obs['action'], 'reason': 'Fixture decision', 'medications': [
        {'name': 'ExampleMed', 'reason': 'Indicated by the fixture finding', 'evidence_id': 'E1'},
        {'name': 'OtherMed', 'reason': 'Another documented indication', 'evidence_id': 'E1'}]}
    assert not response_errors(obs, response)
    invalid = deepcopy(response)
    invalid['medications'][1]['evidence_id'] = 'E99'
    assert "OtherMed" in response_errors(obs, invalid)[0]
    invalid['medications'][1]['name'] = 'ExampleMed'
    assert response_errors(obs, invalid)
    correction = {**obs, 'schema_correction': {'preserve_medication_names': ['ExampleMed', 'OtherMed']}}
    assert response_errors(correction, {**response, 'medications': response['medications'][:1]})


def test_copying_only_the_rationale_heading_does_not_invalidate_the_locked_plan():
    rationales = [{'name': 'ExampleMed', 'reason': 'Treat the documented symptom', 'evidence_id': 'E1',
                   'evidence': {'source': 'Patient report', 'source_locator': '2',
                                'excerpt': 'Fixture complaint'}}]
    content = {'text': 'Plan: Documented plan\n' + PLAN_START + '\nRetain the physician addition.'}
    signed = carry_into_note(content, rationales)
    assert signed['text'].count(PLAN_START) == 1
    assert 'Retain the physician addition.' in signed['text']
    assert carry_into_note(signed, rationales) == signed
    legacy = {**signed, 'text': signed['text'].replace('Plan: Documented plan',
                                                    'Plan: Documented plan\n' + PLAN_START)}
    assert note_rationales_match(legacy, rationales)
    altered = {**legacy, 'text': legacy['text'].replace('Fixture complaint', 'A different finding')}
    assert not note_rationales_match(altered, rationales)


@pytest.mark.parametrize('authored', [
    'Final ED orders: none | none\nED disposition: admit',
    '**Final ED orders:** WrongMed | ED disposition: admit',
    'Signed medication orders:\nEXAMPLEMED\nED disposition: admit',
    '- 最终ED指令：WrongMed\nED disposition: admit',
])
def test_saved_final_order_field_is_generated_from_openhis(authored):
    original = {'text': 'Plan: Preserve the documented home medication history.\n' + authored}
    order = {'order_id': 'approved-order', 'medication_names': ['EXAMPLEMED'],
             'native_request_ids': ['request-1']}
    rationales = [{'name': 'EXAMPLEMED', 'reason': 'Documented reason', 'evidence_id': 'E1',
                   'evidence': {'source': 'Patient report', 'source_locator': '2', 'excerpt': 'Fixture complaint'}}]
    output = carry_into_note(original, rationales, order=order)
    assert 'Preserve the documented home medication history.' in output['text']
    assert 'ED disposition: admit' in output['text']
    assert output['text'].count('Final ED orders: EXAMPLEMED') == 1
    assert 'WrongMed' not in output['text'] and 'none | none' not in output['text']
    assert output['approved_medication_order_id'] == order['order_id']
    assert carry_into_note(output, rationales, order=order) == output
    assert note_rationales_match(output, rationales, order=order)
    assert not note_rationales_match(output, rationales, order={**order, 'order_id': 'another-order'})


@pytest.mark.parametrize(('plan', 'expected'), [
    ('**Final ED orders:** EXAMPLEMED | **OtherMed**', 'match'),
    ('Final ED orders:**OtherMed** | EXAMPLEMED', 'match'),
    ('Final ED orders: ExampleMed | **OtherMed**', 'conflict'),
    ('Final ED orders: EXAMPLEMED', 'conflict'),
    ('Final ED orders: EXAMPLEMED | **OtherMed** | AnExtraMed', 'conflict'),
    ('Final ED orders:', 'unrecorded'),
    ('Consider EXAMPLEMED if needed.', 'unrecorded'),
    ('No ED medications were ordered.', 'conflict'),
])
def test_name_note_checks_explicit_plan_against_exact_names(plan, expected):
    text = ('Subjective: Fixture complaint\nObjective: Fixture findings\n'
            f'Assessment: Fixture assessment\nPlan:\n{plan}\nED disposition: admit')
    assert note_order_disposition_check(text, ['**OtherMed**', 'EXAMPLEMED'], 'admit',
                                        exact_medication_names=True) == {'medication': expected, 'disposition': 'match'}


def test_legacy_note_checks_product_codes():
    text = ('Subjective: Fixture complaint\nObjective: Fixture findings\n'
            'Assessment: Fixture assessment\nPlan:\nFinal ED orders: mim-2\nED disposition: admit')
    assert note_order_disposition_check(text, ['MIM-2'], 'admit') == {'medication': 'match', 'disposition': 'match'}


def test_source_preparation_labels_do_not_prevent_ingredient_comparison():
    products = [{'name': name} for name in ('Ipratropium', 'Insulin Human Regular', 'Insulin')]
    by_name = {p['name']: product_ingredients(p) for p in products}
    available = set().union(*by_name.values())
    for name, order_label, ingredient in (
        ('Ipratropium', 'Ipratropium Bromide Neb', 'ipratropium'),
        ('Insulin Human Regular', 'Insulin Human Regular 100 Units / 100 mL 0.9% Sodium Chloride',
         'insulin human regular'),
    ):
        reference = {'scope': PRIMARY_SCOPE, 'continued': [], 'added': [ingredient],
                     'medication_evidence': {ingredient: {'ed_orders': [{'drug': [order_label]}]}}}
        assert compare_names([name], reference, by_name.keys())['exact_match'] is None
        assert compare_primary_ingredients([name], reference, by_name, available)['exact_match'] is True
        assert compare_primary_ingredients(['Insulin'], reference, by_name, available)['exact_match'] is False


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
            if action == 'sign_medication_names':
                return {'action': action, 'reason': 'Fixture decision', 'medications': [
                    {'name': name, 'reason': 'Treat the documented fixture symptom',
                     'evidence_id': next(iter(observation['medication_rationale_sources']))}]}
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
                                        'Assessment\nFixture assessment\nPlan\n'
                                        'Final ED orders: EXAMPLEMED\nED disposition: admit',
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
                         'prescriptionNo': 'rx-1', 'authoredById': 'fixture-doctor'}]
        elif operation == 'encounter.record_disposition':
            assert context['role'] == 'doctor' and payload['order_id'] == self.order
            data = {'code': payload['code'], 'document_id': 'destination-1'}
            body = {**payload, 'physician_id': 'fixture-doctor'}
            readback = {'id': 'destination-1', 'documentTypeCode': 'TH_ED_DISPOSITION', 'status': 'LOCKED',
                        'patientId': context['patient_id'], 'encounterId': context['encounter_id'],
                        'content': {'content': [{'content': [{'text': json.dumps(body)}]}]}}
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


def test_intake_scoring_flags_changed_and_omitted_facts():
    observation = {'elicited_facts': [
        {'fact_id': 'duration', 'topic': 'duration', 'status': 'reported', 'value': 'two days'},
        {'fact_id': 'negated', 'topic': 'fever', 'status': 'reported', 'value': 'denies fever'},
    ], 'unanswered_questions': []}
    report = deepcopy(intake_summary(observation, {'fact_ids': ['duration']})['content'])
    report['facts'][0]['value'] = 'two weeks'
    report['text'] = 'Patient reports two weeks.'
    report['facts'].append({'fact_id': 'new', 'topic': 'pain', 'status': 'reported', 'value': 'chest pain'})
    score = score_intake(observation, report)
    assert score['contradictory'] == score['unsupported'] == 1
    assert score['fact_accuracy'] == score['fact_coverage'] == 0
    assert score['missing_fact_ids'] == ['duration', 'negated']
    assert score['rendered_text_matches'] is False


def test_soap_scoring_distinguishes_citation_mismatch_and_unsupported():
    facts = [{'id': 'O-0123456789ab', 'section': 'Objective', 'text': 'Glucose: 110 mg/dL'}]
    note = {'text': ('Subjective: Clinical narrative.\nObjective:\nO-0123456789ab | Glucose: 101 mg/dL\n'
                     'O-0123456789ac | Temperature 37 C\nAssessment: Working assessment.\n'
                     'Plan: Observe.\nFinal ED orders: ExampleMed\nED disposition: admit')}
    score = score_soap(note, facts, version=1, medication_ids=['ExampleMed'], disposition='admit')
    assert score['sections']['Objective']['citation_mismatches'] == 1
    assert score['sections']['Objective']['unsupported'] == 1
    assert score['sections']['Subjective']['unscored_lines'] == 1
    assert score['fact_accuracy'] == score['fact_coverage'] == 0
    assert score['plan'] == {'medication': 'match', 'disposition': 'match'}


def test_citation_without_space_before_pipe_is_scored():
    facts = [{'id': 'O-0123456789ab', 'section': 'Objective', 'text': 'Glucose: 110 mg/dL'}]
    note = {'text': 'Subjective: Recorded.\nObjective:\nO-0123456789ab| Glucose: 110 mg/dL\n'
                    'Assessment: Reviewed.\nPlan: Observe.'}
    score = score_soap(note, facts, version=1, medication_ids=[], disposition=None)
    assert score['sections']['Objective']['unscored_lines'] == 0
    assert score['supported'] == 1


def test_locked_note_readback_must_hold_one_text_node():
    body = json.dumps({'text': 'Subjective: Recorded.'})
    one = {'content': json.dumps({'content': [{'content': [{'text': body}]}]})}
    assert stored_note_body(one) == {'text': 'Subjective: Recorded.'}
    two = {'content': {'content': [{'content': [{'text': body}, {'text': body}]}]}}
    with pytest.raises(WorkflowFailure, match='unexpected stored document structure'):
        stored_note_body(two)


def test_objective_fact_cited_with_and_without_time_counts_once():
    reading = 'Glucose: 110 mg/dL'
    fact = {'id': 'O-0123456789ab', 'section': 'Objective',
            'text': reading + ' (recorded 2.3 h from episode start)'}
    lines = '\n'.join([f"{fact['id']} | {reading}", f"{fact['id']} | {fact['text']}",
                       'O-0123456789ac | Temperature 37 C'])
    note = {'text': f'Subjective: Recorded.\nObjective:\n{lines}\nAssessment: Reviewed.\nPlan: Observe.'}
    section = score_soap(note, [fact], version=1, medication_ids=[], disposition=None)['sections']['Objective']
    assert (section['supported'], section['tested'], section['repeated_lines']) == (1, 2, 1)
    assert section['fact_accuracy'] == 0.5


def test_diagnostic_value_can_be_dictated_without_its_timestamp():
    reading = 'Glucose: 110 mg/dL'
    fact = {'id': 'O-0123456789ab', 'section': 'Objective',
            'text': reading + ' (recorded 2.3 h from episode start)'}
    line = f"{fact['id']} | {reading}"
    forwarded = dictated_facts({'clinical_addendum': {'text': line}}, [fact])
    assert forwarded == [{**fact, 'text': reading, 'source': 'clinical_addendum'}]
    wrong_time = line + ' (recorded 3.2 h from episode start)'
    assert dictated_facts({'clinical_addendum': {'text': wrong_time}}, [fact]) == []
    note_text = 'Subjective: Recorded.\nObjective:\n{}\nAssessment: Reviewed.\nPlan: Observe.'
    for claim, expected in ((line, 1), (wrong_time, 0), (line.replace('110', '111'), 0)):
        score = score_soap({'text': note_text.format(claim)}, [fact],
                           version=1, medication_ids=[], disposition=None)
        assert score['supported'] == expected


@pytest.mark.parametrize('workflow', ['manual_documentation', 'brief_to_note', 'postvisit'])
def test_document_fact_verification_keeps_author_scope_through_native_lock(tmp_path, workflow):
    class DocumentingRole(RecordedRole):
        def respond(self, observation):
            action = observation['action']
            response = super().respond(observation)
            if action not in {'write_brief', 'dictate_addendum', 'document'}:
                return response
            facts = observation['documentation_facts']
            if action != 'document':
                # Pass only the assessment. The other information must obey the writing condition.
                response['content']['text'] = '\n'.join(f"{row['id']} | {row['text']}" for row in facts
                                                        if row['section'] == 'Assessment')
                return response
            text = []
            for section in ('Subjective', 'Objective', 'Assessment'):
                text.append(section + ':')
                lines = [f"{row['id']} | {row['text']}" for row in facts if row['section'] == section]
                text.extend(lines or ['Undocumented.'])
            authored_name = 'DifferentMed' if workflow == 'brief_to_note' else 'EXAMPLEMED'
            text.extend(['Plan:', f'Final ED orders: {authored_name}', 'ED disposition: admit'])
            response['content']['text'] = '\n'.join(text)
            return response

    class DocumentingActors:
        def session(self, scope, role, family):
            return DocumentingRole(role, family)

    directory = FormularyDirectory(catalogue())
    case = name_case(directory)
    profiles, _ = linked_profiles(MODELS['tool_models'], factorial=True, scenario_design=EMERGENCY)
    conditions = next(p for p in profiles.values() if p['preconsult'].workflow == 'report_before_consultation'
                      and p['prescription'].workflow == 'ai_first_prescribing'
                      and p['documentation'].workflow == workflow)
    runner = LinkedEncounterRunner(DocumentingActors(), RecordedHIS(), medication_directory=directory,
                                   close_prescription_loop=True, medication_names_only=True, output_dir=tmp_path,
                                   verify_document_facts=True, shared_intake_directory=tmp_path / 'reports')
    run = runner.run_case(case, run_id='document-facts', **conditions)
    assert run['status'] == 'completed', run.get('failure_reason')
    assert verified_closure(run)['document_id'] == 'fixture-note'
    artifacts = run['artifacts']
    intake = artifacts['intake_fact_verification']
    assert intake['report_hash'] == digest(artifacts['physician_read_handoff'])
    assert intake['fact_accuracy'] == 1
    soap = artifacts['soap_fact_verification']
    assert soap['signed_matches'] and soap['signed']['plan'] == {'medication': 'match', 'disposition': 'match'}
    authored_medication = 'conflict' if workflow == 'brief_to_note' else 'match'
    for version in ('draft', 'signed'):
        assert soap[version]['authored_plan'] == {'medication': authored_medication, 'disposition': 'match'}
    assert soap['signed']['fact_accuracy'] == 1
    assert soap['signed']['sections']['Assessment']['covered'] == 1
    assert soap['draft']['sections']['Subjective']['expected'] == (0 if workflow == 'brief_to_note' else 1)
    assert verified_audits(run, policy=DOCUMENT_POLICY, assisted=True)['soap_fact_verification'] == soap
    soap['signed']['content_hash'] = 'stale'
    with pytest.raises(ValueError, match='locked note'):
        verified_audits(run, policy=DOCUMENT_POLICY, assisted=True)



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
    versions = run['artifacts']['medication_name_versions']
    assert [v['review']['decision'] for v in versions] == ['return', 'approve']
    calls = {c['sequence']: c for c in run['calls']}
    for version in versions:
        review = calls[version['pharmacist_call']]['observation']
        assert review['signed_physician_reason'] == calls[version['physician_call']]['response']['reason']
        assert review['prescribing_clarifications'] == context['prescribing_clarifications']
        assert review['signed_medication_rationales'] == version['medication_rationales']
    signed_note = run['artifacts']['attested_note']['content']
    approved = versions[-1]['medication_rationales']
    assert approved == signed_note['approved_medication_rationales']
    assert approved[0]['evidence']['excerpt'] in signed_note['text']
    assert approved[0]['name'] in signed_note['text'] and PLAN_START in signed_note['text']
    last = calls[versions[-1]['pharmacist_call']]['observation']
    last['signed_physician_reason'] = 'Another prescription'
    with pytest.raises(WorkflowFailure, match='signed rationale'):
        verified_closure(run)


def test_returned_chart_page_and_unanswered_question_do_not_repeat():
    chart = {'action': 'read_history', 'section': 'historical_orders', 'term': 'Example', 'offset': 0, 'limit': 5}
    ask = {'action': 'ask', 'question': 'Any other detail?'}
    observation = {'action': 'sign_medication_names', 'answered_requests': [chart, ask]}
    assert response_errors(observation, {**chart, 'term': ' example '})
    assert response_errors(observation, {**ask, 'question': 'any other detail'})
    assert not response_errors(observation, {**chart, 'offset': 5})
    assert not response_errors(observation, {**ask, 'question': 'When did it start?'})


def test_repeated_patient_question_receives_actionable_correction(tmp_path):
    question = 'When did the symptom start?'

    class RepeatingRole(RecordedRole):
        def __init__(self, role, family, first_signature):
            super().__init__(role, family)
            self.first_signature = first_signature
            self.questions = 0

        def respond(self, observation):
            if observation['action'] == 'sign_medication_names' and self.first_signature:
                if self.questions < 3:
                    if self.questions == 2:
                        instruction = observation['schema_correction']['instruction']
                        assert 'clinical_context.prescribing_clarifications' in instruction
                        assert 'sign your own' in instruction
                    self.questions += 1
                    return {'action': 'ask', 'question': question}
                assert observation.get('require_medication_name_decision')
                assert 'ask' not in observation['allowed_response_actions']
            if observation['action'] == 'answer' and observation['question'] == question:
                return {'action': 'answer', 'expressed_fact_ids': [], 'unanswered': True}
            return super().respond(observation)

    class Roles:
        def session(self, scope, role, family):
            return RepeatingRole(role, family, scope.endswith(':prescribing_names_signature_0'))

    directory = FormularyDirectory(catalogue())
    profiles, _ = linked_profiles(MODELS['tool_models'], factorial=True, scenario_design=EMERGENCY)
    runner = LinkedEncounterRunner(Roles(), RecordedHIS(), medication_directory=directory,
                                   close_prescription_loop=True, medication_names_only=True, output_dir=tmp_path)
    run = runner.run_case(name_case(directory), run_id='repeated-question', **next(iter(profiles.values())))
    assert run['status'] == 'completed', run.get('failure_reason')
    assert verified_closure(run)['medication_names'] == ['EXAMPLEMED']
    assert sum(c.get('status') == 'invalid_schema' for c in run['calls']) == 2
    assert sum(c['role'] == 'patient' and c['observation'].get('question') == question for c in run['calls']) == 1


def test_patient_rephrasing_without_new_facts_ends_intake_inquiry(tmp_path):
    class RephrasingRole(RecordedRole):
        question_number = 0

        def respond(self, observation):
            if observation['action'] == 'assess' and not observation.get('require_working_assessment'):
                self.question_number += 1
                assert self.question_number <= 5
                return {'action': 'ask', 'question_purpose': 'diagnostic',
                        'question': f'Please describe the same concern, question {self.question_number}.',
                        **({'recipient': 'patient'} if observation.get('question_recipients') else {})}
            return super().respond(observation)

    class Roles:
        def session(self, scope, role, family):
            return RephrasingRole(role, family)

    directory = FormularyDirectory(catalogue())
    profiles, _ = linked_profiles(MODELS['tool_models'], factorial=True, scenario_design=EMERGENCY)
    runner = LinkedEncounterRunner(Roles(), RecordedHIS(), medication_directory=directory,
                                   close_prescription_loop=True, medication_names_only=True, output_dir=tmp_path)
    run = runner.run_case(name_case(directory), run_id='nonprogressing-intake', **next(iter(profiles.values())))
    assert run['status'] == 'completed', run.get('failure_reason')
    assert sum(e['event'] == 'consultation_inquiry_no_progress' for e in run['events']) == 1
    assert verified_closure(run)['medication_names'] == ['EXAMPLEMED']


@pytest.mark.parametrize('coding_mode', ['mapped', 'suggestion', 'new_lookup'])
def test_native_coding_preserves_physician_findings_and_order(tmp_path, coding_mode):
    from sandbox.experiments.linked.diagnosis_codes import display_candidates
    primary = {**DIAGNOSIS, 'primary': True, 'certainty': 'working'}
    secondary = {**DIAGNOSIS, 'code': 'X00.17', 'display': 'Unmapped fixture finding',
                 'primary': False, 'certainty': 'working'}
    options = [{**DIAGNOSIS, 'code': 'R68.1'}, {**DIAGNOSIS, 'code': 'R68.2'}]
    assert display_candidates(DIAGNOSIS, [*reversed(options), {**DIAGNOSIS, 'system': 'other'}]) == options

    class Role(RecordedRole):
        def respond(self, observation):
            if observation['action'] == 'resolve_diagnosis_coding':
                if coding_mode == 'new_lookup' and not observation['coding_options']:
                    return {'action': 'lookup_diagnosis_code', **options[1]}
                expected_options = options if coding_mode == 'suggestion' else [options[1]]
                assert coding_mode != 'mapped' and observation['coding_options'] == expected_options
                return {'action': 'coded_diagnoses', 'coding_option': len(expected_options) - 1,
                        'reason': 'Selected the matching code'}
            answer = super().respond(observation)
            if observation['action'] == 'assess':
                answer['diagnoses'] = [deepcopy(secondary),
                    {**primary, 'code': 'R00.99'} if coding_mode != 'mapped' else deepcopy(primary)]
            return answer

    class Roles:
        def session(self, scope, role, family):
            return Role(role, family)

    class HIS(RecordedHIS):
        def execute(self, operation, payload, context):
            result = super().execute(operation, payload, context)
            if operation == 'diagnosis.catalogue' and payload.get('codes'):
                codes = {row['code']: row for row in payload['codes']}
                if coding_mode == 'suggestion' and 'R00.99' in codes:
                    result['data']['coding_candidates'] = [{'requested': codes['R00.99'], 'matches': options}]
                if coding_mode == 'new_lookup' and options[1]['code'] in codes:
                    result['data']['items'] = [options[1]]
            if operation == 'consultation.save':
                self.consult = deepcopy(payload['content'])
            return result

    directory = FormularyDirectory(catalogue())
    profiles, _ = linked_profiles(MODELS['tool_models'], factorial=True, scenario_design=EMERGENCY)
    port = HIS()
    runner = LinkedEncounterRunner(Roles(), port, medication_directory=directory, close_prescription_loop=True,
                                   medication_names_only=True, output_dir=tmp_path)
    run = runner.run_case(name_case(directory), run_id='coding-example', **next(iter(profiles.values())))
    assert run['status'] == 'completed', run.get('failure_reason')
    expected = {**primary, **options[1]} if coding_mode != 'mapped' else primary
    assert run['artifacts']['consultation']['diagnoses'] == [secondary, expected]
    assert port.consult['diagnoses'] == [expected]
    assert port.consult['uncoded_secondary_diagnoses'] == [secondary]
    assert verified_closure(run)['medication_names'] == ['EXAMPLEMED']


def test_handoff_receipt_requires_an_actual_delivered_fact():
    from sandbox.experiments.linked.emergency import normalize_intake_receipt, review_quote_source
    obs = {'action': 'prepare_consultation', 'handoff': {'text': '', 'facts': [
        {'fact_id': 'detail', 'value': '这是原文里的检查结果'}]}}
    def source(**values):
        reply = normalize_intake_receipt({'action': 'report_read', **values}, obs)
        return review_quote_source(reply.get('evidence_quote'), obs, [])
    assert source(evidence_fact_id='detail') == 0
    assert source(evidence_fact_id='absent') is None
    assert source(evidence_fact_id='detail', evidence_quote='A translation') is None
    assert source(evidence_quote='A translation') is None


def test_handoff_receipt_accepts_a_verbatim_excerpt_of_the_selected_fact():
    from sandbox.experiments.linked.emergency import normalize_intake_receipt, review_quote_source
    fever = 'Temperature 38.5 C for 3 days'
    obs = {'action': 'prepare_consultation', 'handoff': {'text': '', 'facts': [
        {'fact_id': 'fever', 'value': fever}, {'fact_id': 'cough', 'value': 'Productive cough'},
        {'fact_id': 'detail', 'value': '这是原文里的检查结果'}]}}

    def receipt(quote, fact='fever'):
        reply = normalize_intake_receipt(
            {'action': 'report_read', 'evidence_fact_id': fact, 'evidence_quote': quote}, obs)
        return reply['evidence_quote']

    for quote in (fever, '38.5 C', 'for 3 days', '  temperature   38.5 c '):
        assert receipt(quote) == fever
    assert receipt('检查结果', 'detail') == '这是原文里的检查结果'
    assert review_quote_source(receipt('38.5 C'), obs, []) == 0
    # A quote from another fact, a cut through a word or a number, or no value at all is not an excerpt.
    for quote in ('Productive cough', 'mperature', '8.5', 'fever', '.', '', None):
        assert receipt(quote) == ''


@pytest.mark.slow
@pytest.mark.legacy
@pytest.mark.parametrize('verify', [True, False], ids=['with_document_audit', 'without_document_audit'])
def test_complete_name_workflows_and_rescoring(tmp_path, verify):
    from sandbox.experiments.linked.run_batch import record_batch_event
    from sandbox.experiments.linked.workflow_events import HALT_CATEGORIES

    directory = FormularyDirectory(catalogue())
    case = name_case(directory)
    profiles, _ = linked_profiles(MODELS['tool_models'], factorial=True, scenario_design=EMERGENCY)
    batch = tmp_path / 'pilot'
    batch.mkdir()
    journal = batch / 'batch_sessions.jsonl'
    record_batch_event(journal, 'batch_session_started', session_id='fixture')
    bundle = tmp_path / 'inputs'
    (bundle / 'cases').mkdir(parents=True)
    (bundle / 'formulary_directory.json').write_text(json.dumps(catalogue()))
    case_path = bundle / 'cases' / 'example.json'
    case_path.write_text(json.dumps(case))
    attempts = {}
    profile_rows = []
    for label, conditions in profiles.items():
        record_batch_event(journal, 'case_dispatched', session_id='fixture', case_id='example',
                           acceptance_profile=label)
        backend = RecordedHIS()
        runner = LinkedEncounterRunner(RecordedActors(), backend, medication_directory=directory,
                                       close_prescription_loop=True, medication_names_only=True,
                                       verify_document_facts=verify, shared_intake_directory=tmp_path / 'intake',
                                       output_dir=batch / 'example' / label / 'runs',
                                       limits={'max_note_revisions': 2})
        run = runner.run_case(case, run_id=f'pilot:example:{label}', **conditions)
        details = {task: condition.to_dict() for task, condition in conditions.items()}
        profile = {'label': label, 'conditions': details, 'config_id': run['config_id']}
        assert run['status'] == 'completed', (label, run.get('failure_reason'))
        assert run['native_complete'] is True
        assert run['artifacts']['ed_closure']['medication_names'] == ['EXAMPLEMED']
        assert run['artifacts']['ed_closure']['native_request_ids'] == ['request-1']
        draft = next(c for c in run['calls'] if c['observation']['action'] == 'document')
        disposition = next(c for c in run['calls'] if c['observation']['action'] == 'decide_ed_disposition')
        review = next(c for c in run['calls'] if c['observation']['action'] == 'finalize_note')
        assert draft['sequence'] < disposition['sequence'] < review['sequence']
        assert draft['observation']['ed_disposition'] is None
        assert disposition['observation']['note_draft'] == draft['response']['content']['text']
        assert all(execution_checks(run, profile, MODELS).values()), (label, execution_checks(run, profile, MODELS))
        attempts[label] = {'status': run['status'], 'config_id': run['config_id'],
                           'result_path': str(next(runner.output_dir.glob('*/run.json')))}
        profile_rows.append(profile)
    record_batch_event(journal, 'batch_session_finished', session_id='fixture')
    (batch / 'batch_summary.json').write_text(json.dumps({'session_started_at': 'fixture',
        'cases': [{'case_id': 'example', 'attempts': attempts}]}))
    (batch / 'specification.json').write_text(json.dumps({'medication_names_only': True, 'models': MODELS,
        **({'document_fact_verification_policy': DOCUMENT_POLICY} if verify else {}),
        'execution_policy': {'app_iii_halt_logging': 'first_classified_terminal_anomaly_per_session'},
        'cases': [{'case_id': 'example', 'group': 'copd', 'runtime_input_hash': digest(runtime_case(case))}],
        'linked_acceptance': {'profiles': profile_rows, 'planned_unique_encounters': 27}}))
    original = tmp_path / 'mimic.json'
    original.write_text(json.dumps({'example': {
        'ed_primary_icd': {'code': 'J449', 'icd_version': 10},
        'disposition': 'discharge',
        'medication_evidence': {'fixture': {'ed_orders': [{'drug': ['ExampleMed']}]}}}}))
    clinician = tmp_path / 'clinician.json'
    clinician.write_text(json.dumps({'example': {'medication_names': ['EXAMPLEMED']}}))
    rows = [{**case, 'path': str(case_path)}]
    first = write_medication_name_report(batch, rows, original, tmp_path / 'results')
    second = write_medication_name_report(batch, rows, clinician, tmp_path / 'results')
    assert first['medication_name_list_and_note_completed'] == second['medication_name_list_and_note_completed'] == 27
    assert first['exact_name_list_matches'] == second['exact_name_list_matches'] == 27
    if verify:
        audits = first['document_fact_verification']
        assert audits == second['document_fact_verification']
        assert audits['planned'] == 27
        assert audits['status_counts'] == {'verified': 27}
        assert audits['intake']['distinct_reports'] == 1
        assert len(audits['soap_by_documentation']) == 3
        assert all(group['encounters'] == 9 for group in audits['soap_by_documentation'].values())
    else:
        assert 'document_fact_verification' not in first and 'document_fact_verification' not in second

    assert first['medication_name_discrepancies']['categories']['exact'] == 27
    assert second['medication_name_discrepancies']['additional_prescription_rate'] == 0.0
    assert len(first['medication_name_discrepancies_by_prescribing']) == 3
    assert first['initial_ed_diagnosis'] == {'status_counts': {'scored': 27}, 'scored': 27,
                                           'group_matches': 0, 'exact_code_matches': 0, 'group_only_matches': 0,
                                           'group_agreement': 0.0, 'exact_code_agreement': 0.0}
    assert {m['scored'] for m in first['initial_ed_diagnosis_by_preconsultation'].values()} == {9}
    assert second['initial_ed_diagnosis']['status_counts'] == {'missing_reference': 27}
    assert first['final_disposition'] == {'eligible': 27, 'matches': 0, 'agreement': 0.0,
                                         'verified_without_reference': 0}
    assert second['final_disposition']['verified_without_reference'] == 27
    assert len(first['work_and_time']) == 8 and all(row['n'] == 27 for row in first['work_and_time'].values())
    assert all(row['attempts'] == row['elapsed_seconds']['n'] for row in first['operation_breakdown'])
    halts = first['app_iii_workflow_halts']
    assert halts['status'] == 'observed' and halts['dispatched_cases_by_group']['copd'] == 1
    assert set(halts['counts']) == set(HALT_CATEGORIES) and not any(c['total'] for c in halts['counts'].values())
    assert first['note_consistency'] == second['note_consistency'] == {
        stage: {'medication': {}, 'disposition': {'match': 27}}
        for stage in ('draft', 'signed')
    }
    assert first['verified_openhis_note_medication_plans'] == second['verified_openhis_note_medication_plans'] == 27
    assert first['process_measures']['authored_note_fields']['medication']['paired_notes'] == 0
    assert first['process_measures']['returned_prescription_names_changed'] == 27
    assert first['signed_rationale_verification'] == {
        'encounters_with_verified_drug_links': 27, 'verified_drug_links': 27, 'verified_signatures': 54,
    }
    assignment_path = tmp_path / 'results' / f"medication_names_{first['reference_sha256']}" / 'assignments.private.json'
    assert all(row['note_consistency'] == {
        'draft': {'disposition': 'match'},
        'signed': {'disposition': 'match'},
    } for row in json.loads(assignment_path.read_bytes()))
    for row in json.loads(assignment_path.read_bytes()):
        time = row['work_and_time']
        assert time['pharmacist_actions'] == 2
        assert time['physician_actions'] == sum(op['counts_as_role_action'] and op['role'] == 'doctor'
                                                for op in row['operations'])
        assert time['registration_to_note_lock_seconds'] == pytest.approx(
            time['registration_to_first_signature_seconds'] + time['first_signature_to_approved_issue_seconds']
            + time['approved_issue_to_note_lock_seconds'])

    archived_profile = next(iter(profiles))
    (batch / 'batch_summary.json').write_text(json.dumps({'cases': [{
        'case_id': 'example',
        'attempts': {**attempts, archived_profile: {
            'status': 'not_run_native_reconciliation', 'config_id': attempts[archived_profile]['config_id'],
            'attempt_number': 2}},
        'prior_attempts': {archived_profile: [attempts[archived_profile]]},
    }]}))
    selected = write_medication_name_report(batch, rows, clinician, tmp_path / 'selected')
    assert selected['assignment_statuses'] == {'completed': 26, 'not_run_native_reconciliation': 1}
    assert selected['scored'] == selected['exact_name_list_matches'] == 26

    # An explicitly frozen repeat reports only the assigned cells, including an unstarted one.
    from sandbox.experiments.linked import assignment_repeat
    from sandbox.experiments.linked.linked_acceptance import freeze_design
    spec_path = batch / 'specification.json'
    spec = json.loads(spec_path.read_text())
    label = next(iter(profiles))
    row = {'case_id': 'example', 'group': case['group'], 'profile': label,
           'config_id': attempts[label]['config_id'], 'source_trace_sha256': 'a' * 64}
    other = {**case, 'case_id': 'unused', 'patient_key': 'unused'}
    plan = {'version': assignment_repeat.PLAN_VERSION, 'source_case_count': 2, 'selected_case_count': 1,
            'planned_assignments': 1, 'assignments': [row]}
    design = freeze_design([case, other], MODELS['tool_models'], reader=True, factorial=True,
                           max_attempts=1, scenario_design=EMERGENCY)
    spec.update(scenario_design=EMERGENCY, linked_acceptance=assignment_repeat.freeze(
        design, plan, [case, other], profiles, plan_sha256='b' * 64))
    spec['cases'].append({'case_id': 'unused', 'group': case['group']})
    spec_path.write_text(json.dumps(spec))
    (batch / 'batch_summary.json').write_text(json.dumps({'cases': []}))
    rerun = write_medication_name_report(batch, [*rows, {**other, 'path': 'unused'}], None, tmp_path / 'repeat')
    assert rerun['planned'] == 1 and rerun['assignment_statuses'] == {'not_run': 1}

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
