"""Select and attest exact formulary names in the ED medication-list pilot."""

from copy import deepcopy

from .contracts import WorkflowFailure, digest
from .emergency import ENDPOINT, receipt, require
from .order_encoding import VALID_SIGNED_REQUEST_STATES


DECISIONS = frozenset({'propose_medication_names', 'sign_medication_names', 'review_medication_names'})


def response_errors(observation, response):
    action = observation['action']
    answer = response.get('action')
    if answer == 'read_history' and action == 'sign_medication_names':
        term = response.get('term')
        if (isinstance(term, str) and 0 < len(term.strip()) <= 128
                and isinstance(response.get('section'), str)
                and type(response.get('offset')) is int and response['offset'] >= 0
                and type(response.get('limit')) is int and response['limit'] > 0
                and not (set(response) - {'action', 'section', 'term', 'offset', 'limit', 'encounter_key'})):
            return []
        return ['Specify a chart section, targeted search term, offset and limit.']
    if answer == 'ask' and action == 'sign_medication_names':
        if (set(response) == {'action', 'question'} and isinstance(response['question'], str)
                and response['question'].strip()):
            return []
        return ['Provide a focused question for the patient.']
    if answer != action or not isinstance(response.get('reason'), str) or not response['reason'].strip():
        return ['Return the requested action and a reason.']
    if action == 'review_medication_names':
        return [] if (set(response) == {'action', 'decision', 'reason'}
                      and response['decision'] in ('approve', 'return')) else [
                          'Choose approve or return with a reason.']
    names = response.get('medication_names')
    if (set(response) != {'action', 'medication_names', 'reason'} or not isinstance(names, list)
            or not names or any(not isinstance(name, str) or not name for name in names)):
        return ['Provide a nonempty list of exact catalogue names.']
    if len(names) != len(set(names)):
        return ['List each exact medication name once.']
    unavailable = [name for name in names if name not in observation['available_medication_names']]
    return [f'Search for these names and copy the exact returned entries, including capitalization: {unavailable!r}.'] if unavailable else []


def choose(execution, role, observation, *, phase, family=None):
    """Keep lookup candidates local to the current prescribing decision."""
    directory = execution.medication_directory
    available = set(observation.get('available_medication_names', ()))
    replies = []
    while True:
        clinical_context = execution.clinical_context()
        if execution.ed_prescribing_replies:
            clinical_context['prescribing_clarifications'] = list(execution.ed_prescribing_replies.values())
        current = {**observation, 'clinical_context': clinical_context,
                   'available_medication_names': sorted(available), 'medication_name_search_results': replies,
                   'formulary_search': {'orderable_names': len(directory.orderable_names)}}
        response = execution.role_response(role, current, phase=phase, family=family)
        action = response['action']
        if action in {'read_history', 'ask'}:
            execution.clarify_ed_prescription(response, observation['consultation'], {'items': []},
                                              execution.ed_prescribing_replies)
        elif action == 'search_formulary':
            offset = response.get('offset', 0)
            replies = [directory.search_names(q, offset) for q in response['queries']]
            available.update(name for page in replies for name in page['names'])
            execution.event('medication_names_searched', role=role, phase=phase, offset=offset,
                            queries=response['queries'], returned=[page['names'] for page in replies])
        else:
            return response


def sign_and_review(execution, consultation, condition):
    execution.prepare_ed_prescribing(initial_signing=True)
    execution.activity_stage = 'prescription'
    target = execution.case['ed_prescribing_target']
    context = {'consultation': deepcopy(consultation), 'ed_prescribing_target': target,
               'prescribing_scope': 'Select medication names for the assigned ED diagnosis. '
                                    'Use the released chart and patient report, including medication history and allergies.'}
    execution.result['stage_inputs']['prescription'] = {'clinical_context': deepcopy(execution.clinical_context())}
    if condition.workflow == 'physician_first_prescribing':
        execution.activity('doctor', 'prescription_drafting')
        proposal = choose(execution, 'doctor', {**context, 'action': 'propose_medication_names'},
                          phase='prescribing_names_physician_proposal')
        context['physician_initial_medication_names'] = proposal['medication_names']
    if condition.model_family:
        advice = choose(execution, 'rx_ai', {**context, 'action': 'propose_medication_names',
                        'available_medication_names': context.get('physician_initial_medication_names', [])},
                        phase='prescribing_names_ai', family=condition.model_family)
        context['medication_name_advice'] = advice
        execution.activity('doctor', 'prescribing_ai_review')
    else:
        execution.activity('doctor', 'prescription_drafting')
    versions = execution.result['artifacts'].setdefault('medication_name_versions', [])
    for revision in execution.work_steps('prescription_revisions'):
        existing = [*context.get('physician_initial_medication_names', []),
                    *context.get('medication_name_advice', {}).get('medication_names', []),
                    *(versions[-1]['medication_names'] if versions else [])]
        chosen = choose(execution, 'doctor',
                        {**context, 'action': 'sign_medication_names', 'available_medication_names': existing},
                        phase=f'prescribing_names_signature_{revision}')
        names = chosen['medication_names']
        version_id = execution.prefix + ':medication-names:' + str(revision + 1)
        signed = {'version_id': version_id, 'patient_id': execution.context['patient_id'],
                  'encounter_id': execution.context['encounter_id'], 'medication_names': deepcopy(names),
                  'physician_call': execution.calls[-1]['sequence'],
                  'supersedes': versions[-1]['version_id'] if versions else None}
        execution.event('medication_names_signed', **signed, medication_names_sha256=digest(names))
        execution.activity('pharmacist', 'prescription_review')
        review = execution.role_response('pharmacist',
            {**context, 'action': 'review_medication_names', 'clinical_context': execution.clinical_context(),
             'signed_medication_names': deepcopy(names), 'version_id': version_id},
            phase=f'prescribing_names_review_{revision}')
        signed.update(review=deepcopy(review), pharmacist_call=execution.calls[-1]['sequence'])
        versions.append(signed)
        execution.event('medication_names_reviewed', version_id=version_id, decision=review['decision'])
        if review['decision'] == 'approve':
            # Use the first exact match in the frozen directory when a name labels multiple products.
            codes = {}
            for code, product in execution.medication_directory.products.items():
                if product['name'] in names:
                    codes.setdefault(product['name'], code)
            execution.perform('order.save', {'order_id': version_id, 'items': [
                {'name': name, 'drug_code': codes[name]} for name in names]})
            registry = execution.perform('personnel.registry', {}, write=False)
            execution.perform('order.attest', {'order_id': version_id, 'signatory_id': registry['signatory_id']})
            approved = {'items': [{'name': name} for name in names]}
            execution.result['artifacts']['final_prescription'] = deepcopy(approved)
            execution.result['artifacts']['approved_medication_names'] = deepcopy(names)
            execution.ed_prescribing_phase = 'closed'
            return approved
        execution.activity('doctor', 'prescription_revision')
        context.update(returned_medication_names=deepcopy(names), pharmacist_return=deepcopy(review))
    raise WorkflowFailure('The medication-name list has no final pharmacist approval')


def verified_medication_names(run, patient, encounter):
    """Verify that native signed orders match the final physician and pharmacist decisions."""
    versions = run['artifacts']['medication_name_versions']
    calls = {call['sequence']: call for call in run['calls']}
    events = run['events']
    signatures = {e['version_id']: e for e in events if e['event'] == 'medication_names_signed'}
    reviews = {e['version_id']: e for e in events if e['event'] == 'medication_names_reviewed'}
    positions = {e['call_sequence']: e['sequence'] for e in events if e['event'] == 'role_call'}
    require(bool(versions) and len(versions) == len(signatures) == len(reviews),
            'missing medication-name signature or approval record')
    previous = None
    for index, version in enumerate(versions):
        names = version['medication_names']
        vid = version['version_id']
        physician = calls[version['physician_call']]
        pharmacist = calls[version['pharmacist_call']]
        sig, review = signatures[vid], reviews[vid]
        require(str(version['patient_id']) == patient and str(version['encounter_id']) == encounter
                and version['supersedes'] == previous and (not index or vid != previous)
                and physician['status'] == pharmacist['status'] == 'completed'
                and physician['role'] == 'doctor' and pharmacist['role'] == 'pharmacist'
                and physician['observation']['action'] == 'sign_medication_names'
                and not response_errors(physician['observation'], physician['response'])
                and physician['response']['medication_names'] == names
                and pharmacist['observation']['action'] == 'review_medication_names'
                and pharmacist['observation']['signed_medication_names'] == names
                and pharmacist['observation']['version_id'] == vid
                and pharmacist['response'] == version['review']
                and sig['medication_names_sha256'] == digest(names)
                and positions[physician['sequence']] < sig['sequence'] < positions[pharmacist['sequence']] < review['sequence']
                and review['decision'] == version['review']['decision'] == (
                    'approve' if index + 1 == len(versions) else 'return'),
                'medication-name version differs from the physician signature or pharmacist review')
        previous = vid
    require(run['artifacts']['approved_medication_names'] == names
            and run['artifacts']['final_prescription'] == {'items': [{'name': n} for n in names]},
            'final medication names differ from the approved version')
    draft = receipt(run, 'order.save', 'order_id', previous)
    issued = receipt(run, 'order.attest', 'order_id', previous)
    ids = issued['data']['native_ids']
    require(draft['data']['status'] == 'draft' and issued['data']['status'] == 'signed'
            and [item['name'] for item in draft['data']['named_items']] == names
            and draft['data']['native_ids'] == ids and len(set(ids)) == len(ids) == len(names),
            'issued order identities differ from the approved medication names')
    draft_rows = draft['readback']
    billing_quantity = draft['data'].get('billing_quantity')
    issued_rows = issued['readback']
    issued_by_id = {str(row['requestId']): row for row in issued_rows}
    require([str(row['requestId']) for row in draft_rows] == ids
            and len(issued_rows) == len(ids) and set(issued_by_id) == set(ids),
            'incomplete native medication readback')
    for name, saved in zip(names, draft_rows, strict=True):
        issued_row = issued_by_id[str(saved['requestId'])]
        require(issued_row.get('productDefinitionId') == saved.get('productDefinitionId')
                and saved.get('productDefinitionId') and issued_row.get('adviceDisplayName') == name
                and str(issued_row.get('patientId')) == patient
                and str(issued_row.get('encounterId')) == encounter
                and issued_row.get('statusEnum') in VALID_SIGNED_REQUEST_STATES
                and issued_row.get('reqAuthoredTime') and issued_row.get('prescriptionNo'),
                'native medication is unsigned, or differs from the approved product or encounter')
        require(all(issued_row.get(field) in (None, '') for field in ('dose', 'doseUnitCode', 'methodCode', 'rateCode')),
                'name-only order includes dosage, route or frequency')
        if billing_quantity is not None:
            require(billing_quantity == {'value': 1, 'unit': 'catalogue_unit', 'source': 'system_default'}
                    and saved.get('unitCode') and issued_row.get('unitCode') == saved['unitCode']
                    and saved.get('quantity') == issued_row.get('quantity') == billing_quantity['value'],
                    'native billing quantity differs from the system default')
    return {'order_id': previous, 'medication_names': names, 'native_request_ids': ids}
