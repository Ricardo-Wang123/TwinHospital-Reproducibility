import json

from jsonschema import Draft202012Validator
import pytest

pytestmark = pytest.mark.legacy

from handoff import rx_retry_format as retry
from sandbox.experiments.linked import ollama


@pytest.mark.parametrize('ids', [[], ['first', 'second']])
def test_patient_responds_with_only_released_facts_or_unknown(ids):
    observation = {'action': 'answer', 'patient_memory': {'patient_facts': [{'fact_id': i} for i in ids]}}
    messages = [{'role': 'user', 'content': json.dumps(observation)}]
    schema = Draft202012Validator(ollama.response_format(messages))
    def answer(selected, unknown):
        return {'action': 'answer', 'expressed_fact_ids': selected, 'unanswered': unknown}
    assert schema.is_valid(answer([], True))
    assert not schema.is_valid(answer(['absent'], False))
    if ids:
        assert schema.is_valid(answer(ids, False)) and schema.is_valid(answer([ids[1]], True))
        assert not schema.is_valid(answer([ids[0], ids[0]], False))
    else:
        assert not schema.is_valid(answer([], False))


def validator(reason, obs, previous, directory=None, queries=()):
    feedback = retry.correction(reason, obs, previous, 'ordinary reminder', queries)
    messages = [{'role': 'user', 'content': json.dumps({**obs, 'technical_retry_feedback': feedback})}]
    return Draft202012Validator(retry.response_format(messages, ollama.response_format, directory))


def test_corrected_read_receipt_selects_an_actual_nonempty_fact():
    obs = {'action': 'prepare_consultation', 'source_quote_required': True, 'handoff': {'facts': [
        {'fact_id': 'source-a', 'value': 'first fact'}, {'fact_id': 'source-b', 'value': 'second fact'},
        {'fact_id': 'empty', 'value': ''}]}}
    v = validator('model_output_contract_invalid', obs, {})
    row = {'action': 'report_read', 'evidence_fact_id': 'source-a'}
    assert v.is_valid(row) and v.is_valid({**row, 'evidence_fact_id': 'source-b'})
    assert not v.is_valid({**row, 'evidence_fact_id': 'source-z'})
    assert not v.is_valid({**row, 'evidence_fact_id': 'empty'})


def test_corrected_chart_allows_independent_choice_and_new_evidence():
    obs = {'action': 'choose_ed_destination', 'clinical_context': {'hospital_history': {
        'initial_view': {'sections': {'reports': {}, 'prior': {}}},
        'last_query_feedback': {'section': 'reports', 'status': 'visible', 'next_offset': 8},
        'queried_pages': [{'encounter_ref': 'prior-2'}]}}}
    old = {'action': 'read_history', 'section': 'reports', 'term': 'test value', 'offset': 0, 'limit': 4}
    v = validator('repeated_history_lookup', obs, old)
    for code in ['admit', 'discharge']:
        assert v.is_valid({'action': 'ed_disposition', 'code': code})
    for change in ({'term': 'test'}, {'term': 'test values'}, {'term': 'next value'}, {'section': 'prior'},
                   {'offset': 8}, {'encounter_key': 'prior-2'}):
        assert v.is_valid({**old, **change}), change
    for change in ({}, {'term': 'TEST VALUE'}, {'encounter_key': 'unseen'}, {'term': 'a'*2000},
                   {'section': 'z'*2000}, {'offset': 100000}):
        assert not v.is_valid({**old, **change}), change


def test_corrected_name_lookup_uses_all_catalogue_names_and_preserves_real_choices():
    class Directory:
        orderable_names = {'Alpha formulation', 'Beta tablet', 'Zeta product'}
    obs = {'action': 'sign_medication_names', 'available_medication_names': ['Alpha formulation', 'Beta tablet'],
           'names_only_response': True, 'require_medication_name_decision': True,
           'formulary_search': {'orderable_names': 3}, 'medication_name_search_results': [
               {'query': 'alpha', 'offset': 0, 'page_size': 8, 'total': 12}]}
    original = {'action': 'search_formulary', 'queries': ['alpha']}
    v = validator('repeated_formulary_lookup', obs, original, Directory())
    assert not v.is_valid(original)
    assert v.is_valid({**original, 'offset': 8})
    assert v.is_valid({**original, 'queries': ['zet']})
    assert not v.is_valid({**original, 'queries': ['no match in any name']})
    for names in (['Beta tablet'], ['Alpha formulation'], ['Alpha formulation', 'Beta tablet']):
        assert v.is_valid({'action': 'sign_medication_names', 'medication_names': names})
    assert not v.is_valid({'action': 'sign_medication_names', 'medication_names': ['Zeta product']})
    assert not v.is_valid({'action': 'sign_medication_names', 'medication_names': []})
    no_results = {**obs, 'available_medication_names': []}
    empty = validator('repeated_formulary_lookup', no_results, original, Directory())
    assert empty.is_valid({**original, 'queries': ['beta']})
    assert not empty.is_valid({'action': 'sign_medication_names', 'medication_names': ['Beta tablet']})
    with pytest.raises(ValueError, match='verified'):
        validator('repeated_formulary_lookup', obs, original)


def test_ordinary_requests_keep_original_output_format():
    obs = {'action': 'choose_ed_destination'}
    messages = [{'role': 'user', 'content': json.dumps(obs)}]
    assert retry.response_format(messages, ollama.response_format, None) == ollama.response_format(messages)


def test_corrected_disposition_remembers_queries_from_earlier_pages():
    chart = {'initial_view':{'sections':{'reports':{}, 'history':{}}},
             'last_query_feedback':{'section':'reports','status':'no_recorded_result'}}
    obs = {'action':'choose_ed_destination','clinical_context':{'hospital_history':chart}}
    first = {'action':'read_history','section':'reports','term':'ABC','offset':0,'limit':8}
    second = {**first,'term':'ABD'}
    v = validator('repeated_history_lookup',obs,second,queries=[first,second])
    for word in ['ABC','abc','ABD','abd']:
        assert not v.is_valid({**first,'term':word})
    for word in ['AB','ABCD','AAC','ABE','CBA','new keyword']:
        assert v.is_valid({**first,'term':word})
    assert v.is_valid({**first,'section':'history'})
    assert all(v.is_valid({'code':k,'action':'ed_disposition'}) for k in ('admit','discharge'))


def test_scope_followup_is_limited_to_the_corrected_disposition(tmp_path):
    from handoff.rx_batch_worker import CheckedContinuation
    (tmp_path/'queue-recovery').mkdir()
    guard = CheckedContinuation(tmp_path/'continuation.json',{'run_id':'synthetic'})
    chart = {'initial_view':{'sections':{'reports':{}}},'last_query_feedback':{}}
    obs = {'action':'choose_ed_destination','clinical_context':{'hospital_history':chart}}
    seen = []
    class Actor:
        def session(self,*args):
            return self
        def respond(self, observation):
            seen.append(observation)
            return {'action':'read_history','section':'reports','offset':0,'limit':8,'term':str(len(seen))}
    factory = guard.factory(Actor())
    actor = factory.session('one:destination','doctor')
    actor.respond(obs)
    guard.rejected[1] = 'repeated_history_lookup'
    actor.respond(obs)
    actor.respond(obs)
    assert [r['term'] for r in seen[-1]['technical_retry_feedback']['answered_requests']] == ['1','2']
    factory.session('other:destination','doctor').respond(obs)
    assert 'technical_retry_feedback' not in seen[-1] and 'technical_retry_feedback' not in seen[0]


def test_catalogue_recovery_keeps_every_returned_page_without_selecting_a_drug():
    class Directory:
        orderable_names = {'First formulation','Second product','Another name'}
    obs={'action':'sign_medication_names','names_only_response':True,'require_medication_name_decision':True,
         'available_medication_names':['First formulation','Second product'],'formulary_search':{'orderable_names':3}}
    first={'action':'search_formulary','queries':['first'],'offset':0}
    later={'action':'search_formulary','queries':['second'],'offset':0}
    pages=[{'query':'first','offset':0,'page_size':8,'total':15},
           {'query':'first','offset':8,'page_size':8,'total':15},
           {'query':'second','offset':0,'page_size':8,'total':12}]
    feedback=retry.correction('repeated_formulary_lookup',obs,later,'unused',[first,later],pages)
    msg=[{'role':'user','content':json.dumps({**obs,'technical_retry_feedback':feedback})}]
    v=Draft202012Validator(retry.response_format(msg,ollama.response_format,Directory()))
    assert not v.is_valid(first) and not v.is_valid({**first,'offset':8}) and not v.is_valid(later)
    assert v.is_valid({**later,'offset':8})
    assert v.is_valid({'queries':['another name'],'action':'search_formulary'})
    assert all(v.is_valid({'medication_names':[n],'action':'sign_medication_names'}) for n in obs['available_medication_names'])
    assert not v.is_valid({'medication_names':['Another name'],'action':'sign_medication_names'})


def test_medication_history_and_catalogue_have_distinct_schemas_on_retry():
    from sandbox.experiments.linked.formulary_search import FormularyDirectory
    from test_medication_names import catalogue

    directory = FormularyDirectory(catalogue())
    obs = {'action': 'sign_medication_names', 'names_only_response': True,
           'available_medication_names': ['ExampleMed'], 'available_chart_sections': ['historical_orders'],
           'formulary_search': {'orderable_names': len(directory.orderable_names)}}
    lookup = {'action': 'read_history', 'section': 'formulary', 'term': 'ExampleMed', 'offset': 0, 'limit': 5}
    schema = ollama.response_format([{'role': 'user', 'content': json.dumps(obs)}])
    for v in [Draft202012Validator(schema),
              validator('repeated_formulary_lookup', obs, {'queries': ['unmatched']}, directory)]:
        assert not v.is_valid(lookup)
        assert v.is_valid({**lookup, 'section': 'historical_orders'})
        assert not v.is_valid({**lookup, 'section': 'ed_closing_reports'})
        assert v.is_valid({'action': 'search_formulary', 'queries': ['examplemed'], 'offset': 0})
