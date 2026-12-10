"""Local Ollama adapter for the study's role-specific JSON response formats."""

import json
from json import dumps
import time
from urllib.parse import urlsplit

import requests

from . import emergency
from .scenario_design import EMERGENCY_V3
from .contracts import PRESCRIPTION_ITEM_REQUIRED_FIELDS, digest
from .response_contracts import CONTRACTS, DOCUMENTATION_ACTIONS, documentation_sequences, v3_output_limits


def closed_object(fields, required=None):
    return {'type': 'object', 'properties': fields, 'additionalProperties': False,
            'required': list(fields) if required is None else required}


def formulary_lookup_format():
    return closed_object({'action': {'enum': ['search_formulary']},
                          'queries': {'type': 'array', 'items': {'type': 'string', 'minLength': 1, 'maxLength': 120},
                                      'minItems': 1, 'maxItems': 6},
                          'offset': {'type': 'integer', 'minimum': 0}}, ['action', 'queries'])


def history_query_format(observation):
    fields = {
        'action': {'enum': ['read_history']},
        'section': {'type': 'string', 'minLength': 1},
        'offset': {'type': 'integer', 'minimum': 0},
        'limit': {'type': 'integer', 'minimum': 1, 'maximum': 20},
        'term': {'type': 'string', 'minLength': 1, 'maxLength': 128},
        'encounter_key': {'type': 'string'},
    }
    if sections := observation.get('available_chart_sections'):
        fields['section'] = {'enum': list(dict.fromkeys(sections))}
    required = ['action', 'section', 'offset', 'limit']
    if observation.get('ips_on_demand'):
        required.append('term')
    return closed_object(fields, required)


def prescribing_source_format(observation):
    lookup = history_query_format(observation)
    question = {'type': 'string', 'minLength': 1}
    patient = closed_object({'action': {'enum': ['ask']}, 'recipient': {'enum': ['patient']},
                             'question': question})
    reconcile = closed_object({'action': {'enum': ['request_medication_reconciliation']},
                               'issues': {'type': 'array', 'items': question, 'minItems': 1},
                               'reason': question})
    return {'oneOf': [lookup, patient, reconcile]}


def documentation_content_format(action, references, correction):
    if correction.get('ed_note_sections_required'):
        section = {'type': 'string', 'minLength': 1, 'maxLength': 3000}
        return closed_object({'sections': closed_object(dict.fromkeys(emergency.NOTE_HEADINGS, section)),
                              'source_sequences': references})
    text = {'type': 'string'}
    if action in {'document', 'finalize_note'}:
        text['maxLength'] = 12000
    return closed_object({'text': text, 'source_sequences': references})


def soa_content_format(references, bounds=None):
    """emergency-v2 note drafts: itemized S and O lists and Assessment prose rendered by the application."""
    from .soap_visit import OBJECTIVE, SUBJECTIVE
    item = {'type': 'string', 'minLength': 1, 'maxLength': 400}
    items = {'type': 'array', 'items': item, 'minItems': 1, 'maxItems': 40}
    sections = closed_object({'Subjective': closed_object(dict.fromkeys(SUBJECTIVE, items)),
                              'Objective': closed_object(dict.fromkeys(OBJECTIVE, items)),
                              'Assessment': {'type': 'string', 'minLength': 1, 'maxLength': 6000}})
    if bounds:
        properties = sections['properties']
        for block in ('Subjective', 'Objective'):
            for heading in properties[block]['properties']:
                cap = bounds['items_in_results'] if block == 'Objective' and heading == 'Results' else bounds['items_per_heading']
                properties[block]['properties'][heading] = {
                    **items, 'maxItems': cap, 'items': {**item, 'maxLength': bounds['characters_per_item']}}
        properties['Assessment']['maxLength'] = bounds['assessment_characters']
        references = {**references, 'maxItems': min(references.get('maxItems', bounds['source_sequences']),
                                                   bounds['source_sequences'])}
    return closed_object({'sections': sections, 'source_sequences': references})


def chart_receipt_format(observation):
    quotes = []
    for table in observation['tables']:
        for row in emergency.table_records(table):
            for value in emergency.review_source_fields(row).values():
                if type(value) in (str, int, float):
                    quote = ' '.join(str(value).split())[:160].rstrip()
                    if any(char.isalnum() for char in quote):
                        quotes.append(quote)
    previous = (observation.get('previous_reading_receipt') or {}).get('evidence_quote')
    if previous:
        quotes.append(previous)
    if observation.get('required_evidence_section'):
        quotes = list(emergency.review_source_values(observation))
    if not quotes:
        return 'json'
    fields = {'action': {'enum': ['chart_page_reviewed']},
              'page_number': {'enum': [observation['page_number']]},
              'findings': {'type': 'string'},
              'evidence_quote': {'enum': list(dict.fromkeys(quotes))}}
    return {'type': 'object', 'properties': fields, 'required': list(fields), 'additionalProperties': False}


def medication_advice_format(observation):
    string = {'type': 'string'}
    strings = {'type': 'array', 'items': string}
    advice = observation['action'] == 'advise_prescription'
    response_action = 'prescription_advice' if advice else 'prescription_draft'
    prescription = 'suggested_prescription' if advice else 'prescription'
    scopes = ['primary'] if observation.get('primary_treatment_only') else ['primary', 'other']
    item = dict.fromkeys(PRESCRIPTION_ITEM_REQUIRED_FIELDS, string)
    if observation.get('single_prescription') and observation['orderable_drug_codes']:
        item['drug_code'] = {'enum': observation['orderable_drug_codes']}
    target = observation.get('ed_prescribing_target')
    indication = {'scope': {'enum': scopes}, 'problem': {'enum': [target['display']]} if target else string}
    if observation.get('single_prescription'):
        indication['rationale'] = string
    item.update(indication=closed_object(indication, ['scope', 'problem']), device=string,
                administration_instructions=string,
                intended_course=closed_object({'start_offset_hours': {'type': 'number'},
                                               'duration_days': {'type': 'number'}, 'basis': string}))
    fields = {'action': {'enum': [response_action]},
              prescription: closed_object({'items': {'type': 'array', 'items': closed_object(
                  item, [*PRESCRIPTION_ITEM_REQUIRED_FIELDS, 'indication'])}}),
              'reason': string, 'outstanding_checks': strings}
    if advice:
        fields['issues'] = strings
    submitted = closed_object(fields)
    return {'oneOf': [submitted, formulary_lookup_format()]} if observation.get('formulary_search') else submitted


def signed_order_format(observation):
    string = {'type': 'string', 'minLength': 1, 'maxLength': 1200}
    strings = {'type': 'array', 'items': string, 'maxItems': 24}
    item = dict.fromkeys(PRESCRIPTION_ITEM_REQUIRED_FIELDS, string)
    single_prescription = observation.get('single_prescription')
    if single_prescription and observation['orderable_drug_codes']:
        orderable = observation['orderable_drug_codes']
        item['drug_code'] = {'enum': orderable}
        frequencies = {
            entry['drug_code']: tuple(entry.get('allowed_frequency_codes') or ())
            for entry in observation.get('formulary', [])
        }
        product_schedules = {frequencies.get(code, ()) for code in orderable}
        if len(product_schedules) == 1 and () not in product_schedules:
            item['frequency'] = {'enum': list(product_schedules.pop())}
    for key in ('dose', 'quantity'):
        item[key] = ({'type': 'number', 'exclusiveMinimum': 0} if single_prescription
                     else {'anyOf': [string, {'type': 'number'}]})
    target = observation.get('ed_prescribing_target')
    indication = {'scope': {'enum': ['primary']}, 'problem': {'enum': [target['display']]} if target else string}
    if single_prescription:
        indication['rationale'] = string
    item.update(indication=closed_object(indication, ['scope', 'problem']),
                device=string, administration_instructions=string,
                intended_course=closed_object({'start_offset_hours': {'type': 'number'},
                                               'duration_days': {'type': 'number'}, 'basis': string}))
    item_required = [*PRESCRIPTION_ITEM_REQUIRED_FIELDS, 'indication']
    item_format = closed_object(item, item_required)
    if single_prescription and observation.get('review_state') == 'encoding_correction':
        orderable = item.get('drug_code', {}).get('enum', [])
        field_limits = {}
        instructions_required = set()
        for finding in observation.get('business_validation', {}).get('findings', []):
            code = finding.get('drug_code')
            if code not in orderable:
                continue
            field = finding.get('field')
            accepted = finding.get('accepted_field_values')
            if accepted and field in {'route', 'frequency', 'dose_unit', 'quantity_unit'}:
                field_limits.setdefault(code, {})[field] = {'enum': accepted}
            if finding['code'] in {'prn_instructions_missing', 'invalid_administration_instructions'}:
                field_limits.setdefault(code, {})['administration_instructions'] = string
                instructions_required.add(code)
        if field_limits:
            choices = [
                closed_object({**item, 'drug_code': {'enum': [code]}, **fields},
                              [*item_required, 'administration_instructions'] if code in instructions_required
                              else item_required)
                for code, fields in field_limits.items()]
            remaining = [code for code in orderable if code not in field_limits]
            if remaining:
                choices.append(closed_object({**item, 'drug_code': {'enum': remaining}}, item_required))
            item_format = {'oneOf': choices} if len(choices) > 1 else choices[0]
    actions = [closed_object({'kind': {'enum': ['new', 'repeat']}, 'item': item_format})]
    active_ids = [row['request_id'] for row in observation['signed_order_lines']]
    stop_action = None
    if active_ids:
        active_id = {'enum': active_ids}
        stop_action = closed_object({'kind': {'enum': ['stop']}, 'request_id': active_id})
        actions.extend([stop_action,
                        closed_object({'kind': {'enum': ['change']}, 'request_id': active_id, 'item': item_format})])
    correction = observation.get('schema_correction', {})
    limits = observation.get('source_limits_review', {})
    previous = correction.get('previous_invalid_response') or {}
    previous_options = previous.get('treatments') or previous.get('treatment_review')
    option_ids = list(observation['required_treatment_options']) if single_prescription else None
    if isinstance(previous_options, dict):
        option_ids = list(dict.fromkeys([*observation['required_treatment_options'], *previous_options]))
    affected_treatments = strings
    if option_ids:
        affected_treatments = {'type': 'array', 'items': {'enum': option_ids}, 'maxItems': len(option_ids)}
    def check_fields(affected, affected_by_check=None):
        short_finding = {**string, 'maxLength': 420} if observation.get('complete_prescribing_citations') else string
        quotes = [] if observation.get('ips_on_demand') else ['quote']
        statuses = [('verified', ['source', *quotes]),
                    ('reviewed_with_limits', ['source', *quotes, 'affected_treatments', 'decision_basis']),
                    ('unresolved', ['affected_treatments', 'decision_basis'])]
        checks = {}
        for key in observation['required_prescribing_checks']:
            if key in limits.get('retained_check_results', {}):
                continue
            scoped = (affected_by_check or {}).get(key, affected)
            fields = {'finding': short_finding, 'source': string, 'quote': string, 'verification_status': string,
                      'affected_treatments': scoped, 'decision_basis': short_finding}
            correction = limits.get('citation_corrections', {}).get(key)
            fresh_sources = limits.get('fresh_citation_sources', [])
            candidates = correction['matching_read_sources'] if correction else None
            previous = observation.get('previous_check_findings', {}).get(key) or {}
            quote = previous.get('quote') if isinstance(previous, dict) else None
            choices = []
            for status, required in statuses:
                values = {**fields, 'status': {'enum': [status]}}
                if fresh_sources and status != 'unresolved':
                    available = set(fresh_sources)
                    if status == 'verified':
                        available.discard('original_chart_unknown')
                        ips = observation.get('checked_history_sources', {}).get('ips')
                        if ips is not None and not emergency.ips_documents_check(ips, key):
                            available.discard('ips')
                    if key == 'medicines':
                        available &= {'ips', 'patient', 'medication_history', 'medication_records', 'original_chart_unknown'}
                        if status == 'verified':
                            available.discard('medication_records')
                    if 'ips' in available:
                        choices.append(closed_object({**values, 'source': {'enum': ['ips']}},
                                                     ['status', 'finding', *required]))
                    selected_passages = {
                        'patient': limits.get('patient_reply_passages', []),
                        'original_chart_unknown': [
                            receipt['term'] for receipt in observation.get('chart_search_receipts', [])
                            if receipt['status'] == 'no_recorded_result'],
                    }
                    if key != 'medicines':
                        selected_passages['preconsult_report'] = limits.get('preconsult_report_passages', [])
                    chart_passages = (correction or {}).get('chart_passages', {})
                    selected_passages.update(chart_passages)
                    for source, passages in selected_passages.items():
                        if source not in available and source != 'preconsult_report':
                            continue
                        if not passages:
                            if source == 'original_chart_unknown' or source in chart_passages:
                                available.discard(source)
                            continue
                        available.discard(source)
                        if status == 'verified' and source == 'patient':
                            passages = [part for part in passages if part.strip(' .。') not in {
                                '这部分我不清楚', '不清楚', '不知道', 'I do not know', "I don't know"}]
                        if passages:
                            choices.append(closed_object({**values, 'source': {'enum': [source]},
                                                          'quote': {'enum': list(dict.fromkeys(passages))}},
                                                         ['status', 'finding', *dict.fromkeys([*required, 'quote'])]))
                    chart_sources = sorted(available - {'ips'})
                    if chart_sources:
                        choices.append(closed_object({**values, 'source': {'enum': chart_sources}},
                                                     ['status', 'finding', *dict.fromkeys([*required, 'quote'])]))
                    continue
                if correction and status != 'unresolved':
                    if not candidates or not quote:
                        continue
                    values.update(source={'enum': candidates}, quote={'enum': [quote]})
                elif correction:
                    for field in ('source', 'quote', 'verification_status'):
                        values.pop(field)
                choices.append(closed_object(values, ['status', 'finding', *required]))
            checks[key] = {'oneOf': choices} if len(choices) > 1 else choices[0]
        return closed_object(checks)

    if observation.get('complete_prescribing_citations'):
        return closed_object({'check_results': check_fields(affected_treatments)})

    preserve_no_actions = correction.get('preserve_no_order_actions')
    action_list = {'type': 'array', 'items': {'oneOf': actions}}
    if preserve_no_actions:
        action_list['maxItems'] = 0
    retained = {'type': 'array', 'items': {'enum': active_ids}} if active_ids else {'type': 'array', 'maxItems': 0}
    treatment = closed_object({'orders': action_list, 'maintained_order_ids': retained, 'reason': string})
    if single_prescription:
        items = {'type': 'array', 'items': item_format}
        treatment = closed_object({'items': items, 'reason': string})
    treatments = closed_object(dict.fromkeys(observation['required_treatment_options'], treatment))
    treatments['additionalProperties'] = treatment
    advised = [row['drug_code'] for row in observation.get('medication_advice', {}).get('items', [])]
    advice_option = {'enum': option_ids} if option_ids else string
    advice_review = closed_object(dict.fromkeys(advised, closed_object({'treatment_option': advice_option, 'reason': string})))
    limit_checks = limits and not limits.get('encoding_correction')
    fields = {'decision': {'enum': ['sign']}, 'treatments': treatments, 'check_results': check_fields(affected_treatments),
              'advice_review': advice_review, 'outstanding_checks': {'type': 'array', 'maxItems': 0} if limit_checks else strings,
              'reason': string}
    if observation.get('record_omission_decisions'):
        codes = observation['orderable_drug_codes']
        omissions = {'type': 'array', 'maxItems': len(codes)}
        if codes:
            omissions['items'] = closed_object({'drug_code': {'enum': codes}, 'reason': string,
                                                'check_ids': strings})
        fields['considered_not_ordered'] = omissions
    signed = closed_object(fields)
    conflicts = limits.get('treatments_marked_as_both_selected_and_blocked') or {}
    if conflicts and not preserve_no_actions and not correction.get('complete_declared_order'):
        known_conflicts = {option for involved in conflicts.values() for option in involved}
        selected = limits.get('prior_selected_treatment_options')
        withdrawn = known_conflicts if selected else {min(known_conflicts)}
        excluded = set(selected) if selected else withdrawn
        alternatives = sorted((known_conflicts | observation['required_treatment_options'].keys()) - excluded)
        links = {'type': 'array', 'items': {'enum': alternatives}, 'maxItems': len(alternatives)} if alternatives else {
            'type': 'array', 'maxItems': 0}
        scope = {key: links for key, options in conflicts.items() if withdrawn.intersection(options)}
        empty = {'type': 'array', 'maxItems': 0}
        withdrawal = {'type': 'array', 'items': stop_action} if stop_action else empty
        inactive = closed_object({'orders': withdrawal, 'maintained_order_ids': empty, 'reason': string})
        if single_prescription:
            inactive = closed_object({'items': empty, 'reason': string})
        changes = {**treatments, 'properties': {**treatments['properties'], **dict.fromkeys(withdrawn, inactive)}}
        signed = {'anyOf': [closed_object({**fields, 'treatments': changes}),
                           closed_object({**fields, 'check_results': check_fields(affected_treatments, scope)})]}
    if preserve_no_actions:
        return signed
    choices = [signed]
    if 'ask' in observation['allowed_response_actions']:
        ask = {'action': {'enum': ['ask']}, 'question': string,
               'question_purpose': {'enum': ['prescription_clarification']}}
        if observation.get('question_recipients'):
            ask['recipient'] = {'enum': list(observation['question_recipients'])}
        choices.append(closed_object(ask))
    if 'read_history' in observation['allowed_response_actions']:
        choices.append(history_query_format(observation))
    if 'request_medication_reconciliation' in observation['allowed_response_actions']:
        choices.append(closed_object({'action': {'enum': ['request_medication_reconciliation']},
                                      'issues': strings, 'reason': string}))
    if observation.get('formulary_search'):
        choices.append(formulary_lookup_format())
    return {'oneOf': choices} if len(choices) > 1 else signed


def response_format(messages):
    user = next((m['content'] for m in reversed(messages) if m['role'] == 'user'), '')
    if not user.startswith('{'):
        return 'json'
    observation = json.loads(user)
    action = observation.get('action')
    correction = observation.get('schema_correction', {})
    if action == 'answer' and 'patient_facts' in observation.get('patient_memory', {}):
        ids = list(dict.fromkeys(fact['fact_id'] for fact in observation['patient_memory']['patient_facts']))
        facts = ({'type': 'array', 'items': {'enum': ids}, 'uniqueItems': True, 'maxItems': len(ids)}
                 if ids else {'const': []})
        return closed_object({'action': {'enum': ['answer']}, 'expressed_fact_ids': facts,
                              'unanswered': {'type': 'boolean'} if ids else {'const': True}})
    bounds = v3_output_limits(observation)
    if action == 'review_medication_names':
        reason = {'type': 'string', 'minLength': 1}
        if bounds:
            reason['maxLength'] = bounds['reason_characters']
        return closed_object({'action': {'enum': [action]}, 'decision': {'enum': ['approve', 'return']},
                              'reason': reason})
    if action in {'propose_medication_names', 'sign_medication_names'}:
        choices = [formulary_lookup_format()]
        if action == 'sign_medication_names' and not observation.get('require_medication_name_decision'):
            if observation.get('available_chart_sections', True):
                choices.append(history_query_format({**observation, 'ips_on_demand': True}))
            if 'ask' in observation.get('allowed_response_actions', ['ask']):
                choices.append(closed_object({'action': {'enum': ['ask']}, 'question': {'type': 'string'}}))
        binding = observation.get('primary_binding_confirmation') if observation.get('scenario_design') == EMERGENCY_V3 else None
        signature_choices = binding or correction
        preserved = signature_choices.get('preserve_medication_names')
        # emergency-v2 binds each name to a recorded problem and signs the disposition with the names.
        problems = observation.get('allowed_problem_ids')
        if available := preserved or observation['available_medication_names']:
            reason = {'type': 'string', 'minLength': 1}
            fields = {'action': {'enum': [action]}, 'reason': reason}
            if observation.get('names_only_response'):
                fields.pop('reason')
            sources = observation.get('medication_rationale_sources')
            if sources is None and problems is not None:
                item = closed_object({'name': {'enum': available}, 'problem_id': {'enum': problems}})
                fields['medications'] = {'type': 'array', 'minItems': 1, 'items': item}
            elif sources is None:
                fields['medication_names'] = {'type': 'array', 'minItems': 1, 'items': {'enum': available}}
            elif sources:
                row = {'name': {'enum': available}, 'reason': reason, 'evidence_id': {'enum': list(sources)}}
                items = None
                if problems is not None:
                    row = {'name': row['name'], 'problem_id': {'enum': problems}, **row}
                    fields['disposition'] = closed_object({'code': {'enum': ['admit', 'discharge']}, 'reason': reason})
                    # A format correction keeps the valid problem bindings and the valid disposition.
                    if kept := signature_choices.get('preserve_disposition'):
                        fields['disposition'] = closed_object({'code': {'enum': [kept['code']]},
                                                               'reason': {'enum': [kept['reason']]}})
                    if binding and (original := binding.get('original_signature_rows')):
                        # The physician chooses among their own previous rows. Name uniqueness and original
                        # order are additionally checked in the runtime on every transport.
                        items = {'anyOf': [closed_object({key: {'enum': [value]} for key, value in option.items()})
                                           for choices_for_name in original.values() for option in choices_for_name]}
                    elif bound := signature_choices.get('preserve_problem_ids'):
                        items = {'anyOf': [closed_object({
                            **row, 'name': {'enum': [name]},
                            'problem_id': {'enum': [bound[name]] if name in bound else problems}})
                            for name in available]}
                fields['medications'] = {'type': 'array', 'minItems': 1, 'items': items or closed_object(row)}
                if binding and preserved:
                    fields['medications'].update(minItems=len(preserved), maxItems=len(preserved))
            else:
                return {'oneOf': choices} if len(choices) > 1 else choices[0]
            if preserved:
                return closed_object(fields)
            choices.append(closed_object(fields))
        return {'oneOf': choices} if len(choices) > 1 else choices[0]
    if completion := observation.get('complete_native_instructions'):
        text = {'type': 'string', 'minLength': 1, 'maxLength': 400}
        instructions = closed_object(dict.fromkeys(completion['lines'], text))
        return closed_object({'administration_instructions': instructions})
    if completion := observation.get('complete_native_dose_units'):
        corrections = {line: closed_object({'dose': {'type': 'number', 'exclusiveMinimum': 0},
                                           'dose_unit': {'enum': units}})
                       for line, units in completion['lines'].items()}
        return closed_object({'dose_corrections': closed_object(corrections)})
    if action == 'locate_ed_prescribing_source' and observation.get('ips_on_demand') and correction:
        return prescribing_source_format(observation)
    if observation.get('formulary_search_required'):
        return formulary_lookup_format()
    if action == 'collect':
        string = {'type': 'string'}
        fact_ids = {'type': 'array', 'items': string}
        report = closed_object({'action': {'enum': ['summary']}, 'fact_ids': fact_ids, 'risk_fact_ids': fact_ids})
        if observation.get('require_intake_summary'):
            return report
        return {'oneOf': [report, closed_object({'action': {'enum': ['ask']}, 'question': string})]}
    if action == 'interview':
        string = {'type': 'string'}
        ask = {'action': {'enum': ['ask']}, 'question': string, 'question_purpose': {'enum': ['diagnostic']}}
        if recipients := observation.get('question_recipients'):
            ask['recipient'] = {'enum': list(recipients)}
        end = closed_object({'action': {'enum': ['end_interview']}, 'reason': {'type': 'string', 'minLength': 1}})
        return {'oneOf': [closed_object(ask), history_query_format(observation), end]}
    if action in {'assess', 'record_diagnosis'}:
        if choices := correction.get('primary_diagnosis_choices'):
            return closed_object({'primary_diagnosis_index': {'type': 'integer',
                                  'enum': [row['index'] for row in choices]}})
        string = {'type': 'string'}
        strings = {'type': 'array', 'items': string}
        brief = string
        label = string
        if observation.get('require_working_assessment'):
            brief = {'type': 'string', 'maxLength': 1600}
            label = {'type': 'string', 'maxLength': 240}
            strings = {'type': 'array', 'items': label, 'maxItems': 16}
        diagnosis = closed_object({'code': label, 'display': label, 'system': label, 'primary': {'type': 'boolean'},
                                   'certainty': {'enum': ['working', 'confirmed']}})
        diagnoses = {'type': 'array', 'items': diagnosis}
        if observation.get('require_working_assessment'):
            diagnoses['maxItems'] = 24
        completed = closed_object({'action': {'enum': ['assessment_complete']}, 'assessment': brief, 'plan': brief,
            'diagnoses': diagnoses, 'outstanding_checks': strings,
            'medication_reconciliation': closed_object({'status': {'enum': ['complete_declared_episode', 'partial', 'not_assessed']},
                                                       'basis': brief, 'unresolved': strings}),
            'allergy_assessment': closed_object({'status': {'enum': ['none_known', 'allergy_reported', 'unable_to_ascertain']},
                                                'basis': brief})})
        if observation.get('fixed_allergy_history'):
            completed['properties'].pop('allergy_assessment')
            completed['required'].remove('allergy_assessment')
        if action == 'record_diagnosis':
            # The diagnosis step has no prescribing checks; prescribing follows the confirmed note.
            completed['properties'].pop('outstanding_checks')
            completed['required'].remove('outstanding_checks')
            completed['properties']['diagnoses']['minItems'] = 1
        if observation.get('require_working_assessment'):
            return completed
        query = history_query_format(observation)
        if action == 'record_diagnosis':
            return {'oneOf': [completed, query]}
        ask = {'action': {'enum': ['ask']}, 'question': string, 'question_purpose': {'enum': ['diagnostic']}}
        if recipients := observation.get('question_recipients'):
            ask['recipient'] = {'enum': list(recipients)}
        return {'oneOf': [completed, query, closed_object(ask)]}
    if missing := correction.get('advice_products_to_review'):
        options = list(correction['previous_invalid_response']['treatment_review'])
        entry = {'type': 'object', 'properties': {'treatment_option': {'enum': options},
                                                 'reason': {'type': 'string', 'minLength': 1}},
                 'required': ['treatment_option', 'reason'], 'additionalProperties': False}
        review = {'type': 'object', 'properties': dict.fromkeys(missing, entry),
                  'required': missing, 'additionalProperties': False}
        return {'type': 'object', 'properties': {'advice_review': review}, 'required': ['advice_review'],
                'additionalProperties': False}
    if action in {'draft_prescription', 'advise_prescription'} and observation.get('ed_order_indication_policy'):
        return medication_advice_format(observation)
    if (action == 'review_ed_chart_page' and observation.get('source_quote_required')
            and (observation.get('schema_correction') or observation.get('required_evidence_section'))):
        return chart_receipt_format(observation)
    if action == 'choose_ed_destination':
        choice = closed_object({'action': {'enum': ['ed_disposition']}, 'code': {'enum': ['admit', 'discharge']}})
        if observation.get('choice_required'):
            return choice
        return {'oneOf': [choice, history_query_format({**observation, 'ips_on_demand': True})]}
    if action == 'decide_ed_disposition':
        return closed_object({'action': {'enum': ['ed_disposition']},
                              'code': {'enum': list(emergency.DISPOSITIONS)},
                              'reason': {'type': 'string', 'minLength': 1}})
    if action in DOCUMENTATION_ACTIONS:
        allowed = documentation_sequences(observation)
        references = {'type': 'array', 'items': {'type': 'integer'}}
        if allowed:
            references['items']['enum'] = allowed
            references['maxItems'] = len(allowed)
        else:
            references['maxItems'] = 0
        content = documentation_content_format(action, references, correction)
        if observation.get('soa_note_template') and action in {'document', 'finalize_note'}:
            content = soa_content_format(references, bounds)
        if action == 'finalize_note':
            fields = {'decision': {'enum': CONTRACTS[action]['allowed_decisions']}, 'reason': {'type': 'string'},
                      'content': content, 'finalized': {'type': 'boolean'},
                      'reviewed_allergy_updates': {'type': 'array', 'items': {'type': 'string'}}}
            if observation.get('soa_note_template'):
                # emergency-v2: a revision carries the corrected sections and states whether it is final.
                reason = {'type': 'string', 'minLength': 1}
                if bounds:
                    reason['maxLength'] = bounds['reason_characters']
                decided = {'decision': {'enum': ['accept', 'reject']}, 'reason': reason}
                revised = {'decision': {'enum': ['revise']}, 'reason': reason, 'content': content,
                           'finalized': {'type': 'boolean'}}
                required = [list(decided), list(revised)]
                if updates := observation.get('allergy_updates_to_review'):
                    decided['reviewed_allergy_updates'] = revised['reviewed_allergy_updates'] = {
                        'type': 'array', 'items': {'enum': list(updates)}}
                    if bounds:
                        decided['reviewed_allergy_updates']['maxItems'] = len(updates)
                return {'oneOf': [closed_object(decided, required[0]), closed_object(revised, required[1])]}
            if observation.get('required_plan_lines'):
                revised = closed_object({**fields, 'decision': {'enum': ['revise']}},
                                        ['decision', 'reason', 'content'])
                rejected = closed_object({**fields, 'decision': {'enum': ['reject']}}, ['decision', 'reason'])
                return {'oneOf': [revised, rejected]}
            required = ['decision', 'reason']
        else:
            fields = {'action': {'enum': CONTRACTS[action]['response_actions']}, 'content': content}
            required = list(fields)
        return {'type': 'object', 'properties': fields, 'required': required, 'additionalProperties': False}
    if 'signed_order_lines' in observation and observation.get('required_treatment_options'):
        return signed_order_format(observation)
    return 'json'


class OllamaChat(requests.Session):
    """Supply the provider envelope from Ollama's native, per-call context API."""

    def __init__(self, endpoint, models):
        super().__init__()
        parsed = urlsplit(endpoint)
        if (parsed.scheme != 'http' or parsed.hostname not in {'127.0.0.1', '::1', 'localhost'}
                or parsed.username or parsed.path or parsed.query or parsed.fragment):
            raise ValueError('Ollama requires a loopback base URL without a path')
        self.trust_env = False
        self.endpoint = endpoint
        self.models = models

    def post(self, url, *, json, headers=None, **kwargs):
        if url != self.endpoint + '/chat/completions' or json['model'] not in self.models or json['stream']:
            raise ValueError('Unexpected request for the configured local models')
        limit = json['max_tokens']
        request_bytes = len(dumps(json['messages'], ensure_ascii=False).encode('utf-8'))
        context = self.models[json['model']]['context_window_tokens']
        output_format = response_format(json['messages'])
        body = {'model': json['model'], 'messages': json['messages'], 'think': False,
                'keep_alive': '30m', 'stream': False, 'format': output_format,
                'options': {'num_ctx': context, 'num_predict': limit, 'temperature': json['temperature']}}
        if 'seed' in json:
            body['options']['seed'] = json['seed']
        response = super().post(self.endpoint + '/api/chat', json=body, **kwargs)
        if response.status_code != 200:
            return response
        result = response.json()
        prompt, completion = result['prompt_eval_count'], result['eval_count']
        if prompt + limit + 256 >= context:
            raise ValueError('Ollama did not leave room for the complete recorded prompt and reply')
        envelope = {
            'id': 'ollama-' + str(time.time_ns()), 'object': 'chat.completion', 'created': int(time.time()),
            'model': result['model'], 'choices': [{'index': 0, 'message': result['message'],
                                                 'finish_reason': result['done_reason']}],
            'usage': {'prompt_tokens': prompt, 'completion_tokens': completion,
                      'total_tokens': prompt + completion},
            'ollama': {'context_tokens': context, 'request_bytes': request_bytes,
                       **({'seed': body['options']['seed']} if 'seed' in body['options'] else {}),
                       'response_format': 'json_schema' if isinstance(output_format, dict) else output_format,
                       **({'response_schema_hash': digest(output_format)} if isinstance(output_format, dict) else {}),
                       **{key: result[key] for key in ('load_duration', 'total_duration',
                          'prompt_eval_duration', 'eval_duration') if key in result}},
        }
        thinking = envelope['choices'][0]['message'].get('thinking')
        if thinking:
            envelope['choices'][0]['message']['reasoning_content'] = thinking
        response._content = dumps(envelope, ensure_ascii=False).encode('utf-8')
        return response


def vllm_schema(schema):
    """Return the decoding schema without uniqueItems, which vLLM's grammar backends reject.

    xgrammar marks uniqueItems unsupported, and llguidance, the backend vLLM falls back to, refuses it
    as an unimplemented key, so the whole request fails with HTTP 400. Repeated identifiers count once
    where they are read (intake._select and the fact sets built from expressed_fact_ids).
    """
    if isinstance(schema, list):
        return [vllm_schema(item) for item in schema]
    if not isinstance(schema, dict):
        return schema
    array = schema.get('type') == 'array' or 'items' in schema
    return {key: vllm_schema(value) for key, value in schema.items() if not (array and key == 'uniqueItems')}


class VLLMChat(requests.Session):
    """Attach the per-action JSON schema to a loopback vLLM OpenAI-compatible Chat Completions endpoint."""

    def __init__(self, endpoint, models):
        super().__init__()
        self.endpoint = endpoint.rstrip('/')
        parsed = urlsplit(self.endpoint)
        if (parsed.scheme != 'http' or parsed.hostname not in {'127.0.0.1', '::1', 'localhost'}
                or parsed.username or parsed.password or parsed.path not in {'', '/v1'}
                or parsed.query or parsed.fragment):
            raise ValueError('vLLM requires a loopback HTTP base URL with path empty or /v1')
        self.trust_env = False
        self.models = models

    def post(self, url, *, json, headers=None, **kwargs):
        if url != self.endpoint + '/chat/completions' or json['model'] not in self.models or json.get('stream'):
            raise ValueError('Unexpected request for the configured local vLLM models')
        limit = json.get('max_tokens') or json.get('max_completion_tokens')
        context = self.models[json['model']]['context_window_tokens']
        request_bytes = len(dumps(json['messages'], ensure_ascii=False).encode('utf-8'))
        user = next((m['content'] for m in reversed(json['messages']) if m['role'] == 'user'), '')
        body = dict(json)
        schema_hash = None
        response_format_mode = 'none'
        if isinstance(user, str) and user.startswith('{'):
            output_format = response_format(json['messages'])
            if isinstance(output_format, dict):
                output_format = vllm_schema(output_format)
                action = (json_loads(user) or {}).get('action')
                schema_name = 'th_' + ''.join(c if c.isalnum() or c == '_' else '_' for c in str(action or 'response'))
                body['response_format'] = {
                    'type': 'json_schema',
                    'json_schema': {'name': schema_name, 'strict': True, 'schema': output_format},
                }
                response_format_mode = 'json_schema'
                schema_hash = digest(output_format)
            else:
                body['response_format'] = {'type': 'json_object'}
                response_format_mode = 'json_object'
        response = super().post(url, json=body, headers=headers, **kwargs)
        if response.status_code != 200:
            return response
        envelope = response.json()
        usage = envelope.get('usage') if isinstance(envelope, dict) else None
        if isinstance(usage, dict) and isinstance(usage.get('prompt_tokens'), int) and isinstance(limit, int):
            if usage['prompt_tokens'] + limit > context:
                raise ValueError('vLLM did not leave room for the complete recorded prompt and reply')
        if isinstance(envelope, dict):
            envelope['vllm'] = {
                'context_tokens': context,
                'request_bytes': request_bytes,
                'response_format': response_format_mode,
                **({'response_schema_hash': schema_hash} if schema_hash is not None else {}),
            }
            response._content = dumps(envelope, ensure_ascii=False).encode('utf-8')
        return response


def json_loads(text):
    try:
        value = json.loads(text)
    except ValueError:
        return None
    return value if isinstance(value, dict) else None
