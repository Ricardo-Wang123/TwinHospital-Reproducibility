from copy import deepcopy
import json
from pathlib import Path

import pytest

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
