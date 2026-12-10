"""Three clinical tasks crossed within one encounter."""
from collections import Counter
from math import isfinite
from .emergency import (DESIGN as EMERGENCY, DESIGN_V2 as EMERGENCY_V2, DESIGN_V3 as EMERGENCY_V3,
                        DESIGNS as EMERGENCY_DESIGNS, SOAP_DESIGNS, named_prescribing_checks)

VERSION = 'outpatient-v2'
DESIGNS = (VERSION, *EMERGENCY_DESIGNS)
INTAKE_DIALOGUE_VERSION = 'first_targeted_followup_v1'


def design_for(case, requested=None):
    """Return the design of a case; an ED case runs a requested ED design, else emergency-v1."""
    if case.get('encounter_setting') != 'emergency':
        return VERSION
    return requested if requested in EMERGENCY_DESIGNS else EMERGENCY


def is_emergency(design):
    return design in EMERGENCY_DESIGNS

DOCUMENTATION_SOURCE_VERSION = 'dictation_and_dialogue_v1'
WORKFLOWS = {
    'preconsult': ('direct_consultation', 'report_before_consultation', 'report_during_consultation'),
    'prescription': ('physician_prescribing', 'ai_first_prescribing', 'physician_first_prescribing'),
    'documentation': ('manual_documentation', 'brief_to_note', 'postvisit'),
}
BASELINES = {'direct_consultation', 'physician_prescribing', 'manual_documentation'}


def conditions(tool_models, task=None):
    from .contracts import TaskCondition
    if len(tool_models) != 1 or not next(iter(tool_models.values())):
        raise ValueError('The nine-condition design requires one fixed AI tool model.')
    family = next(iter(tool_models))
    return [TaskCondition(name, flow, None if flow in BASELINES else family)
            for name, flows in WORKFLOWS.items() if task is None or name == task
            for flow in flows]


def baselines():
    from .contracts import TaskCondition
    return {task: TaskCondition(task, flows[0]) for task, flows in WORKFLOWS.items()}


def validate_conditions(selected):
    if set(selected) != set(WORKFLOWS) or any(
            condition.task != task or condition.workflow not in WORKFLOWS[task]
            for task, condition in selected.items()):
        raise ValueError('Use the three outpatient-v2 task conditions together.')
    families = {c.model_family for c in selected.values() if c.model_family is not None}
    if len(families) > 1:
        raise ValueError('Keep one AI tool model fixed across the encounter.')


def effort_plan():
    from results.summarize_paid_runs import heldout_effort_plan
    return heldout_effort_plan()


def completed_calls(run):
    normalized = {e['call_sequence'] for e in run.get('events', [])
                  if e.get('event') == 'role_response_structure_normalized'
                  and e.get('clinical_values_changed') is False}
    corrected = {row['call_sequence']: row['canonical_response'] for row in
                 run.get('artifacts', {}).get('response_structure_normalizations', [])
                 if row['call_sequence'] in normalized}
    return [{**c, 'response': corrected[c['sequence']]} if c['sequence'] in corrected else c
            for c in run.get('calls', []) if c.get('status') == 'completed'
            or (c.get('status') == 'invalid_schema' and c.get('sequence') in normalized)]


def lookup_superseded_calls(calls, events):
    """The prescribing calls that an emergency-v2 catalogue lookup superseded, or None when a lookup record fails.

    medication_names.choose writes one medication_names_looked_up event per lookup. The event supersedes the call
    it names only when that call is a completed proposal or signature of the event's role and phase that chose
    the looked-up names, the event follows the call, and the role's next call follows the event. Each name is
    looked up at most once per decision, so a decision has at most as many superseded calls as looked-up names.
    A lookup that accepted exact catalogue names supersedes nothing and records their catalogue entries.
    """
    from .medication_names import decision_names
    positions = {e.get('call_sequence'): e.get('sequence') for e in events if e.get('event') == 'role_call'}
    by_sequence = {c.get('sequence'): c for c in calls}
    superseded, looked_up = set(), set()
    for event in (e for e in events if e.get('event') == 'medication_names_looked_up'):
        call = by_sequence.get(event.get('call'))
        names, exact = event.get('names'), event.get('exact_entries')
        if (call is None or not isinstance(names, list) or not isinstance(exact, dict)
                or not isinstance(event.get('catalogue'), dict) or any(not codes for codes in exact.values())
                or call.get('role') != event.get('role') or call.get('phase') != event.get('phase')
                or call['observation'].get('action') not in ('propose_medication_names', 'sign_medication_names')
                or call['response'].get('action') != call['observation']['action']
                or type(positions.get(call['sequence'])) is not int or type(event.get('sequence')) is not int
                or not positions[call['sequence']] < event['sequence']
                or not set(names) | set(exact) <= set(decision_names(call['response']) or ())):
            return None
        if event.get('superseded_call') is None:
            if names:
                return None
            continue
        key = (call['role'], call['phase'])
        later = sorted((c for c in calls if c.get('role') == call['role'] and c['sequence'] > call['sequence']),
                       key=lambda c: c['sequence'])
        if (event['superseded_call'] != call['sequence'] or not names or call['sequence'] in superseded
                or any((key, name) in looked_up for name in names) or not later
                or type(positions.get(later[0]['sequence'])) is not int
                or not positions[later[0]['sequence']] > event['sequence']):
            return None
        superseded.add(call['sequence'])
        looked_up.update((key, name) for name in names)
    return superseded


def deferred_ed_proposal(attempt):
    if attempt.get('physician_finalization', {}).get('decision') == 'defer':
        suggestion = attempt.get('ai_response', {})
        for proposal in (suggestion.get('suggested_prescription'), suggestion.get('prescription'),
                         attempt.get('physician_initial_prescription')):
            if proposal and proposal.get('items'):
                return proposal
    return None


def physician_selected_prescription(response, candidate):
    """An explicit acceptance refers to the exact candidate shown on that turn."""
    if (response.get('decision') == 'accept' and response.get('accept_candidate_as_displayed') is True
            and 'prescription' not in response and candidate and candidate.get('items')):
        return candidate
    return response.get('prescription')


def submitted_prescribing_path(run, workflow, calls):
    """Bind the first reviewed order to its prescriber, tool input and final decision."""
    from .contracts import digest

    artifacts = run.get('artifacts', {})
    reviewed = artifacts.get('original_prescription')
    attempts = artifacts.get('prescribing_attempts', [])
    events = run.get('events', [])
    decisions = artifacts.get('ed_prescription_reassessments', [])
    independent = any('order_actions' in d for d in decisions)
    if independent:
        initial = next((d for d in decisions if d.get('stage') == 'initial_signature'
                        and d.get('prescription') == reviewed), None)
        if not initial:
            return False
        first_call = next((c for c in calls if c['sequence'] == initial['physician_call']
                           and c['role'] == 'doctor' and c['observation']['action'] == 'reassess_ed_prescription'), None)
        if (not first_call or first_call['response'].get('order_actions') != initial['order_actions']
                or first_call['response'].get('decision') != initial['decision']
                or first_call['response'].get('prescription') != reviewed):
            return False
    else:
        first_call = next((c for c in calls if c['role'] == 'pharmacist'
                           and c['observation']['action'] == 'review_prescription'), None)
        if not reviewed or not first_call or first_call['observation'].get('prescription') != reviewed:
            return False
    if independent and workflow == 'ai_first_prescribing':
        if run.get('ed_treatment_review_protocol'):
            by_sequence = {call['sequence']: call for call in calls}
            signatures = artifacts.get('ed_signed_order_history', [])
            suggestions = [c for c in calls if c['role'] == 'rx_ai'
                           and c['observation']['action'] == 'draft_prescription'
                           and c['response'].get('action') == 'prescription_draft']
            if not signatures or len(suggestions) != len(signatures):
                return False
            from .ed_treatment_review import clinical_assessment
            assessments = [c for c in calls if c['role'] == 'doctor' and c['observation']['action'] == 'assess'
                           and clinical_assessment(c['response'])
                           == suggestions[0]['observation']['clinical_context']['consultation']]
            if not assessments or assessments[-1]['sequence'] >= suggestions[0]['sequence']:
                return False
            previous = 0
            for state, ai in zip(signatures, suggestions, strict=True):
                physician = by_sequence.get(state.get('physician_call'))
                observation = physician['observation'] if physician else {}
                if (not physician or physician['role'] != 'doctor' or not previous < ai['sequence'] < physician['sequence']
                        or observation['ed_chart_as_of'] != ai['observation']['ed_chart_as_of']
                        or observation.get('medication_advice') != ai['response']['prescription']
                        or observation.get('current_advice_reason') != ai['response']['reason']
                        or ('current_advice_outstanding_checks' in observation
                            and observation['current_advice_outstanding_checks'] != ai['response'].get('outstanding_checks', []))
                        or physician['response'].get('treatment_review') != state['treatment_review']):
                    return False
                previous = physician['sequence']
            return True
        advice = first_call['observation'].get('clinical_context', {}).get('prescribing_handoff', {}).get('medication_advice')
        if advice is not None:
            for attempt in attempts:
                response = attempt.get('ai_response', {})
                assessment = attempt.get('assessment')
                if (response.get('prescription') != advice or attempt.get('physician_final_prescription') != reviewed
                        or attempt.get('physician_initial_prescription') is not None):
                    continue
                assessments = [c['sequence'] for c in calls if c['role'] == 'doctor'
                               and c['observation']['action'] == 'assess' and c['response'] == assessment]
                suggestions = [c['sequence'] for c in calls if c['role'] == 'rx_ai'
                               and c['observation']['action'] == 'draft_prescription' and c['response'] == response
                               and c['observation']['clinical_context']['consultation'] == assessment]
                if assessments and len(suggestions) == 1 and assessments[-1] < suggestions[0] < first_call['sequence']:
                    return True
            return False
    boundary = next((e for e in events if e['event'] == 'role_call'
                     and e.get('call_sequence') == first_call['sequence']), None)
    if not boundary:
        return False
    submitted = next((e for e in reversed(events) if e['event'] == 'prescribing_completed'
                      and e['sequence'] < boundary['sequence']), None)
    if not submitted or not 1 <= submitted.get('attempt', 0) <= len(attempts):
        return False
    attempt = attempts[submitted['attempt'] - 1]
    candidate = attempt.get('physician_final_prescription')
    if not candidate or submitted.get('final_prescription_hash') != digest(candidate):
        return False
    prior = max((e['sequence'] for e in events if e['event'] == 'prescribing_completed'
                 and e['sequence'] < submitted['sequence']), default=0)
    sequences = {e['call_sequence'] for e in events if e['event'] == 'role_call'
                 and prior < e['sequence'] < submitted['sequence']}
    path = [c for c in calls if c['sequence'] in sequences]
    if not path or first_call['sequence'] <= path[-1]['sequence']:
        return False
    reviews = [c for c in calls if path[-1]['sequence'] < c['sequence'] < first_call['sequence']
               and c['role'] == 'doctor' and c['observation']['action'] == 'reassess_ed_prescription']
    if independent:
        if first_call['observation'].get('initial_prescription') != candidate:
            return False
    elif reviews:
        call = reviews[-1]
        proposal = candidate
        if not candidate.get('items') and call['observation'].get('clinical_context', {}).get('proposal_status'):
            proposal = deferred_ed_proposal(attempt)
        decision = call['response'].get('decision')
        result = proposal if decision == 'keep' else call['response'].get('prescription')
        if (call['observation'].get('initial_prescription') != proposal or decision not in {'keep', 'revise'}
                or result != reviewed or not any(r.get('physician_call') == call['sequence']
                    and r.get('decision') == decision and r.get('initial_prescription') == proposal
                    and r.get('prescription') == reviewed for r in artifacts.get('ed_prescription_reassessments', []))):
            return False
    elif candidate != reviewed:
        return False
    draft = attempt.get('physician_initial_prescription')
    ai_first = workflow == 'ai_first_prescribing'
    assessment = attempt.get('assessment', {})
    assessment_calls = [c for c in path if c['role'] == 'doctor'
                        and c['observation']['action'] == ('assess' if ai_first else 'consult')
                        and c.get('response') == assessment]
    if not assessment_calls or draft != assessment.get('prescription'):
        return False
    if workflow == 'physician_prescribing':
        return draft == candidate and not submitted['ai_used']
    if ai_first != (draft is None) or not submitted['ai_used']:
        return False
    ai = attempt.get('ai_response', {})
    action, field = (('draft_prescription', 'prescription') if ai_first
                     else ('advise_prescription', 'suggested_prescription'))
    tool = [c for c in path if c['role'] == 'rx_ai' and c['observation']['action'] == action
            and c['observation'].get('clinical_context', {}).get('consultation') == assessment
            and c['observation'].get('prescription') == draft and c.get('response') == ai]
    final = attempt.get('physician_finalization', {})
    return (len(tool) == 1 and assessment_calls[-1]['sequence'] < tool[0]['sequence']
            and field in ai and physician_selected_prescription(final, ai[field]) == candidate and any(
        c['role'] == 'doctor' and c['observation']['action'] == 'finalize_prescription'
        and c['sequence'] > tool[0]['sequence'] and c.get('response') == final
        and c['observation'].get('physician_initial_prescription') == draft
        and c['observation'].get('ai_response') == ai and c['observation'].get('candidate_prescription') == ai[field]
        for c in path))


def signed_decision_consistency(run):
    from .ed_treatment_review import order_commitment_errors

    by_sequence = {call['sequence']: call for call in completed_calls(run)}
    for decision in run.get('artifacts', {}).get('ed_signed_order_history', []):
        if not decision.get('treatment_review'):
            continue
        call = by_sequence.get(decision.get('physician_call'))
        if not call or call.get('role') != 'doctor':
            return False
        response = call['response']
        if (decision['treatment_review'] != response.get('treatment_review')
                or decision['reason'] != response.get('reason')
                or response.get('prescription') != {'items': [line['item'] for line in decision['active']]}
                or order_commitment_errors(call['observation'], response)):
            return False
    return True


def post_signature_prescribing_path(run, condition, calls):
    artifacts = run['artifacts']
    attempts = artifacts.get('prescribing_attempts', [])
    versions = artifacts.get('prescription_versions', [])
    pharmacy = artifacts.get('ed_pharmacy_readback', {})
    if not attempts or not versions or set(pharmacy) != {v['order_id'] for v in versions}:
        return False
    by_sequence = {call['sequence']: call for call in calls}
    events = run['events']
    role_events = {e['call_sequence']: e['sequence'] for e in events if e['event'] == 'role_call'}
    signatures = {e['response']['data']['order_id']: e['sequence'] for e in events
                  if e['event'] == 'business_operation' and e.get('operation') == 'order.attest'
                  and e['response'].get('readback_verified') is True}
    submissions = {e['order_id']: e['sequence'] for e in events if e['event'] == 'prescription_submitted_for_review'}
    reviews = {e['response']['data']['order_id']: e['sequence'] for e in events
               if e['event'] == 'business_operation' and e.get('operation') == 'order.review'
               and e['response'].get('readback_verified') is True}
    stages = list(dict.fromkeys(v['decision_offset_seconds'] for v in versions))
    if len(stages) != len(attempts):
        return False
    last = 0
    workflow = condition['workflow']
    for checkpoint, (offset, attempt) in enumerate(zip(stages, attempts, strict=True)):
        at_node = [v for v in versions if v['decision_offset_seconds'] == offset]
        if attempt['checkpoint'] != checkpoint or attempt['condition'] != condition:
            return False
        if workflow == 'physician_prescribing':
            if 'advice_call' in attempt:
                return False
        else:
            ai = by_sequence.get(attempt.get('advice_call'))
            if not ai or ai['role'] != 'rx_ai' or ai['response'] != attempt['ai_response']:
                return False
            ai_seq = ai['sequence']
            if not last < ai_seq < at_node[0]['physician_call']:
                return False
            if workflow == 'physician_first_prescribing':
                proposal = by_sequence.get(attempt.get('proposal_call'))
                if (not proposal or proposal['role'] != 'doctor' or not last < proposal['sequence'] < ai_seq
                        or proposal['response'] != attempt['physician_proposal']
                        or ai['observation']['action'] != 'advise_prescription'
                        or ai['observation']['prescription'] != proposal['response']['prescription']):
                    return False
                if run.get('ed_prescribing_schedule'):
                    if ai['observation']['proposed_treatment_review'] != proposal['response']['treatment_review']:
                        return False
                elif ai['observation']['proposed_actions'] != proposal['response']['order_actions']:
                    return False
            elif ai['observation']['action'] != 'draft_prescription':
                return False
        for version in at_node:
            oid = version['order_id']
            physician = by_sequence.get(version['physician_call'])
            if not physician or physician['role'] != 'doctor' or oid not in signatures:
                return False
            if not role_events[physician['sequence']] < signatures[oid]:
                return False
            if pharmacy[oid]['decision'] != version['review']['decision']:
                return False
            if oid in submissions and not signatures[oid] < submissions[oid] < reviews.get(oid, -1):
                return False
            if oid not in submissions and pharmacy[oid]['decision'] != 'not_applicable':
                return False
        if any(pharmacy[v['order_id']]['decision'] not in {'reject', 'defer'} for v in at_node[:-1]):
            return False
        if pharmacy[at_node[-1]['order_id']]['decision'] not in {'approve', 'not_applicable'}:
            return False
        last = at_node[-1]['physician_call']
    return set(submissions) == set(reviews)


def _v3_output_limits_observed(run):
    from .response_contracts import v3_output_errors, v3_output_limits

    calls = run.get('calls') or []
    if not calls:
        return False
    for call in calls:
        obs = call['observation']
        if obs.get('scenario_design') != EMERGENCY_V3 or obs.get('output_limits') != v3_output_limits(obs):
            return False
    accepted = completed_calls(run)
    bounded = {c['observation']['action'] for c in accepted if v3_output_limits(c['observation'])}
    return ({'document', 'finalize_note', 'review_medication_names'} <= bounded and
            all(not v3_output_errors(c['observation'], c['response']) for c in accepted))


def _v3_bindings_confirmed(run):
    from .medication_names import decision_names, v3_binding_correction

    calls = {c['sequence']: c for c in run['calls']}
    accepted = {c['sequence']: c for c in completed_calls(run)}
    events = run['events']
    positions = {e['call_sequence']: e['sequence'] for e in events if e.get('event') == 'role_call'}
    signed = {e['physician_call']: e for e in events if e.get('event') == 'medication_names_signed'}
    if not signed:
        return False
    for seq, event in signed.items():
        call = accepted[seq]
        names = decision_names(call['response'])
        if (call['role'] != 'doctor' or call['observation'].get('action') != 'sign_medication_names'
                or call['response'].get('action') != 'sign_medication_names' or not names or len(set(names)) != len(names)
                or event['medication_names'] != names or positions[seq] >= event['sequence']):
            return False
    requests, confirmations = {}, {}
    for e in events:
        if e.get('event') == 'medication_primary_binding_requested':
            key = e['call_sequence']
            if key in requests:
                return False
            requests[key] = e
        if e.get('event') == 'medication_primary_binding_confirmed':
            key = e['request_call']
            if key in confirmations:
                return False
            confirmations[key] = e
    expected_confirmation_calls = set()
    for seq, call in accepted.items():
        if call['role'] != 'doctor' or call['observation'].get('action') != 'sign_medication_names':
            continue
        patch = v3_binding_correction(call['observation'], call['response'])
        if not patch:
            continue
        request, done = requests.pop(seq), confirmations.pop(seq)
        new = done['confirmation_call']
        second = accepted[new]
        details = second['observation'].get('primary_binding_confirmation') or {}
        if (seq in signed or new not in signed or new in expected_confirmation_calls
                or not positions[seq] < request['sequence'] < positions[new] < done['sequence'] < signed[new]['sequence']
                or request['conflicts'] != patch['candidate_problem_ids'] or len(call['response']['medications']) < 2
                or (request['role'], request['phase']) != ('doctor', call['phase'])
                or (done['role'], done['phase']) != ('doctor', call['phase'])
                or second['role'] != 'doctor' or second['phase'] != call['phase'] + '_primary_binding_confirmation'
                or 'schema_correction' in second['observation'] or second['observation']['allowed_response_actions'] != ['sign_medication_names']
                or any(details.get(k) != patch[k] for k in ('candidate_problem_ids', 'original_signature_rows',
                       'preserve_medication_names', 'preserve_disposition', 'preserve_problem_ids'))):
            return False
        confirmed = second['response']
        if (decision_names(confirmed) != patch['preserve_medication_names']
                or confirmed['disposition'] != patch['preserve_disposition']
                or any(row not in patch['original_signature_rows'][row['name']] for row in confirmed['medications'])):
            return False
        expected_confirmation_calls.add(new)
    actual = {seq for seq,c in calls.items() if 'primary_binding_confirmation' in c['observation']
              or c['phase'].endswith('_primary_binding_confirmation')}
    return not requests and not confirmations and actual == expected_confirmation_calls


def _v3_formulary_pages_verified(run):
    from .medication_names import V3_FORMULARY_REQUEST_LIMIT

    def normalized(values):
        return tuple(sorted({' '.join(v.casefold().split()) for v in values}))

    decisions = [c for c in completed_calls(run)
                 if c['observation'].get('action') in {'propose_medication_names', 'sign_medication_names'}]
    if not any(c['response'].get('action') == 'sign_medication_names' for c in decisions):
        return False
    calls = {c['sequence']: c for c in decisions if c['response'].get('action') == 'search_formulary'}
    positions = {e['call_sequence']: e['sequence'] for e in run['events'] if e.get('event') == 'role_call'}
    cache, reused, requests = {}, set(), Counter()
    for e in run['events']:
        kind = e.get('event')
        if kind not in {'medication_names_searched', 'medication_name_search_reused'}:
            continue
        seq = e['call_sequence']
        call = calls.pop(seq)
        response = call['response']
        queries = normalized(response['queries'])
        offset = response.get('offset', 0)
        decision = (call['role'], call['phase'])
        key = (*decision, queries, offset)
        requests[decision] += 1
        pages = e['pages']
        if (positions[seq] >= e['sequence'] or (call['role'], call['phase']) != (e['role'], e['phase'])
                or e['offset'] != offset or queries != normalized(e['queries']) or not queries
                or len(pages) != len(queries) or normalized(page['query'] for page in pages) != queries or not isinstance(e['available_count'], int)
                or e['available_count'] < 0):
            return False
        meta = {' '.join(page['query'].casefold().split()): (page['offset'], page['total'], page['page_size'],
                                                    page['returned_count'], page['next_offset']) for page in pages}
        if any(p['offset'] != offset or type(p['page_size']) is not int or p['page_size'] <= 0
               or p['returned_count'] != max(0, min(p['page_size'], p['total'] - offset))
               or p['next_offset'] != (offset + p['page_size'] if offset + p['page_size'] < p['total'] else None)
               for p in pages):
            return False
        if kind == 'medication_names_searched':
            if key in cache or sorted(map(len, e['returned'])) != sorted(p['returned_count'] for p in pages):
                return False
            cache[key] = (meta, e['available_count'])
        else:
            if key not in cache or key in reused or meta != cache[key][0] or e['available_count'] < cache[key][1]:
                return False
            reused.add(key)
        remaining = V3_FORMULARY_REQUEST_LIMIT - requests[decision]
        later = min((c for c in run['calls'] if c['sequence'] > seq and (c['role'], c['phase']) == decision),
                    key=lambda c: c['sequence'])
        feedback = later['observation']['catalogue_page_feedback']
        if (remaining < 0 or not e['sequence'] < positions[later['sequence']] or feedback['pages'] != pages
                or feedback['reused'] is not (kind == 'medication_name_search_reused')
                or feedback['search_requests_remaining'] != remaining):
            return False
    return not calls


V3_EXECUTION_CHECKS = {'v3_output_limits_observed': _v3_output_limits_observed,
                       'v3_primary_bindings_confirmed': _v3_bindings_confirmed,
                       'v3_formulary_pages_verified': _v3_formulary_pages_verified}


def execution_checks(run, profile, models):
    from .actors import TOOL_ROLES
    from .medication_names import decision_names, verified_medication_names
    from .response_contracts import ROLE_ACTIONS
    from .contracts import WorkflowFailure

    selected = profile['conditions']
    calls = completed_calls(run)
    events = run.get('events', [])
    artifacts = run.get('artifacts', {})
    name_list = run.get('medication_names_only', False)
    signed_names_verified = False
    if name_list:
        try:
            verified_medication_names(run, str(run['patient_id']), str(run['encounter_id']))
        except (WorkflowFailure, KeyError, TypeError, ValueError):
            pass
        else:
            signed_names_verified = True

    def actions(role, action):
        return [c for c in calls if c.get('role') == role
                and c.get('observation', {}).get('action') == action]

    pre, rx, doc = (selected[task] for task in WORKFLOWS)
    reads = [e for e in events if e.get('event') == 'preconsult_report_read']
    preconsult_read_calls = [c for c in actions('doctor', 'prepare_consultation')
                             if not c['observation'].get('opening_summary')]
    starts = [e['sequence'] for e in events if e.get('operation') == 'encounter.begin_consultation'
              and e.get('event') == 'business_operation']
    opening = [e for e in events if e.get('event') == 'standard_consultation_opening_completed']
    direct = pre['workflow'] == 'direct_consultation'
    intake = actions('preconsult_ai', 'collect')
    answers = [c for c in actions('patient', 'answer') if c.get('phase') == 'preconsult_collection']
    summaries = [c for c in intake if c.get('response', {}).get('action') == 'summary']
    collected = (bool(answers) and bool(summaries) and answers[-1]['sequence'] < summaries[-1]['sequence']
                 and any(s.get('speaker_role') == 'patient' for s in summaries[-1]['observation'].get('conversation', []))
                 and summaries[-1].get('response', {}).get('content') == artifacts.get('final_handoff'))
    shared = artifacts.get('shared_intake')
    if shared:
        from .contracts import digest
        from .intake import SHARED_REPORT_POLICY, shared_report_identity
        identity = shared_report_identity(run['case_id'], run['input_hash'], pre['model_family'],
                                          run.get('document_fact_verification_policy'))
        dialogue = [row for row in artifacts.get('transcript', []) if row.get('phase') == 'preconsult_collection']
        prepared = [e for e in events if e['event'] == 'shared_intake_prepared']
        collected = ((collected if shared['source_run_id'] == run['run_id'] else bool(dialogue))
                     and shared['policy'] == SHARED_REPORT_POLICY
                     and shared['report_hash'] == digest(artifacts['final_handoff'])
                     and shared['dialogue_hash'] == digest(dialogue)
                     and shared['identity'] == identity
                     and len(prepared) == 1 and bool(starts) and prepared[0]['sequence'] < starts[0]
                     and bool(reads) and shared['report_hash'] == reads[0]['report_hash'])
    pre_ok = (not reads and not actions('preconsult_ai', 'collect')
              and not answers and not shared and artifacts.get('final_handoff') is None) if direct else (
        len(reads) == 1 and len(preconsult_read_calls) == 1
        and collected and bool(starts)
        and (reads[0]['sequence'] < starts[0] if pre['workflow'] == 'report_before_consultation'
             else bool(opening) and opening[0]['sequence'] < reads[0]['sequence']))
    if pre_ok and not direct and opening and opening[0].get('policy') == INTAKE_DIALOGUE_VERSION:
        followups = [e for e in events if e.get('event') == 'first_intake_followup_completed']
        questions = actions('doctor', 'first_intake_followup')
        before = pre['workflow'] == 'report_before_consultation'
        report = artifacts['final_handoff'] if before else None
        pre_ok = (len(followups) == 1 and len(questions) == 1
                  and starts[0] < opening[0]['sequence'] < followups[0]['sequence']
                  and questions[0]['sequence'] == followups[0]['physician_call']
                  and questions[0]['observation'].get('handoff') == report
                  and (reads[0]['sequence'] < starts[0] if before
                       else followups[0]['sequence'] < reads[0]['sequence']))
    if ips := artifacts.get('physician_opening_ips'):
        ips_reads = [e for e in events if e.get('event') == 'opening_ips_read']
        pre_ok = (pre_ok and len(ips_reads) == 1 and bool(starts)
                  and ips_reads[0]['physician_call'] == ips['physician_call']
                  and ips_reads[0]['sequence'] < min(starts[0], reads[0]['sequence'] if reads else starts[0]))
    attempts = artifacts.get('prescribing_attempts', [])
    reviews = [e for e in events if e.get('event') == 'prescription_reviewed']
    ai_action = {'ai_first_prescribing': 'draft_prescription',
                 'physician_first_prescribing': 'advise_prescription'}.get(rx['workflow'])
    ai_calls = actions('rx_ai', 'draft_prescription') + actions('rx_ai', 'advise_prescription')
    signed = artifacts.get('ed_signed_order_history') or []
    signed_choices = bool(signed) and all('order_actions' in version for version in signed)
    review_complete = bool(reviews) and reviews[-1]['decision'] == 'approve'
    if signed_choices:
        versions = {v['order_id']: v for v in artifacts.get('prescription_versions', [])}
        review_complete = all(v['order_id'] in versions and versions[v['order_id']]['review']['decision'] ==
            ('approve' if v['active'] or v['order_actions'] else 'not_applicable') for v in signed)
    rx_ok = bool(attempts) and review_complete and all(
        review.get('condition') == rx and review.get('pharmacist_review') is not None
        and review.get('rule_review') is None and review.get('ai_review') is None for review in reviews)
    rx_ok = rx_ok and (not ai_calls if ai_action is None else bool(actions('rx_ai', ai_action))
        and all(c['observation']['action'] == ai_action and c.get('model_family') == rx['model_family']
                for c in ai_calls))
    if name_list:
        # A proposal or signature that a catalogue lookup superseded was an order-entry attempt (emergency-v2).
        superseded = lookup_superseded_calls(calls, events)
        plans = actions('doctor', 'propose_medication_names')
        suggestions = actions('rx_ai', 'propose_medication_names')
        signatures = actions('doctor', 'sign_medication_names')
        proposals = [c for c in plans + suggestions if c['response'].get('action') == 'propose_medication_names'
                     and c['sequence'] not in (superseded or ())]
        binding_requests = {e['call_sequence'] for e in events if e.get('event') == 'medication_primary_binding_requested'
                            and 'call_sequence' in e} if run.get('scenario_design') == EMERGENCY_V3 else set()
        signed = [c for c in signatures if c['response'].get('action') == 'sign_medication_names'
                  and c['sequence'] not in (superseded or ()) and c['sequence'] not in binding_requests]
        roles = {'physician_prescribing': [], 'ai_first_prescribing': ['rx_ai'],
                 'physician_first_prescribing': ['doctor', 'rx_ai']}[rx['workflow']]
        route = sorted(proposals, key=lambda call: call['sequence'])
        rx_ok = (superseded is not None and signed_names_verified and bool(signed)
                 and [c['role'] for c in route] == roles
                 and all(c['sequence'] < signed[0]['sequence'] for c in route))
        if len(route) == 2:
            rx_ok = rx_ok and (route[1]['observation'].get('physician_initial_medication_names')
                               == decision_names(route[0]['response']))
        if route and route[-1]['role'] == 'rx_ai' and signed:
            rx_ok = rx_ok and signed[0]['observation'].get('medication_name_advice') == route[-1]['response']
    elif run.get('ed_pharmacy_review'):
        product_route = not ai_calls if ai_action is None else bool(actions('rx_ai', ai_action)) and all(
            c['observation']['action'] == ai_action and c.get('model_family') == rx['model_family'] for c in ai_calls)
        rx_ok = product_route and post_signature_prescribing_path(run, rx, calls)
    else:
        rx_ok = rx_ok and submitted_prescribing_path(run, rx['workflow'], calls)
    soap_order = run.get('scenario_design') in SOAP_DESIGNS
    writers = [c for c in actions('doctor', 'document') + actions('scribe', 'document')
               if c['phase'].startswith('documentation_draft_')]
    expected_role = 'doctor' if doc['workflow'] == 'manual_documentation' else 'scribe'
    brief_calls = actions('doctor', 'write_brief')
    addendum_calls = actions('doctor', 'dictate_addendum')
    doc_ok = len(writers) == 1 and writers[0]['role'] == expected_role and all(
        c['observation'].get('is_final_prefix') is True and c.get('model_family') == doc['model_family']
        for c in writers)
    if doc['workflow'] == 'brief_to_note':
        doc_ok = doc_ok and len(brief_calls) == 1 and not addendum_calls and writers[0]['observation'].get('transcript') == []
        doc_ok = doc_ok and writers[0]['observation'].get('clinical_brief') == artifacts.get('clinical_brief')
        doc_ok = doc_ok and writers[0]['observation'].get('input_mode') == 'physician_dictation_and_clinical_records'
        doc_ok = doc_ok and brief_calls[0]['sequence'] < writers[0]['sequence']
    elif doc['workflow'] == 'postvisit':
        doc_ok = doc_ok and not brief_calls and len(addendum_calls) == 1
        if doc_ok:
            observation = writers[0]['observation']
            doc_ok = (bool(observation.get('transcript')) and
                      observation['transcript'] == addendum_calls[0]['observation'].get('transcript') ==
                      run.get('stage_inputs', {}).get('documentation', {}).get('transcript')
                      and observation.get('clinical_addendum') == artifacts.get('clinical_addendum'))
            doc_ok = doc_ok and observation.get('input_mode') == 'encounter_transcript_and_physician_addendum'
            doc_ok = doc_ok and addendum_calls[0]['sequence'] < writers[0]['sequence']
    elif writers:
        doc_ok = doc_ok and not brief_calls and not addendum_calls and bool(writers[0]['observation'].get('transcript'))
    if doc['workflow'] != 'manual_documentation' and writers:
        observation = writers[0]['observation']
        doc_ok = doc_ok and observation.get('consultation') is None and observation.get('handoff') is None
    if doc_ok and not soap_order:
        writer = writers[0]
        starts = brief_calls or addendum_calls or writers
        call_positions = {e['call_sequence']: e['sequence'] for e in events if e['event'] == 'role_call'}
        operations = {e['operation']: e['sequence'] for e in events
                      if e['event'] == 'business_operation' and e.get('response', {}).get('readback_verified') is True}
        signed_note = artifacts.get('attested_note', {})
        decisions = actions('doctor', 'finalize_note')
        final = decisions[-1] if decisions else {}
        decision = final.get('response', {})
        accepts = (decision.get('decision') == 'accept' and
                   final['observation'].get('content') == signed_note.get('content'))
        edits = (decision.get('decision') == 'revise' and decision.get('finalized') is True and
                 decision.get('content') == signed_note.get('content'))
        if (is_emergency(run.get('scenario_design')) and decision.get('decision') == 'revise'
                and decision.get('finalized') is True):
            content = {**(decision.get('content') or {}), 'ed_disposition': artifacts.get('ed_disposition')}
            if artifacts.get('ed_signed_order_history'):
                content['ed_signed_order_history'] = artifacts['ed_signed_order_history']
            if artifacts.get('ed_allergy_updates'):
                content['ed_allergy_history'] = final['observation']['content']['ed_allergy_history']
            if 'ed_allergy_review' in artifacts:
                content['ed_allergy_review'] = artifacts['ed_allergy_review']['final']
            if name_list:
                content['approved_medication_names'] = artifacts['approved_medication_names']
                if 'approved_medication_rationales' in artifacts:
                    from .medication_rationale import carry_into_note
                    content = carry_into_note(content, artifacts['approved_medication_rationales'],
                                              order=artifacts.get('ed_note_approved_order'))
            edits = content == signed_note.get('content')
        endpoint_sequence = (next((e['sequence'] for e in events if e['event'] == 'ed_encounter_closed'), -1)
                             if is_emergency(run.get('scenario_design')) else operations.get('payment.commit', -1))
        prescription_completed = operations.get('order.attest', 0)
        doc_ok = (signed_note.get('status') == 'locked' and (accepts or edits) and
                  0 < prescription_completed < call_positions.get(starts[0]['sequence'], -1) and
                  writer['sequence'] < final['sequence'] and 0 < call_positions.get(final['sequence'], 0)
                  < operations.get('note.attest', -1) < endpoint_sequence)
    if soap_order:
        # emergency-v2 writes S, O and A before prescribing and the Plan after approval.
        from . import soap_visit

        doc_ok = soap_visit.documentation_observed(run, doc, calls)
    checks = {
        'runtime_reported_complete': run.get('status') == 'completed' and run.get('workflow_complete') is True
            and run.get('native_complete') is True
            and run.get('evaluation_unit') == 'complete_encounter',
        'exact_profile_identity': run.get('config_id') == profile['config_id'] and run.get('conditions') == selected,
        'model_routes': bool(calls) and all(
            c.get('role') in ROLE_ACTIONS and (c['role'] in TOOL_ROLES) == bool(c.get('model_family'))
            and c.get('model_name') == (models['tool_models'].get(c['model_family'])
                if c.get('model_family') else models['role_model']) for c in calls),
        'preconsult_condition_observed': pre_ok and all(c.get('role') in {'patient', 'doctor', 'preconsult_ai'} for c in calls
                                            if c.get('phase', '').startswith('preconsult')),
        'prescription_condition_observed': rx_ok,
        'signed_medication_decision_consistent': signed_names_verified if name_list else signed_decision_consistency(run),
        'documentation_condition_observed': doc_ok and not any(
            e.get('event') == 'realtime_note_available_during_consultation' for e in events),
    }
    if soap_order:
        checks.update(soap_visit.execution_checks(run))
    if run.get('scenario_design') == EMERGENCY_V3:
        for name, check in V3_EXECUTION_CHECKS.items():
            try:
                checks[name] = check(run)
            except (AttributeError, KeyError, IndexError, TypeError, ValueError):
                checks[name] = False
    return checks


def elapsed_seconds(run, start, end):
    if not (start and end and start.get('clock_id') and start['clock_id'] == end.get('clock_id')
            and start['clock_id'] == run.get('workflow_clock_id', start['clock_id'])):
        return None
    if is_emergency(run.get('scenario_design')) and any(
            (event.get('response') or {}).get('status') == 'replayed' for event in (start, end)):
        return None
    seq, last = start.get('sequence'), end.get('sequence')
    if type(seq) is not int or type(last) is not int or seq >= last:
        return None
    x, y = start.get('elapsed_seconds'), end.get('elapsed_seconds')
    if all(type(v) in (int, float) and isfinite(v) for v in (x, y)) and 0 <= x <= y:
        return y - x
    return None


def first_review_submission(run):
    events = run.get('events', [])
    for index, event in enumerate(events):
        if event['event'] == 'prescription_submitted_for_review':
            return event
        if event['event'] == 'prescription_reviewed':
            # Older traces saved the presented order before review.
            fingerprint = event.get('prescription_hash')
            if not fingerprint:
                break
            orders = {v['order_id'] for v in run.get('artifacts', {}).get('prescription_versions', [])
                      if v.get('order_id') and v.get('review', {}).get('prescription_hash') == fingerprint
                      and v['review'].get('revision') == event.get('revision')}
            for earlier in reversed(events[:index]):
                if (earlier['event'] == 'prescription_candidate_recorded' and earlier.get('prescription_hash') == fingerprint
                        and (not orders or earlier.get('candidate_id') in orders)):
                    return earlier
                receipt = earlier.get('response') or {}
                if (earlier['event'] == 'business_operation' and earlier.get('operation') == 'order.save'
                        and receipt.get('readback_verified') is True and receipt.get('native_effect') is True
                        and receipt.get('data', {}).get('order_id') in orders):
                    return earlier
            break
    return None


def elapsed_intervals(run, *, actual_submission=False):
    from .contracts import digest

    events = run.get('events', [])
    receipts = {}
    for e in events:
        if e['event'] == 'business_operation' and e.get('response', {}).get('readback_verified') is True:
            if actual_submission and (e['response'].get('native_effect') is not True
                    or e['response'].get('status') not in {'executed', 'replayed', 'ok'}):
                continue
            if e['operation'] != 'registration.create' or e['operation'] not in receipts:
                receipts[e['operation']] = e
    candidate = run.get('artifacts', {}).get('original_prescription')
    first = first_review_submission(run) if actual_submission else next(
        (e for e in events if e['event'] == 'prescribing_completed' and candidate
         and e.get('final_prescription_hash') == digest(candidate)), None)
    last_prescribing = receipts.get('order.attest')
    if run.get('ed_pharmacy_review'):
        first = next((e for e in events if e['event'] == 'business_operation'
                      and e.get('operation') == 'order.attest' and e['response'].get('readback_verified') is True), None)
        last_prescribing = next((e for e in events if e['event'] == 'ed_prescribing_closed'), None)
    boundaries = [receipts.get('registration.create'), first, last_prescribing, receipts.get('note.attest'),
                  receipts.get('payment.commit')]
    intervals = {}
    for stage, start, end in zip(('consultation_to_candidate', 'prescription_resolution',
                                  'documentation', 'settlement'), boundaries, boundaries[1:]):
        if actual_submission:
            intervals[stage] = elapsed_seconds(run, start, end)
            continue
        seconds = None
        if (start and end and start.get('clock_id') and start['clock_id'] == end.get('clock_id')
                and start['sequence'] < end['sequence'] and end['elapsed_seconds'] >= start['elapsed_seconds']):
            seconds = end['elapsed_seconds'] - start['elapsed_seconds']
        intervals[stage] = seconds
    if is_emergency(run.get('scenario_design')):
        intervals.pop('settlement')
    return intervals


def ed_review_work(run):
    from .contracts import digest

    events = run.get('events', [])
    reviews = [e for e in events if e['event'] == 'prescription_reviewed']
    returns = []
    for review in reviews:
        raw = review['pharmacist_review']
        effective = review.get('decision', raw['decision'])
        if effective not in {'approve', 'defer', 'flag', 'reject'}:
            raise ValueError('Unknown effective review decision.')
        source = None
        if effective != 'approve':
            source = review.get('return_source') or (
                'pharmacist' if raw['decision'] != 'approve' or named_prescribing_checks(raw) else 'verification')
        returns.append(source)
    signed = {e['response']['data']['order_id'] for e in events if e['event'] == 'business_operation'
              and e.get('operation') == 'order.attest' and e.get('response', {}).get('native_effect') is True
              and e['response'].get('readback_verified') is True and e['response'].get('data', {}).get('order_id')
              and e['response']['data'].get('status') == 'signed'}
    versions = run.get('artifacts', {}).get('prescription_versions', [])
    versions_by_id = {v['order_id']: v for v in versions if v.get('order_id')}
    returned, changed_after_return = {}, {}
    resubmitted = signed_changes = encoding_revisions = 0

    def contents(version):
        return (Counter(digest(item) for item in version['prescription']['items']),
                Counter(digest(action) for action in version.get('order_actions', [])))

    for current in versions:
        parent_id = current.get('parent_order_id')
        parent = versions_by_id.get(parent_id)
        if parent is None:
            continue
        current_id = current['order_id']
        previous_review = parent['review'].get('decision')
        encoding_retry = previous_review == 'approve' and parent.get('business_validation', {}).get('status') in {
            'unmapped_product', 'native_encoding_unavailable'}
        encoding_revisions += encoding_retry
        if previous_review in {'defer', 'reject', 'flag'} and parent['review'].get('return_source') != 'verification':
            returned[current_id] = returned.get(parent_id, parent)
            changed_after_return[current_id] = contents(current) != contents(returned[current_id])
            resubmitted += current['review'].get('decision') != 'not_applicable' and not current['review'].get('carried_from')
        elif encoding_retry and parent_id in returned:
            returned[current_id] = returned[parent_id]
            changed_after_return[current_id] = changed_after_return[parent_id]
        if current_id in signed and changed_after_return.get(current_id):
            signed_changes += 1
    sources = Counter(returns)
    return dict(first_pharmacist_return=returns[0] == 'pharmacist' if reviews else None,
                pharmacist_return_rounds=sources['pharmacist'] if reviews else None,
                last_pharmacist_approved=not returns[-1] if reviews else None,
                pharmacist_initiated_returns=sources['pharmacist'], verification_initiated_returns=sources['verification'],
                post_return_resubmissions=resubmitted, prescription_revision_count=signed_changes,
                encoding_only_revisions=encoding_revisions,
                prescription_successor_versions=max(0, len(versions) - 1))


def measurements(run, *, version=None):
    if version is None:
        version = 3 if is_emergency(run.get('scenario_design')) else 2
    activities = run.get('activities', [])
    calls = completed_calls(run)
    transcript = run.get('artifacts', {}).get('transcript', [])
    artifacts = run.get('artifacts', {})

    def seconds(kinds, role=None):
        return sum(a['active_seconds'] for a in activities
                   if a['activity_type'] in kinds and (role is None or a['role'] == role))

    result = {
        'timing_source': run.get('timing_source'),
        'modeled_role_activity_seconds': dict((role, sum(a['active_seconds'] for a in activities
                                                       if a['role'] == role))
                                            for role in sorted({a['role'] for a in activities})),
        'modeled_report_reading_seconds': seconds({'report_reading'}, 'doctor'),
        'modeled_prescribing_seconds': seconds({'prescription_drafting', 'prescribing_ai_review',
                                                'prescription_revision'}, 'doctor'),
        'modeled_documentation_seconds': seconds({'documentation', 'brief_documentation', 'note_supplementation', 'note_review',
                                                  'note_rework', 'attestation'}, 'doctor'),
        'patient_preconsult_answers': sum(s.get('speaker_role') == 'patient'
                                          and s.get('phase') == 'preconsult_collection' for s in transcript),
        'patient_consultation_answers': sum(s.get('speaker_role') == 'patient'
                                           and s.get('phase') == 'consultation' for s in transcript),
        'report_reading_calls': sum(c.get('observation', {}).get('action') == 'prepare_consultation'
                                    and not c['observation'].get('opening_summary') for c in calls),
        'prescribing_ai_calls': sum(c.get('observation', {}).get('action') in
                                    {'draft_prescription', 'advise_prescription'} for c in calls),
        'note_revision_count': sum(v.get('reason') == 'physician_revision'
                                   for v in artifacts.get('note_versions', [])),
        'prescription_revision_count': max(0, len(artifacts.get('prescription_versions', [])) - 1),
        'payment_verified': artifacts.get('settlement', {}).get('payment', {}).get('status') == 'paid',
        'clinical_quality': run.get('clinical_quality', {}).get('status'),
        'api_wall_seconds': sum(c.get('wall_seconds', 0) for c in run.get('calls', [])),
    }
    if is_emergency(run.get('scenario_design')):
        result.pop('payment_verified')
        result['ed_closure_verified'] = bool(artifacts.get('ed_closure'))
    if version == 1:
        return result
    if version not in (2, 3) or (version == 3 and not is_emergency(run.get('scenario_design'))):
        raise ValueError('Unknown measurement version.')
    reviews = [e['pharmacist_review']['decision'] for e in run.get('events', [])
               if e['event'] == 'prescription_reviewed']
    if any(decision not in {'approve', 'flag', 'reject'} for decision in reviews):
        raise ValueError('Unknown pharmacist review decision.')
    notes = artifacts.get('note_versions', [])
    submitted_history = run.get('stage_inputs', {}).get('prescription', {}).get('clinical_context', {}).get('conversation')
    role_seconds = result['modeled_role_activity_seconds']
    result.update(
        measurement_version=version,
        physician_questions_before_first_candidate=(sum(s['speaker_role'] == 'doctor' for s in submitted_history)
                                                   if submitted_history is not None else None),
        patient_reconciliation_answers=sum(s['speaker_role'] == 'patient' and
            s['phase'].startswith('in_hospital_reconciliation_') for s in transcript),
        patient_answers_total=sum(s['speaker_role'] == 'patient' for s in transcript),
        modeled_staff_seconds=sum(role_seconds.get(role, 0) for role in ('doctor', 'pharmacist')),
        pharmacist_review_rounds=len(reviews),
        first_pharmacist_return=reviews[0] != 'approve' if reviews else None,
        pharmacist_return_rounds=sum(d != 'approve' for d in reviews) if reviews else None,
        last_pharmacist_approved=reviews[-1] == 'approve' if reviews else None,
        encoding_only_revisions=sum((v['review'].get('pharmacist_review') or {}).get('decision') == 'approve'
            and v.get('business_validation', {}).get('status') in {'unmapped_product', 'native_encoding_unavailable'}
            for v in artifacts.get('prescription_versions', [])[:-1]),
        note_revision_count=(sum(n['author_role'] == 'doctor' and n['content']['text'].split() != previous['content']['text'].split()
                                 for previous, n in zip(notes, notes[1:])) if notes else None),
        elapsed_stage_seconds=elapsed_intervals(run, actual_submission=version == 3),
    )
    if run.get('medication_names_only'):
        signed_lists = artifacts.get('medication_name_versions', [])
        returns = sum(item['review']['decision'] == 'return' for item in signed_lists)
        result.update(
            prescribing_ai_calls=sum(c['role'] == 'rx_ai' and
                c['observation']['action'] == 'propose_medication_names' for c in calls),
            pharmacist_review_rounds=len(signed_lists),
            first_pharmacist_return=signed_lists[0]['review']['decision'] == 'return' if signed_lists else None,
            pharmacist_return_rounds=returns,
            last_pharmacist_approved=signed_lists[-1]['review']['decision'] == 'approve' if signed_lists else None,
            prescription_revision_count=max(0, len(signed_lists) - 1),
        )
    elif version == 3:
        result.update(ed_review_work(run))
    return result
