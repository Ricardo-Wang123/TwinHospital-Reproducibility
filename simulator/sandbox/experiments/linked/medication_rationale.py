"""Bind each signed drug to a fact in the prescriber's actual input."""

import json
import re

from .chart_projection import expand_projected_record


PROTOCOL = 'signed_medication_rationale_v3'
RESPONSE_INSTRUCTION = (
    ' For each selected catalogue name write a short, drug-specific reason that connects a real '
    'clinical finding to the choice. In each medications row, select the ID of the supporting '
    'excerpt from medication_rationale_sources. A search with no results is an unknown, not '
    'evidence for a positive clinical finding.')
PLAN_START = '[Signed medication rationale]'
PLAN_END = '[End signed medication rationale]'
_START_LINE = r'^[ \t]*' + re.escape(PLAN_START) + r'[ \t]*$'
_END_LINE = r'^[ \t]*' + re.escape(PLAN_END) + r'[ \t]*$'
PLAN_BLOCK = re.compile(_START_LINE + r'\n(?:(?!' + _START_LINE + r').)*?' + _END_LINE, re.M | re.S)
PLAN_MARKERS = re.compile(r'(?:' + _START_LINE + '|' + _END_LINE + r')\n?', re.M)


def _excerpt(value):
    if isinstance(value, dict):
        # Identify the clinical value and its context in the source field order.
        value = ' | '.join(f'{key}={val}' if isinstance(val, (str, int, float)) else
                           f'{key}={json.dumps(val, ensure_ascii=False, sort_keys=True)}'
                           for key, val in value.items() if key not in {'record_ref', 'source_encounter_ref'}
                           and val is not None and val != '')
    return ' '.join(str(value).split())[:480] if value is not None else ''


def visible_sources(observation):
    """Index delivered facts only. Each ID is local to this signature call."""
    context = observation['clinical_context']
    sources = {}
    seen = set()

    def add(kind, reference, value):
        text = _excerpt(value)
        key = (kind, str(reference), text)
        if text and key not in seen:
            seen.add(key)
            sources[f'E{len(sources) + 1}'] = {'source': kind, 'source_locator': str(reference), 'excerpt': text}

    for index, reason in enumerate((observation.get('triage_record') or {}).get('recorded_reasons', []), 1):
        add('ED triage record', f'triage/{index}', reason)
    for turn in context.get('conversation', []):
        if turn['speaker_role'] == 'patient' and turn.get('text'):
            add('Patient report', turn['sequence'], turn['text'])
    handoff = context.get('handoff') or {}
    for fact in handoff.get('facts', []):
        if fact.get('fact_id') and fact.get('value'):
            add('Intake report', fact['fact_id'], fact['value'])

    history = context.get('hospital_history') or {}
    ips = history.get('initial_view', {}).get('opening_summary') or {}
    add('Opening IPS', 'patient', ips.get('patient'))
    for field in ('problem_list', 'allergies', 'medications', 'prior_discharge_diagnoses', 'prior_working_assessment'):
        section = ips.get(field) or {}
        label = {key: section[key] for key in ('status', 'record_label', 'patient_report', 'prior_documentation')
                 if key in section}
        if label:
            add('Opening IPS', field, label)
        for index, entry in enumerate(section.get('entries', []), 1):
            add('Opening IPS', entry.get('record_ref', f'{field}/{index}'), entry)

    measurements = context.get('current_encounter_measurements') or {}
    for row in measurements.get('records', []):
        add('Current measurement', row['record_ref'], row['record'])
    for entry in history.get('queried_pages', []):
        page = entry['page']
        for row in page['records']:
            add(f"Chart query ({page['section']})", row['record_ref'], expand_projected_record(page, row))
    return sources


def resolve_rationales(response, sources):
    return [
        {'name': row['name'], 'reason': row['reason'], 'evidence_id': row['evidence_id'],
         'evidence': sources[row['evidence_id']]}
        for row in response['medications']
    ]


def authored_note_text(text):
    """Exclude the carried-forward signed block from authored-text comparisons."""
    return PLAN_MARKERS.sub('', PLAN_BLOCK.sub('', text)).rstrip()


def _plan_block(rationales):
    lines = [PLAN_START]
    for row in rationales:
        evidence = row['evidence']
        reason = ' '.join(row['reason'].split())
        lines.append(f"- {row['name']}: {reason} [{evidence['source']} / {evidence['source_locator']}] "
                     f"{evidence['excerpt']}")
    lines.append(PLAN_END)
    return '\n\n' + '\n'.join(lines)


def note_rationales_match(content, rationales):
    """Verify the protected section as stored, independently of the authored prose."""
    return (content.get('approved_medication_rationales') == rationales
            and content['text'].endswith(_plan_block(rationales)))


def carry_into_note(content, rationales):
    """Write the same approved structured records and their rendering into the SOAP Plan."""
    return {**content, 'approved_medication_rationales': rationales,
            'text': authored_note_text(content['text']) + _plan_block(rationales)}
