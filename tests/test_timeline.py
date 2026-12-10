"""Post-hoc timeline reconstruction. Fictional fixtures only."""
import json
from pathlib import Path

import pytest

from handoff import timeline
from sandbox.experiments.linked.formulary_search import FormularyDirectory
from sandbox.experiments.linked.linked_acceptance import linked_profiles
from sandbox.experiments.linked.scenario_design import EMERGENCY_V2

from test_medication_names import MODELS, catalogue
from test_soap_visit import soap_case, soap_runner

PARAMETERS = timeline.load_parameters(Path(timeline.__file__).resolve().parents[1] / 'config'
                                      / 'timing_parameters.json')
P = timeline.central(PARAMETERS)


def call(sequence, role, action, observation=None, response=None, status='completed', phase='consultation'):
    return {'sequence': sequence, 'role': role, 'phase': phase, 'status': status,
            'observation': {'action': action, **(observation or {})}, 'response': response}


def utterance(sequence, role, text, phase='consultation'):
    return {'sequence': sequence, 'speaker_role': role, 'text': text, 'phase': phase}


def run(calls, transcript=(), activities=(), workflow=('direct_consultation', 'physician_prescribing',
                                                       'manual_documentation'), case_id='c', group='copd'):
    return {'run_id': f'{case_id}:{"-".join(workflow)}', 'case_id': case_id, 'group': group,
            'status': 'completed', 'scenario_design': EMERGENCY_V2,
            'prescribing_diagnosis': 'own_assessment', 'calls': list(calls), 'activities': list(activities),
            'artifacts': {'transcript': list(transcript)},
            'conditions': {task: {'workflow': level} for task, level in zip(timeline.WORKFLOWS, workflow)}}


def doctor_quantities(load):
    return [a['quantities'] for a in load['actions'] if a['kind'] == 'human' and a['role'] == 'doctor']


def test_identifiers_and_addresses_are_not_words():
    assert timeline.count_words('S-4f9e34afda6b | Fixture complaint, see http://hl7.org/x 1.0 mmol/L') == 5


def test_note_sections_are_content_and_unknown_prose_is_reported():
    unknown = set()
    units = list(timeline.text_units(
        {'sections': {'Chief Complaint': 'Fixture complaint', 'Vital Signs': 'none recorded'},
         'record_ref': 'chart_0123456789abcdef', 'reading_guide': 'Use the summary first.',
         'mystery': 'An unexpected sentence here'}, unknown))
    assert 'Fixture complaint none recorded' in units
    assert 'An unexpected sentence here' in units
    assert not [u for u in units if 'summary first' in u or 'chart_' in u]
    assert unknown == {'mystery'}


def test_emergency_v2_flags_and_indexes_are_not_read_and_triage_complaints_are_chart_content():
    observation = {
        'allergy_dialogue': 'fixed_history', 'diagnosis_coding_scope': 'Code only what the chart supports today.',
        'fixed_allergy_history': True, 'source_quote_required': True, 'stage_of_visit': 'prior',
        'source_inventory': [{'source_kind': 'lab', 'label': 'Fixture chemistry panel', 'entry_count': 3}],
        'triage_record': {'recorded_reasons': ['Fixture shortness of breath'], 'source': 'ED triage',
                          'attribution': 'Attribute this complaint to the triage record only.'}}
    load = timeline.workload(run([call(1, 'doctor', 'interview', observation, {'action': 'end_interview'})]))
    assert load['unclassified'] == {'keys': [], 'fields': []}
    [quantities] = doctor_quantities(load)
    assert quantities['reading_chart'] == timeline.count_words('Fixture shortness of breath') == 4

def test_an_emergency_v2_note_is_written_once_by_its_sections_not_again_as_its_rendered_text():
    sections = {'Subjective': ['Fixture cough for two days'], 'Objective': ['Fixture temperature 38.1 C'],
                'Assessment': 'Fixture pneumonia likely'}
    rendered = ('Subjective:\n- Fixture cough for two days\nObjective:\n- Fixture temperature 38.1 C\n'
                'Assessment:\nFixture pneumonia likely\nPlan:\nPending')
    draft = {'action': 'draft', 'content': {'sections': sections, 'text': rendered, 'source_sequences': [1]}}
    [quantities] = doctor_quantities(timeline.workload(run([call(1, 'doctor', 'document', {}, draft)])))
    assert quantities['writing'] == 5 + 4 + 3
    confirmed = {'clinical_context': {'confirmed_note': {'version': 1, 'text': rendered}}}
    later = run([call(1, 'doctor', 'document', {}, draft),
                 call(2, 'doctor', 'sign_medication_names', confirmed, {'action': 'search_formulary', 'queries': ['x']})])
    assert 'reading_chart' not in doctor_quantities(timeline.workload(later))[1]

def test_reading_counts_new_content_once_and_never_the_dialogue_the_reader_took_part_in():
    row = {'records': [{'display': 'Fixture lactate', 'value_raw': '1.0', 'unit_raw': 'mmol/L'}]}
    transcript = [utterance(1, 'doctor', 'Any pain today?'), utterance(2, 'patient', 'Fixture complaint.'),
                  utterance(3, 'preconsult_ai', 'What brought you in?', 'preconsult_collection'),
                  utterance(4, 'patient', 'It started yesterday.', 'preconsult_collection')]
    load = timeline.workload(run([
        call(1, 'doctor', 'interview', {'hospital_history': row, 'conversation': transcript,
                                        'required_response': {'format': 'a long instruction text'}},
             {'action': 'read_history', 'section': 'x'}),
        call(2, 'doctor', 'interview', {'hospital_history': row, 'handoff': {'text': 'Patient report:\nFixture'}},
             {'action': 'end_interview', 'reason': 'Enough.'}),
    ], transcript))
    first, second = doctor_quantities(load)
    # The chart row once; the intake turns the physician did not hear are read as prose.
    assert first == {'reading_chart': 4, 'reading_prose': 4 + 3, 'decision': 1, 'lookup': 1}
    assert second == {'reading_prose': 3, 'decision': 1}


def test_result_tables_are_read_row_by_row_without_their_time_qualifiers():
    block = {'presentation': {
        'stage': 'presentation', 'time_basis': 'ED results released to the team at this point; cite a record_ref.',
        'tables': [{'section': 'ed_diagnostic_reports',
                    'common': {'source_kind': 'Fixture laboratory', 'status': 'final', 'unit_raw': 'mmol/L',
                               'time.basis': 'History predating arrival; exact time is not recorded.'},
                    'columns': ['name', 'value_raw', 'record_ref', 'time.recorded_offset_hours'],
                    'rows': [['Fixture lactate', '1.0', 'chart_0123456789abcdef_0', 0.1],
                             ['Fixture sodium', '139', 'chart_fedcba9876543210_0', 0.2]]}]}}
    triage = {'records': [{'record_ref': 'chart_00112233445566778899_0', 'record': {
                  'name': 'Fixture heart rate', 'value_raw': '104', 'unit_raw': 'beats/min', 'flag_raw': 'abnormal',
                  'time': {'basis': 'Fixture triage time', 'recorded_offset_hours': 0.1}}}],
              'time_basis': {'meaning': "Use each record's explicit relative time."}, 'total_count': 1}
    index = {'initial_view': {'sections': {'historical_encounters': {'total_count': 3,
                                                                    'query_section': 'historical_encounters'}}}}
    load = timeline.workload(run([call(1, 'doctor', 'interview',
                                       {'ed_results': block, 'current_encounter_measurements': triage,
                                        'hospital_history': index},
                                       {'action': 'end_interview', 'reason': 'Enough.'})]))
    # Two result rows of four words each and the six-word triage row; no time basis, counts or codes.
    assert doctor_quantities(load) == [{'reading_chart': 4 + 4 + 6, 'decision': 1}]
    assert load['unclassified'] == {'keys': [], 'fields': []}


def test_a_role_does_not_reread_its_own_words_and_failed_calls_are_dropped():
    draft = {'sections': {'Assessment': 'Fixture reasoning about the problem.'}}
    load = timeline.workload(run([
        call(1, 'doctor', 'document', {}, {'action': 'draft', 'content': draft}),
        call(2, 'doctor', 'finalize_note', {'content': {'text': 'Assessment:\nFixture reasoning about the problem.'}},
             {'decision': 'accept', 'reason': 'Fine.'}, status='invalid_schema'),
        call(3, 'doctor', 'finalize_note', {'content': {'text': 'Assessment:\nFixture reasoning about the problem.'}},
             {'decision': 'revise', 'content': {'sections': {'Assessment': 'Fixture reasoning about the problem.\n'
                                                                           'Added a corrected line.'}}}),
    ]))
    writing, review = doctor_quantities(load)
    assert writing == {'decision': 1, 'writing': 5}
    assert review == {'reading_prose': 1, 'decision': 1, 'editing': 4}  # the heading is new; the body is not
    assert load['excluded_calls'] == {'invalid_schema': 1}


def test_ai_calls_cost_latency_and_the_physician_waits_only_for_prescribing_and_documentation_tools():
    load = timeline.workload(run([call(1, 'preconsult_ai', 'collect'), call(2, 'rx_ai', 'propose_medication_names'),
                                  call(3, 'scribe', 'document')]))
    priced = timeline.price(load, P)
    assert priced['physician_waiting_ai_seconds'] == pytest.approx(2 * P['ai_latency_seconds'])
    assert priced['elapsed_seconds'] == pytest.approx(3 * P['ai_latency_seconds'])
    assert priced['physician_active_seconds'] == 0


def test_dialogue_is_priced_by_words_and_turns_for_both_speakers():
    transcript = [utterance(1, 'doctor', 'one two three'), utterance(2, 'patient', 'four five'),
                  utterance(3, 'patient', 'six'), utterance(4, 'doctor', 'seven')]
    load = timeline.workload(run([call(1, 'patient', 'answer', {'patient_memory': {'text': 'x y'}},
                                       {'text': 'four five'})], transcript))
    priced = timeline.price(load, P)
    expected = 7 * P['dialogue_seconds_per_word'] + 3 * P['dialogue_seconds_per_turn']
    assert priced['physician_seconds_by_kind']['dialogue'] == pytest.approx(expected)
    assert priced['patient_seconds'] == pytest.approx(expected)
    assert priced['physician_active_seconds'] == pytest.approx(expected)  # the patient reads nothing


def test_prescribing_charges_entries_and_the_disposition_reason_but_not_study_rationales():
    load = timeline.workload(run([call(1, 'doctor', 'sign_medication_names', {}, {
        'action': 'sign_medication_names', 'reason': 'An internal reason of several words',
        'medications': [{'name': 'ExampleMed', 'problem_id': 'p1', 'reason': 'Treat it', 'evidence_id': 'E1'}],
        'disposition': {'code': 'admit', 'reason': 'Needs observation'}})]))
    assert doctor_quantities(load) == [{'decision': 1, 'entry': 1, 'writing': 2}]


def test_a_signature_whose_names_were_looked_up_counts_as_look_ups_not_entries():
    signed = {'action': 'sign_medication_names', 'medications': [{'name': 'Alpha'}, {'name': 'Beta'}],
              'disposition': {'code': 'admit', 'reason': 'Needs observation'}}
    lookup = {'looked_up_names': ['Alpha', 'Beta'], 'instruction': 'Choose from the returned entries.'}
    load = timeline.workload(run([
        call(1, 'doctor', 'sign_medication_names', {}, signed),
        call(2, 'doctor', 'sign_medication_names', {'catalogue_lookup': lookup}, signed),
        call(3, 'doctor', 'sign_medication_names', {'catalogue_lookup': lookup}, signed),
    ]))
    attempt, signature, again = doctor_quantities(load)
    assert attempt == {'decision': 1, 'lookup': 2}
    assert signature == again == {'decision': 1, 'entry': 2, 'writing': 2}  # one lookup converts one attempt


def _names(action, *names, reason='Needs observation'):
    response = {'action': action, 'medications': [{'name': name} for name in names]}
    if action == 'sign_medication_names':
        response['disposition'] = {'code': 'admit', 'reason': reason}
    return response


def _looked_up(*names):
    return {'catalogue_lookup': {'looked_up_names': list(names), 'instruction': 'Choose from the returned entries.'}}


def test_two_lookups_in_one_decision_charge_each_name_once():
    phase = 'prescribing_names_signature_0'
    sign = 'sign_medication_names'
    load = timeline.workload(run([
        call(1, 'doctor', sign, {}, _names(sign, 'Alpha'), phase=phase),
        call(2, 'doctor', sign, _looked_up('Alpha'), _names(sign, 'Alpha tablet', 'Beta'), phase=phase),
        call(3, 'doctor', sign, _looked_up('Alpha', 'Beta'), _names(sign, 'Alpha tablet', 'Beta tablet'), phase=phase),
    ]))
    first, second, signature = doctor_quantities(load)
    assert first == {'decision': 1, 'lookup': 1}
    assert second == {'decision': 1, 'lookup': 1}  # Beta alone: Alpha was charged at the first attempt
    assert signature == {'decision': 1, 'entry': 2, 'writing': 2}


def test_the_same_name_looked_up_in_two_decisions_is_charged_in_each():
    propose, sign = 'propose_medication_names', 'sign_medication_names'
    proposal, signing = 'prescribing_names_physician_proposal', 'prescribing_names_signature_0'
    load = timeline.workload(run([
        call(1, 'doctor', propose, {}, _names(propose, 'Alpha'), phase=proposal),
        call(2, 'doctor', propose, _looked_up('Alpha'), _names(propose, 'Alpha tablet'), phase=proposal),
        call(3, 'doctor', sign, {}, _names(sign, 'Alpha'), phase=signing),
        call(4, 'doctor', sign, _looked_up('Alpha'), _names(sign, 'Alpha tablet'), phase=signing),
    ]))
    attempt, proposed, again, signed = doctor_quantities(load)
    assert attempt == again == {'decision': 1, 'lookup': 1}
    assert proposed == {'decision': 1, 'entry': 1}
    assert signed == {'decision': 1, 'entry': 1, 'writing': 2}


def _case_runs(case_id, group, extra_words):
    """A baseline and a C3 run of one case; the C3 physician writes fewer words."""
    note = {'sections': {'Assessment': ' '.join(['word'] * 40)}}
    brief = {'text': ' '.join(['said'] * extra_words)}
    manual = run([call(1, 'doctor', 'document', {}, {'action': 'draft', 'content': note})],
                 case_id=case_id, group=group)
    postvisit = run([call(1, 'doctor', 'dictate_addendum', {}, {'action': 'clinical_addendum', 'content': brief})],
                    workflow=('direct_consultation', 'physician_prescribing', 'postvisit'),
                    case_id=case_id, group=group)
    return [timeline.workload(manual), timeline.workload(postvisit)]


def test_contrasts_resample_cases_only_within_groups_that_hold_two_cases():
    two_per_group = [load for i, group in enumerate(['copd', 'copd', 'uti', 'uti'])
                     for load in _case_runs(f'c{i}', group, 5 + i)]
    (note,) = timeline.contrasts(two_per_group, PARAMETERS, draws=40, seed=1)['contrasts']
    assert note['cases'] == 4 and note['uncertainty'] == 'parameters_and_cases_within_groups'
    assert note['reconstructed_seconds'] < 0 and note['share_of_draws_with_same_sign'] == 1.0
    one_in_a_group = two_per_group + _case_runs('c9', 'pneumonia', 5)
    (note,) = timeline.contrasts(one_in_a_group, PARAMETERS, draws=40, seed=1)['contrasts']
    assert note['cases'] == 5 and note['uncertainty'] == 'parameters_only'


def test_every_parameter_lies_in_its_range_and_names_a_source():
    for name, spec in PARAMETERS['parameters'].items():
        assert spec['low'] <= spec['value'] <= spec['high'], name
        assert spec['status'] in {'measured', 'literature', 'calibration_pending', 'assumed'} and spec['source']


@pytest.fixture(scope='module')
def fixture_runs(tmp_path_factory):
    """Five emergency-v2 workflows of the fictional case: the baseline and one step away on each factor."""
    wanted = {('direct_consultation', 'physician_prescribing', 'manual_documentation'),
              ('direct_consultation', 'physician_prescribing', 'postvisit'),
              ('direct_consultation', 'ai_first_prescribing', 'manual_documentation'),
              ('direct_consultation', 'physician_first_prescribing', 'manual_documentation'),
              ('report_before_consultation', 'physician_prescribing', 'manual_documentation')}
    directory = FormularyDirectory(catalogue())
    case = soap_case(directory)
    profiles, _ = linked_profiles(MODELS['tool_models'], factorial=True, scenario_design=EMERGENCY_V2)
    runs = {}
    for label, conditions in profiles.items():
        workflow = tuple(conditions[task].workflow for task in timeline.WORKFLOWS)
        if workflow in wanted:
            root = tmp_path_factory.mktemp('timeline')
            runs[workflow] = soap_runner(root, directory=directory).run_case(case, run_id=f't:{label}', **conditions)
    assert set(runs) == wanted
    return runs


def test_fixture_runs_have_no_unclassified_inputs_and_match_the_constants_they_replace(fixture_runs):
    for workflow, recorded in fixture_runs.items():
        load = timeline.workload(json.loads(json.dumps(recorded)))
        assert load['unclassified'] == {'keys': [], 'fields': []}, workflow
        assert load['default_timing']['doctor'] == sum(
            a['active_seconds'] for a in recorded['activities'] if a['role'] == 'doctor')
        summary = timeline.summarize(load, PARAMETERS)
        assert summary['timing_source'] == timeline.TIMING_SOURCE
        assert summary['timeline'][-1]['end'] == pytest.approx(summary['elapsed_seconds'], abs=0.01)


def test_documentation_conditions_shift_writing_to_dictation_and_reading(fixture_runs):
    manual = timeline.quantities(timeline.workload(fixture_runs[
        ('direct_consultation', 'physician_prescribing', 'manual_documentation')]))
    postvisit = timeline.quantities(timeline.workload(fixture_runs[
        ('direct_consultation', 'physician_prescribing', 'postvisit')]))
    assert manual['writing'] > postvisit['writing'] and manual['dictation'] == 0 < postvisit['dictation']
    assert postvisit['reading_prose'] > manual['reading_prose']


def test_contrasts_compare_one_factor_within_the_case_and_are_reproducible(fixture_runs):
    loads = [timeline.workload(r) for r in fixture_runs.values()]
    first = timeline.contrasts(loads, PARAMETERS, draws=50, seed=3)
    assert first == timeline.contrasts(loads, PARAMETERS, draws=50, seed=3)
    found = {(c['factor'], c['from'], c['to']): c for c in first['contrasts']}
    assert set(found) == {('preconsult', 'direct_consultation', 'report_before_consultation'),
                          ('prescription', 'physician_prescribing', 'ai_first_prescribing'),
                          ('prescription', 'physician_prescribing', 'physician_first_prescribing'),
                          ('prescription', 'ai_first_prescribing', 'physician_first_prescribing'),
                          ('documentation', 'manual_documentation', 'postvisit')}
    note = found[('documentation', 'manual_documentation', 'postvisit')]
    assert note['pairs'] == 1 and note['uncertainty'] == 'parameters_only'
    low, high = note['interval_95']
    assert low <= high and 0 <= note['share_of_draws_with_same_sign'] <= 1
    assert isinstance(note['sign_agrees_with_default_timing'], bool)
