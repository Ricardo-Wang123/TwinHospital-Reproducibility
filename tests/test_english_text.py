"""Fixed dialogue, report and fictional case text is English."""

import importlib.util
import json
from pathlib import Path
import re

from handoff.prepare_synthetic import EXAMPLE_PRIOR_PLANS
from sandbox.experiments.linked import ed_allergy_review as allergies
from sandbox.experiments.linked.case_preparation.synthetic_execution_v2 import build_execution_case
from sandbox.experiments.linked.cases import FORMULARY, GROUPS
from sandbox.experiments.linked.intake import UNKNOWN_REPLY, intake_summary, patient_answer
from sandbox.experiments.linked.patient_medications import MEDRECON, with_medication_memory

CJK = re.compile(r'[　-〿㐀-鿿＀-￯]')
ALLERGY = {'fact_id': 'allergy', 'topic': allergies.PATIENT_TOPIC, 'status': 'reported',
           'value': "I'm allergic to latex and azithromycin.",
           'allergens': [{'name': 'latex', 'reaction': 'hives'}, {'name': 'azithromycin'}]}


def preparation_script(name):
    path = Path(__file__).resolve().parents[1] / 'data' / 'preparation' / f'{name}.py'
    spec = importlib.util.spec_from_file_location(name, path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_allergy_statements_are_english():
    assert allergies.patient_statement(ALLERGY, 'question') == "I'm allergic to latex and azithromycin."
    assert allergies.patient_statement(ALLERGY, 'volunteer') == "By the way, I'm allergic to latex and azithromycin."
    assert allergies.patient_statement(ALLERGY, 'reaction') == (
        "I get hives from latex. I can't say exactly how I react to azithromycin.")
    none_known = {**ALLERGY, 'value': 'As far as I know, I have no allergies.', 'allergens': []}
    assert allergies.patient_statement(none_known, 'volunteer') == 'By the way, as far as I know, I have no allergies.'
    assert allergies.REACTION_QUESTION.search('What reaction did you have to latex?')
    assert allergies.REACTION_QUESTION.search('How did you react to it?')
    assert allergies.MEDICATION_HISTORY_QUESTION.search('What are your usual medications?')


def test_prepared_allergy_history_is_english():
    spoken_parts = preparation_script('prepare_fixed_allergies').spoken_parts
    words, names = spoken_parts({'status': 'reported', 'items': [
        {'identity': 'metronidazole', 'name': 'Fictional brand', 'sources': [{'reaction': 'Nausea'}, {'reaction': 'rash'}]},
        {'identity': 'fictional', 'name': 'Fictional drug', 'sources': [{}]},
        {'identity': 'latex', 'name': 'Latex', 'sources': [{'reaction': 'hives'}]}]})
    assert words == "I'm allergic to metronidazole (Flagyl), Fictional drug and latex."
    assert names == [{'name': 'metronidazole (Flagyl)', 'reaction': 'nausea and a rash'},
                     {'name': 'Fictional drug', 'reaction': None}, {'name': 'latex', 'reaction': 'hives'}]
    assert spoken_parts({'status': 'none_known', 'items': []})[0] == 'As far as I know, I have no allergies.'


def test_patient_reply_and_intake_report_are_english():
    fact = {'fact_id': 'cough', 'topic': 'symptom', 'status': 'reported', 'value': 'I have a cough'}
    memory = {'patient_facts': [fact]}
    answer = patient_answer({'patient_memory': memory, 'question': 'Why are you here?'}, {'expressed_fact_ids': ['cough']})
    assert answer['text'] == 'I have a cough.'
    answer = patient_answer({'patient_memory': memory, 'question': 'Any fever?'},
                            {'expressed_fact_ids': [], 'unanswered': True})
    assert answer['text'] == UNKNOWN_REPLY == "I don't know."
    report = intake_summary({'elicited_facts': [fact], 'unanswered_questions': ['Any fever?'],
                             'demographics': {'age': 60, 'sex': 'F'},
                             'triage_record': {'recorded_reasons': ['Dyspnea', 'Cough']}},
                            {'fact_ids': ['cough']})['content']
    assert report['text'].splitlines() == [
        'Age: 60', 'Sex: F', 'Triage record: Dyspnea, Cough.', 'Patient report:', 'I have a cough',
        'Anything the patient did not confirm remains to be verified.']


def test_medication_recall_facts_are_english():
    chart = {'current_use_record': {'items': [{'source_kind': MEDRECON, 'name': 'Fictional inhaler',
                                               'source_ref': 'fictional-ref'}]}}
    memory = with_medication_memory('fictional', {'patient_facts': []}, chart)
    assert [fact['value'] for fact in memory['patient_facts']] == [
        'My medication list from before this ED visit includes Fictional inhaler.']


def test_fictional_example_patients_speak_english():
    for group in GROUPS:
        case = build_execution_case(group, 100101, FORMULARY, prior_plans=EXAMPLE_PRIOR_PLANS)
        assert not CJK.search(json.dumps(case['patient_initial'], ensure_ascii=False)), group
        assert not CJK.search(json.dumps(case['his_initial']['historical_encounters'], ensure_ascii=False)), group
