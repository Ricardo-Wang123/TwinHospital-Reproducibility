"""Reconcile an interrupted inference call without replaying committed OpenHIS writes."""

from math import isfinite
import json
import re

from .rx_study import digest, read
from sandbox.experiments.linked.run_batch import _atomic
from sandbox.experiments.linked.technical_attempts import fresh_retry_reason

REJECTED = {'model_output_json_invalid', 'model_output_contract_invalid', 'model_output_boundary_invalid',
            'repeated_clinical_inquiry', 'repeated_history_lookup', 'repeated_formulary_lookup',
            'prescription_validation_failed'}
INVALID_EVENTS = {'role_response_json_invalid', 'role_response_schema_invalid', 'role_response_boundary_invalid'}
TRUNCATED = 'corrective_response_truncated'


def optional(path):
    return read(path) if path.is_file() else {}


def truncated_correction(unit, checkpoint, result):
    """Bind a provider's output-limit receipt to the uncommitted corrective role call."""
    if result.get('error_type') != 'ModelCallError' or not result.get('calls') or checkpoint.get('inflight'):
        return None
    call = result['calls'][-1]
    rid = call.get('request_id', '')
    if not re.fullmatch('[a-zA-Z0-9_-]+', rid or '') or call.get('status') != 'failed':
        return None
    raw = optional(unit/'requests'/(rid+'.json'))
    if raw.get('failure_reason_code') != 'completion_length_limit' or raw.get('finish_reason') != 'length':
        return None
    current = checkpoint['identity']['run_id']
    if (current != result['run_id'] or any(raw.get(k) != result[k] for k in ('run_id','case_id','config_id'))
            or raw.get('role') != call['role'] or raw.get('request_id') != rid):
        raise ValueError('Unbound truncated provider response')
    obs = call['observation']
    scope = ':'.join((current, result['case_id'], result['config_id'], call['phase']))
    expected = digest({'scope':scope, 'role':call['role'], 'model_family':call.get('model_family'), 'observation':obs})
    last_user = next((m['content'] for m in reversed(raw['request_body']['messages']) if m['role']=='user'), '')
    sent = json.loads(last_user)
    pos = len(checkpoint['entries'])
    feedback = optional(unit/'queue-recovery'/f'feedback-{call["execution_segment"]}-{pos}.json')
    if (not feedback or feedback['submitted_input_sha256'] != digest(sent)
            or feedback['clinical_input_sha256'] != digest(obs)
            or {k:v for k,v in sent.items() if k!='technical_retry_feedback'} != obs):
        return None
    bound = any((row['entry_position'],row['kind'],row['request_hash']) == (pos,'role',expected)
                for row in (read(f) for f in (unit/'queue-recovery').glob('*/receipt.json')))
    if not bound:
        raise ValueError('Truncated corrective call has no original input binding')
    return {'request_id':rid, 'entry_position':pos, 'request_hash':expected, 'wall_seconds':call['wall_seconds']}


def classify_failure(unit):
    checkpoint = optional(unit / 'continuation.json')
    result = optional(unit / 'result.json')
    marker = checkpoint.get('inflight') or {}
    if marker and marker.get('kind') not in ('role', 'timestamp') and marker.get('operation') != 'registration.create':
        return None
    if marker.get('kind') in ('role', 'timestamp'):
        return 'interrupted_local_step'
    unresolved = [i for i in checkpoint.get('interruptions', []) if i['status'] == 'waiting_retry'
                  and i['entry_position'] == len(checkpoint['entries'])]
    if unresolved:
        return unresolved[-1]['reason_code']
    if result.get('status') == 'failed':
        if truncated_correction(unit,checkpoint,result):
            return TRUNCATED
        reason = fresh_retry_reason(result)
        if reason in REJECTED:
            return reason
    if not result and checkpoint.get('events'):
        last = checkpoint['events'][-1]
        if last['event'] in INVALID_EVENTS and last.get('correction_scheduled') is False:
            return 'model_output_contract_invalid'
    return None


def verify_resume(unit, *, require_complete):
    archive = unit / 'queue-recovery'
    if not archive.is_dir():
        return
    checkpoint = read(unit / 'continuation.json')
    if checkpoint['identity'] != read(unit / 'identity.json'):
        raise ValueError('Checkpoint identity mismatch during queue reconciliation')
    for path in sorted(archive.glob('*/receipt.json')):
        record = read(path)
        if record['run_id'] != checkpoint['identity']['run_id']:
            raise ValueError('Retry receipt belongs to another encounter')
        position = record['entry_position']
        if position < len(checkpoint['entries']):
            entry = checkpoint['entries'][position]
            if (entry['kind'], entry['request_hash']) != (record['kind'], record['request_hash']):
                raise ValueError('Recovered step diverged from the recorded request')
        elif require_complete:
            raise ValueError('A previously interrupted step has no matching completed request')


def response_annotation(event, call, reason):
    """Recognize annotations of this one model response, never a subsequent external action."""
    for field in ('role', 'phase', 'call_sequence'):
        if field in event and event[field] != call.get(field):
            return False
    name = event['event']
    if name.startswith('role_response_'):
        return True
    if name == 'medication_name_search_repeated':
        return reason == 'repeated_formulary_lookup'
    return name == 'record_question_routed' and reason in {'repeated_history_lookup', 'repeated_clinical_inquiry'}


def prepare_resume(unit, *, check_only=False):
    path = unit / 'continuation.json'
    if not path.is_file():
        return
    checkpoint = read(path)
    if checkpoint['identity'] != read(unit / 'identity.json'):
        raise ValueError('Refusing to resume a different encounter')
    before = digest(checkpoint)
    archive = unit / 'queue-recovery'
    staged = archive / before
    if (staged / 'receipt.json').is_file():
        after = read(staged / 'resume.json')
        if read(staged / 'receipt.json')['resume_sha256'] != digest(after):
            raise ValueError('Damaged recovery transaction')
        if not check_only:
            _atomic(path, after)
        verify_resume(unit, require_complete=False)
        return
    verify_resume(unit, require_complete=False)
    marker = checkpoint.get('inflight') or {}
    kind = marker.get('kind')
    if marker and kind not in ('role', 'timestamp'):
        if marker.get('operation') == 'registration.create':
            return  # The native idempotent registration has its own readback recovery.
        raise ValueError('Unconfirmed OpenHIS operation requires native reconciliation')
    entries = checkpoint['entries']
    events = checkpoint['events']
    result = optional(unit / 'result.json')
    limit = truncated_correction(unit, checkpoint, result)
    if limit:
        rid = limit['request_id']
        if any(read(f).get('truncated_request_id') == rid for f in archive.glob('*/receipt.json')):
            return
        call = result['calls'][-1]
        last = events[-1] if events else {}
        if (last.get('event'),last.get('call_sequence'),last.get('status'),last.get('role'),last.get('phase')) != (
                'role_call',call['sequence'],'failed',call['role'],call['phase']):
            raise ValueError('Cannot separate the truncated call from later encounter events')
        if check_only:
            return
        staged.mkdir(mode=0o700,parents=True,exist_ok=True)
        _atomic(staged/'original.json',checkpoint)
        _atomic(staged/'result.json',result)
        events.pop()
        row={'run_id':checkpoint['identity']['run_id'], 'reason':TRUNCATED, 'kind':'role',
             'entry_position':limit['entry_position'], 'request_hash':limit['request_hash'],
             'original_sha256':before, 'original_segment':checkpoint['segments'],
             'resume_sha256':digest(checkpoint), 'truncated_request_id':rid}
        _atomic(staged/'resume.json',checkpoint)
        _atomic(staged/'receipt.json',row)
        _atomic(path,checkpoint)
        return
    if marker:
        reason, position, expected = 'interrupted_local_step', len(entries), marker['request_hash']
    else:
        reason = classify_failure(unit)
        if reason not in REJECTED:
            return
        # A prior retry can stop again before the rejected response has been regenerated.
        # If the saved failure is stale, keep the already prepared checkpoint intact.
        if archive.is_dir() and any(read(r)['entry_position'] == len(entries) for r in archive.glob('*/receipt.json')):
            return
        if not entries or entries[-1]['kind'] != 'role':
            raise ValueError('No uncommitted role response can be retried at this boundary')
        position, kind, expected = len(entries)-1, 'role', entries[-1]['request_hash']
    if not marker:
        # Drop exactly one rejected inference. All earlier responses and native effects stay in the journal.
        entry = entries[-1]
        req_id = entry.get('metadata', {}).get('last_request_id')
        last_call = next((i for i in reversed(range(len(events))) if events[i]['event'] == 'role_call'), None)
        if (last_call is None or
                any(not response_annotation(e, events[last_call], reason) for e in events[last_call+1:]) or
                (req_id and result and result.get('calls') and result['calls'][-1].get('request_id') != req_id)):
            raise ValueError('Rejected inference cannot be separated from subsequent effects')
    if check_only:
        return
    staged.mkdir(mode=0o700, parents=True, exist_ok=True)
    _atomic(staged / 'original.json', checkpoint)
    if result:
        _atomic(staged / 'result.json', result)
    if marker:
        checkpoint.pop('inflight')
    else:
        del events[last_call:]
        entries.pop()
    receipt = {'run_id':checkpoint['identity']['run_id'], 'reason':reason, 'kind':kind,
               'entry_position':position, 'request_hash':expected, 'original_sha256':before,
               'original_segment':checkpoint['segments'],
               'resume_sha256':digest(checkpoint)}
    _atomic(staged / 'resume.json', checkpoint)
    _atomic(staged / 'receipt.json', receipt)
    _atomic(path, checkpoint)


def additional_role_seconds(unit, run):
    """Count observed role calls discarded at a technical retry exactly once."""
    known = {('request', c['request_id']) for c in run['calls'] if c.get('request_id')}
    durations = []

    def add(key, seconds):
        if key in known:
            return
        if type(seconds) not in (float, int) or not isfinite(seconds) or seconds < 0:
            raise ValueError('Invalid duration on a recorded role attempt')
        known.add(key)
        durations.append(seconds)

    for receipt in (unit / 'queue-recovery').glob('*/receipt.json'):
        row = read(receipt)
        if row['reason'] == TRUNCATED:
            original = read(receipt.parent/'original.json')
            result = read(receipt.parent/'result.json')
            limit = truncated_correction(unit, original, result)
            if (not limit or result['run_id'] != run['run_id'] or limit['request_id'] != row['truncated_request_id']
                    or (limit['entry_position'],limit['request_hash']) != (row['entry_position'],row['request_hash'])):
                raise ValueError('Unbound model duration for a truncated correction')
            add(('request',limit['request_id']),limit['wall_seconds'])
            continue
        if row['reason'] not in REJECTED:
            continue
        checkpoint = read(receipt.parent / 'original.json')
        pos = row['entry_position']
        entry = checkpoint['entries'][pos]
        if (checkpoint['identity']['run_id'] != run['run_id'] or entry['kind'] != 'role'
                or entry['request_hash'] != row['request_hash'] or pos != len(checkpoint['entries'])-1):
            raise ValueError('Unbound rejected role response in timing evidence')
        rid = entry.get('metadata', {}).get('last_request_id')
        key = ('request',rid) if rid else ('entry',pos,entry['execution_segment'],entry['started_at'])
        add(key, entry['elapsed_seconds'])
    for issue in run.get('continuation', {}).get('interruptions', []):
        op = issue.get('operation', {})
        if issue.get('reason_code') == 'registration_readback_pending' or not op.get('role'):
            continue
        rid = issue.get('request_id')
        key = ('request',rid) if rid else ('interruption',issue['number'])
        add(key, op['elapsed_end_seconds']-op['elapsed_start_seconds'])
    return sum(durations)
