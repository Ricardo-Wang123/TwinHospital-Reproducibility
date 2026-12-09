from copy import deepcopy
import json
from pathlib import Path

import pytest

pytestmark = pytest.mark.legacy

from handoff import rx_batch, rx_queue_recovery as recovery
from sandbox.experiments.linked.continuation import EncounterContinuation
from sandbox.experiments.linked.run_batch import _atomic


def test_tail_resume_and_skip_completed(tmp_path):
    a, b = ('P','A1-B1',17), ('Q','A1-B1',17)
    attempts, done = [], set()
    def execute(unit, dispatch):
        attempts.append(unit)
        if unit == a and dispatch == 1:
            return 'provider_unavailable'
        done.add(unit)
    q = rx_batch.Queue(tmp_path, [a, b], 'frozen', delay=0)
    assert q.run(execute, done.__contains__) == 'complete'
    assert attempts == [a,b,a]
    assert rx_batch.Queue(tmp_path, [a,b], 'frozen').run(execute, done.__contains__) == 'complete'
    assert attempts == [a,b,a]
    logs = [json.loads(line) for line in (tmp_path/'events.jsonl').read_text().splitlines()]
    assert [e['unit'][0] for e in logs if e['event']=='requeued_at_tail']==['P']


def test_separate_shared_report_and_visit_retries_without_counting_a_redispatch_twice():
    from handoff.rx_retry_counts import summarize
    plan = {'cases': [{'case_id': 'P', 'group': 'example'}], 'conditions': ['A1-B1', 'A2-B1'],
            'seeds': [17], 'report_seed': 101}
    prep = {'unit': ['P', 'intake', 101], 'event': 'requeued_at_tail', 'reason': 'completion_length_limit', 'dispatch': 1}
    visit = {**prep, 'unit': ['P', 'A2-B1', 17]}
    journal = [prep, visit, {**visit, 'event': 'retry_limit', 'dispatch': 2},
               {**visit, 'event': 'requeued_after_repair'}, {**visit, 'event': 'verified', 'dispatch': 3}]
    counts = summarize(plan, journal)
    assert counts['shared_intake_stops'] == {'completion_length_limit': 1}
    assert counts['disease_counts'] == {'completion_length_limit': {'example': 2}}
    assert counts['assignments_with_documented_failure'] == counts['assignments_with_multiple_failed_attempts'] == 1
    with pytest.raises(ValueError, match='Multiple stop causes'):
        summarize(plan, [*journal, visit])


def test_blocked_preparation_allows_unassisted_and_other_cases(tmp_path):
    prep=('P','intake',101); assisted=('P','A2-B1',17); solo=('P','A1-B1',17); other=('Q','A1-B1',17)
    trace=[];done=set()
    def worker(unit, dispatch):
        trace.append(unit)
        if unit == prep:
            return 'provider_unavailable'
        done.add(unit)
    q=rx_batch.Queue(tmp_path,[assisted,prep,solo,other],'p',delay=0,max_resumes=1)
    with pytest.raises(rx_batch.Hold,match='Remaining assignments'):
        q.run(worker,done.__contains__)
    assert trace==[prep,solo,other,prep] and done=={solo,other}
    q.run(lambda u,n:done.add(u),done.__contains__,repaired=True)
    assert done=={prep,assisted,solo,other}


def test_audit_fault_pauses_before_another_dispatch(tmp_path):
    a=('P','A1-B1',17);b=('Q','A1-B1',17);trace=[]
    def verify(unit):
        if unit in trace:
            raise ValueError('missing disposition readback')
        return False
    q=rx_batch.Queue(tmp_path,[a,b],'p',delay=0)
    with pytest.raises(rx_batch.Hold,match='missing disposition'):
        q.run(lambda u,n:trace.append(u),verify)
    assert trace==[a]
    with pytest.raises(rx_batch.Hold,match='recorded hold'):
        q.run(lambda u,n:trace.append(u),verify)
    assert trace==[a]


def test_interrupted_inference_reuses_effect_and_checks_original_request(tmp_path):
    identity={'run_id':'fixed'};_atomic(tmp_path/'identity.json',identity)
    path=tmp_path/'continuation.json';journal=EncounterContinuation(path,identity)
    native_calls=[]
    def business():
        native_calls.append(1)
        return {'issued':True}
    req={'operation':'order.attest'};role={'action':'choose'}
    assert journal.invoke('business', req,business)['issued']
    journal.data['inflight']={'kind':'role','request_hash':recovery.digest(role)};journal.save()
    before=deepcopy(journal.data);recovery.prepare_resume(tmp_path);recovery.prepare_resume(tmp_path)
    assert json.loads(next((tmp_path/'queue-recovery').glob('*/original.json')).read_bytes())==before
    resumed=EncounterContinuation(path,identity)
    assert resumed.invoke('business',req,business)['issued']
    assert resumed.invoke('role',role,lambda:'answer')=='answer'
    assert native_calls==[1]
    recovery.verify_resume(tmp_path,require_complete=True)
    resumed.data['entries'][-1]['request_hash']='drift';resumed.save()
    with pytest.raises(ValueError,match='diverged'):
        recovery.verify_resume(tmp_path,require_complete=True)


def test_uncertain_his_operation_never_replayed(tmp_path):
    identity={'run_id':'fixed'};_atomic(tmp_path/'identity.json',identity)
    c=EncounterContinuation(tmp_path/'continuation.json',identity)
    c.data['inflight']={'kind':'business','request_hash':'abc'};c.save()
    unchanged=c.path.read_bytes()
    assert recovery.classify_failure(tmp_path) is None
    with pytest.raises(ValueError,match='native reconciliation'):
        recovery.prepare_resume(tmp_path)
    assert c.path.read_bytes()==unchanged


def test_rejected_role_retried_without_replaying_signed_decision(tmp_path):
    identity={'run_id':'fixed'};_atomic(tmp_path/'identity.json',identity)
    p=tmp_path/'continuation.json';c=EncounterContinuation(p,identity)
    c.invoke('business',{'operation':'order.attest'},lambda:'signed')
    c.invoke('role',{'action':'choose'},lambda:'bad')
    c.data['events']=[{'event':'business_operation','elapsed_seconds':0},{'event':'role_call','elapsed_seconds':0},
                      {'event':'role_response_schema_invalid','correction_scheduled':False}]
    c.save()
    _atomic(tmp_path/'result.json',{'status':'failed','events':[], 'error_type':'TechnicalWorkflowFailure',
                                    'technical_failure_code':'model_output_contract_invalid'})
    recovery.prepare_resume(tmp_path);recovery.prepare_resume(tmp_path)
    restored=EncounterContinuation(p,identity)
    assert restored.invoke('business',{'operation':'order.attest'},lambda:pytest.fail())=='signed'
    assert restored.invoke('role',{'action':'choose'},lambda:'yes')=='yes'
    recovery.verify_resume(tmp_path,require_complete=True)


def test_changed_inflight_request_blocked_before_dispatch(tmp_path):
    from handoff.rx_batch_worker import CheckedContinuation
    identity={'run_id':'fixed'};_atomic(tmp_path/'identity.json',identity)
    path=tmp_path/'continuation.json';c=EncounterContinuation(path,identity)
    c.data['inflight']={'kind':'role','request_hash':recovery.digest({'action':'original'})};c.save()
    recovery.prepare_resume(tmp_path)
    guard=CheckedContinuation(path,identity)
    with pytest.raises(ValueError,match='before external dispatch'):
        guard.invoke('role',{'action':'changed'},lambda:pytest.fail('dispatched divergent request'))
    assert guard.invoke('role',{'action':'original'},lambda:'valid')=='valid'


@pytest.mark.parametrize('role,action', [('patient', 'answer'), ('doctor', 'sign_medication_names')])
def test_first_truncated_role_call_resumes_only_the_same_request(tmp_path, role, action):
    from sandbox.experiments.linked.continuation import EncounterDeferred
    from sandbox.experiments.linked.provider import ModelCallError
    identity = {'run_id': 'frozen'}
    _atomic(tmp_path/'identity.json', identity)
    path = tmp_path/'continuation.json'
    run = EncounterContinuation(path, identity, retry_output_limit=True)
    request = {'scope': 'fixture', 'role': role, 'model_family': None, 'observation': {'action': action}}
    def truncated():
        raise ModelCallError('Truncated before a valid response', request_id='incomplete', reason_code='completion_length_limit')
    with pytest.raises(EncounterDeferred):
        run.invoke('role', request, truncated)
    assert not run.data['entries'] and not (tmp_path/'result.json').exists()
    assert recovery.classify_failure(tmp_path) == 'completion_length_limit'
    again = EncounterContinuation(path, identity, retry_output_limit=True)
    with pytest.raises(ValueError, match='differs'):
        again.invoke('role', {**request, 'role': 'different'}, lambda: pytest.fail('changed input was dispatched'))
    response = {'action': action}
    assert again.invoke('role', request, lambda: response, lambda: {'last_request_id': 'complete'}) == response
    issue, = again.data['interruptions']
    assert (issue['request_id'],issue['recovery_request_id'],issue['status']) == ('incomplete','complete','response_recovered')
    duration = issue['operation']['elapsed_end_seconds'] - issue['operation']['elapsed_start_seconds']
    assert recovery.additional_role_seconds(tmp_path, {'calls': [], 'continuation': again.data}) == duration
    with pytest.raises(ValueError, match='retry policy'):
        EncounterContinuation(path, identity)


def test_truncated_corrective_call_keeps_order_binding_and_charges_its_time_once(tmp_path):
    identity = {'run_id':'fixed'}
    _atomic(tmp_path/'identity.json',identity)
    cp = EncounterContinuation(tmp_path/'continuation.json',identity)
    assert cp.invoke('business',{'operation':'order.attest'},lambda:'order') == 'order'
    obs = {'action':'choose_ed_destination'}
    original = {'scope':'fixed:P:A1-B1:dest','role':'doctor','model_family':None,'observation':obs}
    existing = tmp_path/'queue-recovery'/'initial'
    existing.mkdir(parents=True)
    binding = {'run_id':'fixed','reason':'interrupted_local_step','entry_position':1,
               'kind':'role','request_hash':recovery.digest(original)}
    _atomic(existing/'receipt.json',binding)
    sent = {**obs,'technical_retry_feedback':{'mode':'answered_chart_query'}}
    call = {'sequence':2,'role':'doctor','phase':'dest','status':'failed','request_id':'req-2',
            'observation':obs,'wall_seconds':4.75,'execution_segment':cp.data['segments']}
    encounter = {'case_id':'P','run_id':'fixed','config_id':'A1-B1'}
    failed = {**encounter,'status':'failed','error_type':'ModelCallError','calls':[call]}
    _atomic(tmp_path/'result.json',failed)
    cp.data['events'] = [{'event':'role_call','call_sequence':2,'role':'doctor','phase':'dest',
                         'status':'failed','elapsed_seconds':0}]
    cp.save()
    (tmp_path/'requests').mkdir()
    raw = {**encounter,'role':'doctor','request_id':'req-2','finish_reason':'length',
           'failure_reason_code':'completion_length_limit','request_body':{'messages':[
               {'role':'user','content':json.dumps(sent)}]}}
    _atomic(tmp_path/'requests/req-2.json',raw)
    fb = tmp_path/'queue-recovery'/f'feedback-{cp.data["segments"]}-1.json'
    _atomic(fb,{'submitted_input_sha256':recovery.digest(sent),'clinical_input_sha256':recovery.digest(obs)})
    assert recovery.classify_failure(tmp_path) == recovery.TRUNCATED
    before = cp.path.read_bytes()
    recovery.prepare_resume(tmp_path,check_only=True)
    assert cp.path.read_bytes() == before
    recovery.prepare_resume(tmp_path)
    recovery.prepare_resume(tmp_path)
    resumed = EncounterContinuation(cp.path,identity)
    assert resumed.invoke('business',{'operation':'order.attest'},lambda:pytest.fail()) == 'order'
    assert resumed.invoke('role',original,lambda:'discharge') == 'discharge'
    recovery.verify_resume(tmp_path,require_complete=True)
    assert recovery.additional_role_seconds(tmp_path,{'run_id':'fixed','calls':[]}) == 4.75
    assert recovery.additional_role_seconds(tmp_path,{'run_id':'fixed','calls':[{'request_id':'req-2'}]}) == 0


def test_format_retry_preserves_preceding_role_and_counts_observed_model_time(tmp_path):
    from handoff.rx_batch_worker import CheckedContinuation
    identity={'run_id':'stable'};_atomic(tmp_path/'identity.json',identity)
    c=EncounterContinuation(tmp_path/'continuation.json',identity); first={'action':'initial'};last={'action':'review'}
    recorded=[]
    class Model:
        def session(self,*args):
            return self
        def respond(self,obs):
            recorded.append(obs)
            return 'reply'
    actor=c.factory(Model()).session('scope','doctor')
    actor.respond(first);actor.respond(last)
    c.data['events']=[{'event':'role_call','elapsed_seconds':0},{'event':'role_call','elapsed_seconds':0},
                      {'event':'role_response_schema_invalid','correction_scheduled':False,'elapsed_seconds':0}]
    c.data['entries'][-1]['elapsed_seconds']=7.25
    c.save();_atomic(tmp_path/'result.json',{'status':'failed','events':[],'error_type':'TechnicalWorkflowFailure',
                                              'technical_failure_code':'model_output_contract_invalid'})
    recovery.prepare_resume(tmp_path);recovery.prepare_resume(tmp_path)
    assert len(json.loads(c.path.read_bytes())['entries'])==1
    same=CheckedContinuation(c.path,identity);worker=same.factory(Model()).session('scope','doctor')
    worker.respond(first);worker.respond(last)
    assert len(recorded)==3 and recorded[-1]['action']=='review'
    assert set(recorded[-1])-set(last)=={'technical_retry_feedback'}
    assert len(list((tmp_path/'queue-recovery').glob('feedback-*.json')))==1
    recovery.verify_resume(tmp_path,require_complete=True)
    run={'run_id':'stable','calls':[{'request_id':'observed'}], 'continuation':{'interruptions':[
        {'number':1,'request_id':'observed','reason_code':'timeout','operation':{
            'role':'doctor','elapsed_start_seconds':2,'elapsed_end_seconds':6}},
        {'number':2,'request_id':'interrupted','reason_code':'timeout','operation':{
            'role':'doctor','elapsed_start_seconds':10,'elapsed_end_seconds':13}},
        {'number':3,'reason_code':'registration_readback_pending','operation':{'role':'registrar'}}]}}
    assert recovery.additional_role_seconds(tmp_path,run)==10.25


@pytest.mark.parametrize(('event','allowed'),[('medication_name_search_repeated',True),('business_operation',False)])
def test_dry_requeue_checks_local_lookup_marker_and_rejects_external_effect(tmp_path,event,allowed):
    identity={'run_id':'fixed'};_atomic(tmp_path/'identity.json',identity)
    p=tmp_path/'continuation.json';c=EncounterContinuation(p,identity)
    c.invoke('role',{'action':'search'},lambda:'duplicate')
    c.data['events']=[{'event':'role_call','elapsed_seconds':0},{'event':event,'elapsed_seconds':0}]
    c.save();before=p.read_bytes()
    _atomic(tmp_path/'result.json',{'status':'failed','events':[],'error_type':'TechnicalWorkflowFailure',
                                    'technical_failure_code':'repeated_formulary_lookup'})
    if allowed:
        recovery.prepare_resume(tmp_path,check_only=True)
    else:
        with pytest.raises(ValueError,match='subsequent effects'):
            recovery.prepare_resume(tmp_path,check_only=True)
    assert p.read_bytes()==before and not (tmp_path/'queue-recovery').exists()
    if allowed:
        recovery.prepare_resume(tmp_path)
        assert not json.loads(p.read_bytes())['entries']



def test_recovery_recognises_corrected_lookup_without_reversing_other_calls(tmp_path):
    identity={'run_id':'fixed'};_atomic(tmp_path/'identity.json',identity)
    p=tmp_path/'continuation.json';c=EncounterContinuation(p,identity)
    c.invoke('role',{'action':'lookup'},lambda:'duplicate')
    call={'role':'doctor','phase':'select','call_sequence':4,'elapsed_seconds':0}
    c.data['events']=[{'event':'role_call',**call},{'event':'role_response_structure_normalized',**call},
                      {'event':'role_response_corrected',**call},
                      {'event':'medication_name_search_repeated','role':'doctor','phase':'select'}]
    c.save();_atomic(tmp_path/'result.json',{'status':'failed','events':[],'error_type':'TechnicalWorkflowFailure',
                                              'technical_failure_code':'repeated_formulary_lookup'})
    recovery.prepare_resume(tmp_path,check_only=True)
    c.data['events'][2]['call_sequence']=3;c.save()
    with pytest.raises(ValueError,match='subsequent effects'):
        recovery.prepare_resume(tmp_path,check_only=True)
