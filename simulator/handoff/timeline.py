"""Rebuild human time from finished encounter traces.

The simulation is not paced: model speed says nothing about human work. This module reads a finished
run (run.json) after the fact and prices each human action at measured speeds
(study/SOAP_WORKFLOW.md#post-hoc-timeline-reconstruction). It has two steps:

1. ``workload(run)`` extracts quantities once per run: dialogue words and turns, words read for the
   first time, words written, dictated or edited, look-ups, structured entries, decisions, AI calls.
2. ``price(load, params)`` turns quantities into seconds. Time is linear in the parameters, so parameter
   draws are cheap.

``contrasts`` compares workflows within a case, under the emergency-v1 constants (``DEFAULT_TIMING``)
and under the reconstruction, with parameter draws shared by all workflows of a case.

Usage, from simulator/:
    python -m handoff.timeline RUNS... --parameters config/timing_parameters.json --output timeline.json
RUNS are run.json files or folders searched for run.json and *.run.json. Output from MIMIC runs is
MIMIC-derived: keep it in the authorized environment.
"""
from __future__ import annotations

import argparse
from collections import Counter, defaultdict
import json
from pathlib import Path
import random
import re
import statistics

from sandbox.experiments.linked.emergency import table_records
from sandbox.experiments.linked.scenario_design import BASELINES, WORKFLOWS

# v1.1 reads an emergency-v2 note once, by its sections and not again as their rendered text, and classifies the
# emergency-v2 keys below; v1 counted the note twice and the keys' prose as chart reading.
VERSION = 'timeline_reconstruction_v1.1'
TIMING_SOURCE = 'reconstructed_from_trace'
HUMAN_ROLES = ('doctor', 'patient', 'pharmacist')
AI_ROLES = frozenset({'preconsult_ai', 'rx_ai', 'scribe'})
# The physician waits for these tools' answers before the next step.
WAITED_AI_ROLES = frozenset({'rx_ai', 'scribe'})
LOOKUP_ACTIONS = frozenset({'read_history', 'search_formulary'})
PRESCRIBING_ACTIONS = frozenset({'propose_medication_names', 'sign_medication_names'})
DICTATION_ACTIONS = frozenset({'write_brief', 'dictate_addendum'})

# Observation keys, by what a person does with them.
PROTOCOL_KEYS = frozenset({
    'action', 'allergy_dialogue', 'allowed_decisions', 'allowed_problem_ids', 'allowed_response_actions', 'allowed_source_scope',
    'current_episode', 'current_note_identity', 'data_kind', 'decision_instruction', 'diagnosis_coding_scope',
    'diagnosis_scope',
    'documentation_fact_instruction', 'ed_chart_as_of', 'ed_chart_interpretation', 'ed_clock_interpretation',
    'ed_order_scope', 'ed_prescribing_task', 'encounter_setting', 'evidence_use', 'fixed_allergy_history',
    'input_mode', 'instruction',
    'interview_scope', 'ips_on_demand', 'is_final_prefix', 'prescribing_scope', 'previous_review_index',
    'question_recipients', 'remaining_history_queries', 'remaining_interactions', 'remaining_note_revisions',
    'repeat_review', 'required_response', 'response_contract_version', 'review_context_policy',
    'review_followup', 'schema_correction', 'simulation_scope', 'soa_note_template', 'source_quote_required',
    'stage_of_visit', 'version', 'version_id',
    'work_continuation'})
# Pick lists and search indexes stand in for a hospital system's search box; using them is a look-up.
INTERFACE_KEYS = frozenset({
    'available_chart_sections', 'available_medication_names', 'catalogue_lookup', 'chart_search_receipts',
    'diagnosis_catalogue', 'documentation_facts', 'formulary_search', 'medication_name_search_results',
    'medication_rationale_sources', 'source_inventory'})
DIALOGUE_KEYS = frozenset({'conversation', 'transcript', 'question'})
PROSE_KEYS = frozenset({
    'answered_requests', 'clinical_addendum', 'clinical_brief', 'content', 'handoff', 'medication_name_advice',
    'pharmacist_return', 'physician_initial_medication_names', 'physician_initial_medications',
    'prescribing_clarifications', 'previous_draft', 'prior_signed_disposition',
    'prior_signed_medication_rationales', 'prior_signed_reason', 'returned_medication_names',
    'signed_disposition', 'signed_medication_names', 'signed_medication_rationales', 'signed_physician_reason'})
CHART_KEYS = frozenset({
    'clinical_context', 'consultation', 'current_ed_medication_activity', 'current_encounter_measurements',
    'demographics', 'ed_results', 'elicited_facts', 'hospital_history', 'opening_summary', 'patient_memory',
    'prescribing_record', 'recorded_problems', 'triage_record', 'unanswered_questions'})

# Fields inside a record that carry readable content, and fields that never do.
CONTENT_FIELDS = frozenset({
    'assessment', 'basis', 'comment', 'description', 'display', 'excerpt', 'finding', 'flag_raw', 'label',
    'lab_comment_raw', 'risk_flags', 'statement', 'unanswered_questions', 'unresolved',
    'name', 'plan', 'question', 'reason', 'record_label', 'recorded_reasons', 'summary', 'text', 'title', 'unit',
    'unit_raw',
    'value', 'value_raw'})
NUMERIC_FIELDS = frozenset({'value', 'value_raw'})
METADATA_FIELDS = frozenset({
    'action', 'as_of_offset_hours', 'available_at', 'available_at_ms', 'certainty', 'code', 'content_hash',
    'decision', 'detail_section', 'entry_count', 'evidence_id', 'expanded_record_count', 'fact_id', 'format',
    'id', 'loinc', 'next_offset', 'offset', 'page_size', 'phase', 'primary', 'problem_id', 'query',
    'query_section', 'record_id', 'record_ref', 'scope', 'section', 'sequence', 'shape_description', 'source',
    'source_kind', 'source_locator', 'source_ref', 'speaker_role', 'status', 'system', 'template', 'time',
    'time_origin', 'topic', 'total', 'total_count', 'unexpanded_count', 'version', 'view', 'view_type',
    'available_at', 'event_offset_hours', 'event_time_known', 'history_offset_origin', 'kind', 'observed_at',
    'queried_after_sequence', 'recorded_offset_hours', 'source_operation', 'source_section', 'stage',
    # Reading guidance that the chart view gives the model, not chart content.
    'access', 'age_status', 'attribution', 'clinical_interpretation', 'derived_time_rule', 'origin', 'instruction', 'local_raw_verification', 'meaning',
    'reading_guide', 'record_defaults_apply_to', 'time_basis', 'time.basis'})
# Containers whose contents qualify a record's time rather than state a finding.
METADATA_CONTAINERS = frozenset({'time', 'time_basis'})
# Lists of names under these suffixes are content: drug names, test names, report names.
NAME_LIST_SUFFIXES = ('names', 'tests', 'reports')
# Every field of a note's sections is content, whatever its heading.
CONTENT_CONTAINERS = frozenset({'sections'})

IDENTIFIER = re.compile(r'https?://\S+|\b[A-Za-z]{0,6}[-_]?[0-9a-f]{10,}\b')
WORD = re.compile(r"[A-Za-z0-9]+(?:['./\-][A-Za-z0-9]+)*")
KINDS = ('dialogue', 'reading_prose', 'reading_chart', 'writing', 'dictation', 'editing', 'lookup', 'entry',
         'decision')


def count_words(text):
    return len(WORD.findall(IDENTIFIER.sub(' ', text)))


def _normal(text):
    return ' '.join(text.split()).casefold()


def _readable(key, item, unknown, content=False):
    """The text a person reads in one field, or None. Unknown fields that hold prose are counted and
    reported, so that a new structure is never dropped silently."""
    if item is None or isinstance(item, bool):
        return None
    if isinstance(item, (int, float)):
        return str(item) if content or key in NUMERIC_FIELDS else None
    if not isinstance(item, str) or not item.strip():
        return None
    # Chart tables flatten nested fields with dots, e.g. time.recorded_offset_hours.
    last = (key or '').rsplit('.', 1)[-1]
    if key in METADATA_FIELDS or (last != key and (last in METADATA_FIELDS or key.split('.')[0] in METADATA_CONTAINERS)):
        return None
    if content or key in CONTENT_FIELDS or last in CONTENT_FIELDS or (key or '').endswith(NAME_LIST_SUFFIXES):
        return item.strip()
    if not (' ' in item.strip() and len(WORD.findall(item)) >= 2):
        return None
    unknown.add(key)
    return item.strip()


def _lines(text):
    return (line.strip() for line in text.splitlines() if line.strip())


def _all_text(value):
    """True when every leaf is a string: the shape of a note's sections, not of a chart's section index."""
    if isinstance(value, dict):
        return all(_all_text(item) for item in value.values())
    if isinstance(value, list):
        return all(_all_text(item) for item in value)
    return isinstance(value, str)


def text_units(value, unknown, key=None, content=False):
    """Readable units: one per line of free text, one per record of short fields."""
    if isinstance(value, list):
        for item in value:
            if isinstance(item, (dict, list)):
                yield from text_units(item, unknown, key, content)
            else:
                text = _readable(key, item, unknown, content)
                if text:
                    yield from _lines(text)
    elif isinstance(value, dict):
        if key in METADATA_CONTAINERS and not content:
            return
        if 'sections' in value and isinstance(value.get('text'), str):
            # An emergency-v2 note holds its sections and their rendering as text (soap_visit.render_note). It is
            # read, written or edited once, by its sections.
            value = {field: item for field, item in value.items() if field != 'text'}
        if {'common', 'columns', 'rows'} <= set(value):
            # A chart table: one record per row, each with the fields the rows share.
            for record in table_records(value):
                yield from text_units(record, unknown, key, content)
            return
        inner = content or (key in CONTENT_CONTAINERS and _all_text(value))
        row = []
        for field, item in value.items():
            if isinstance(item, (dict, list)):
                yield from text_units(item, unknown, field,
                                      inner or (field in CONTENT_CONTAINERS and _all_text(item)))
                continue
            text = _readable(field, item, unknown, inner)
            if text and '\n' in text:
                yield from _lines(text)
            elif text:
                row.append(text)
        if row:
            yield ' '.join(row)
    else:
        text = _readable(key, value, unknown, content)
        if text:
            yield from _lines(text)


def _words_of(units):
    return sum(count_words(unit) for unit in units)


def note_renderings(value):
    """The lines of every emergency-v2 note's rendered text in a value. Whoever reads or writes the note has seen
    them, so a later view of the same note as text alone is not new reading."""
    if isinstance(value, dict):
        if 'sections' in value and isinstance(value.get('text'), str):
            yield from _lines(value['text'])
        for item in value.values():
            if isinstance(item, (dict, list)):
                yield from note_renderings(item)
    elif isinstance(value, list):
        for item in value:
            yield from note_renderings(item)


def _field_texts(value, field):
    """Every string under a given field name, at any depth."""
    if isinstance(value, dict):
        for key, item in value.items():
            if key == field and isinstance(item, str):
                yield item
            else:
                yield from _field_texts(item, field)
    elif isinstance(value, list):
        for item in value:
            yield from _field_texts(item, field)


def _participants(transcript):
    phases = defaultdict(set)
    for row in transcript:
        phases[row.get('phase')].add(row.get('speaker_role'))
    return phases


def _dialogue(transcript):
    """Words and turns per dialogue phase. A turn is a run of one speaker's consecutive utterances."""
    phases = {}
    previous = {}
    for row in sorted(transcript, key=lambda r: r.get('sequence', 0)):
        phase = row.get('phase')
        item = phases.setdefault(phase, {'phase': phase, 'words': 0, 'turns': 0, 'utterances': 0,
                                         'speakers': set()})
        item['words'] += count_words(row.get('text') or '')
        item['utterances'] += 1
        item['speakers'].add(row.get('speaker_role'))
        if previous.get(phase) != row.get('speaker_role'):
            item['turns'] += 1
        previous[phase] = row.get('speaker_role')
    return [{**item, 'speakers': sorted(item['speakers'])} for item in phases.values()]


def workload(run):
    """Quantities of human and AI work in one run, action by action."""
    transcript = run.get('artifacts', {}).get('transcript') or []
    participants = _participants(transcript)
    known = defaultdict(set)
    unknown_keys, unknown_fields = set(), set()
    excluded = Counter()
    actions = []
    last_prescribing, last_lookup, charged_lookups = {}, {}, defaultdict(set)
    for row in transcript:
        for role in participants.get(row.get('phase'), ()):
            known[role].add(_normal(row.get('text') or ''))
    for call in sorted(run.get('calls') or [], key=lambda c: c.get('sequence', 0)):
        role = call.get('role')
        if call.get('status') != 'completed':
            excluded[call.get('status') or 'unknown'] += 1
            continue
        observation = call.get('observation') or {}
        response = call.get('response')
        action = observation.get('action')
        entry = {'sequence': call.get('sequence'), 'role': role, 'phase': call.get('phase'), 'action': action}
        if role in AI_ROLES:
            entry.update(kind='ai', waited=role in WAITED_AI_ROLES)
            actions.append(entry)
            continue
        if role not in HUMAN_ROLES:
            excluded['unknown_role'] += 1
            continue
        quantities = Counter()
        seen = known[role]
        lookup = observation.get('catalogue_lookup')
        if action in PRESCRIBING_ACTIONS and isinstance(lookup, dict) and role in last_prescribing:
            # A decision is one role's propose or sign phase. Its lookup lists every name looked up so far in
            # that decision, so a changed list is a new lookup, and the next decision starts a new list.
            decision = (role, call.get('phase'))
            marker = json.dumps(lookup, sort_keys=True, ensure_ascii=False)
            if last_lookup.get(decision) != marker:
                # The previous propose or sign call named drugs that had to be looked up: it was an
                # order-entry attempt, not a signature. Its entries become look-ups, and the disposition
                # reason is charged once, at the signature that follows.
                last_lookup[decision] = marker
                attempt = actions[last_prescribing[role]]
                if attempt['quantities'].get('entry'):
                    names = lookup.get('looked_up_names')
                    names = [n for n in names if isinstance(n, str)] if isinstance(names, list) else []
                    # An attempt is charged only the names that its own lookup added to the list.
                    charged = charged_lookups[decision]
                    fresh = [n for n in dict.fromkeys(names) if n not in charged]
                    charged.update(names)
                    attempt['quantities'].pop('writing', None)
                    entries = attempt['quantities'].pop('entry')
                    attempt['quantities']['lookup'] = attempt['quantities'].get('lookup', 0) + (len(fresh) or entries)
                    attempt['attempt'] = True
        for key, value in observation.items():
            if key in PROTOCOL_KEYS or key in INTERFACE_KEYS:
                continue
            if key in DIALOGUE_KEYS:
                rows = value if isinstance(value, list) else []
                for row in rows:
                    if not isinstance(row, dict):
                        continue
                    text = _normal(row.get('text') or '')
                    if role in participants.get(row.get('phase'), ()) or not text or text in seen:
                        continue
                    seen.add(text)
                    quantities['reading_prose'] += count_words(row.get('text') or '')
                continue
            if key not in PROSE_KEYS and key not in CHART_KEYS:
                unknown_keys.add(key)
            kind = 'reading_prose' if key in PROSE_KEYS else 'reading_chart'
            # A classified key that holds plain text is content as a whole.
            for unit in text_units(value, unknown_fields, key, content=isinstance(value, str)):
                normal = _normal(unit)
                if normal and normal not in seen:
                    seen.add(normal)
                    quantities[kind] += count_words(unit)
            seen.update(_normal(line) for line in note_renderings(value))
        if role == 'patient':
            # The patient's time is the dialogue; reading its own memory is not work.
            quantities.clear()
        elif isinstance(response, dict):
            quantities['decision'] += 1
            reply = response.get('action')
            if reply in LOOKUP_ACTIONS:
                queries = response.get('queries')
                quantities['lookup'] += len(queries) if isinstance(queries, list) and queries else 1
            elif action == 'document' and isinstance(response.get('content'), dict):
                quantities['writing'] += _words_of(text_units(response['content'], set()))
            elif action == 'finalize_note' and response.get('decision') == 'revise':
                before = {_normal(u) for u in text_units(observation.get('content') or {}, set())}
                after = [u for u in text_units(response.get('content') or {}, set()) if _normal(u) not in before]
                quantities['editing'] += _words_of(after)
            elif action in DICTATION_ACTIONS:
                quantities['dictation'] += _words_of(text_units(response.get('content') or {}, set()))
            elif action == 'record_diagnosis' and isinstance(response.get('diagnoses'), list):
                quantities['entry'] += len(response['diagnoses'])
                written = [response.get('assessment'), response.get('plan'),
                           *_field_texts({k: v for k, v in response.items() if k != 'diagnoses'}, 'basis')]
                quantities['writing'] += sum(count_words(t) for t in written if isinstance(t, str))
            elif action in PRESCRIBING_ACTIONS and isinstance(response.get('medications'), list):
                # Per-drug rationales are a study construct that no hospital record keeps; only the
                # disposition reason reaches the locked note.
                quantities['entry'] += len(response['medications'])
                disposition = response.get('disposition')
                if isinstance(disposition, dict) and isinstance(disposition.get('reason'), str):
                    quantities['writing'] += count_words(disposition['reason'])
            elif role == 'pharmacist' and isinstance(response.get('reason'), str):
                quantities['writing'] += count_words(response['reason'])
        if isinstance(response, (dict, list)):
            seen.update(_normal(u) for u in (*text_units(response, set()), *note_renderings(response)))
        entry.update(kind='human', quantities=dict(quantities))
        if action in PRESCRIBING_ACTIONS and role != 'patient':
            last_prescribing[role] = len(actions)
        actions.append(entry)
    return {'run_id': run.get('run_id'), 'case_id': run.get('case_id'), 'group': run.get('group'),
            'config_id': run.get('config_id'),
            'scenario_design': run.get('scenario_design'), 'status': run.get('status'),
            'prescribing_diagnosis': run.get('prescribing_diagnosis'), 'workflow': workflow_of(run),
            'dialogue': _dialogue(transcript), 'actions': actions, 'excluded_calls': dict(excluded),
            'unclassified': {'keys': sorted(unknown_keys), 'fields': sorted(unknown_fields)},
            'default_timing': default_timing(run)}


def workflow_of(run):
    conditions = run.get('conditions') or {}
    try:
        return tuple(conditions[task]['workflow'] for task in WORKFLOWS)
    except (KeyError, TypeError):
        return None


def default_timing(run):
    """Seconds charged by the emergency-v1 constants (clinical.DEFAULT_TIMING), by role."""
    totals = Counter()
    for activity in run.get('activities') or []:
        totals[activity['role']] += activity['active_seconds']
    return dict(totals)


def load_parameters(path):
    data = json.loads(Path(path).read_text(encoding='utf-8'))
    params = data['parameters']
    for name, spec in params.items():
        if not spec['low'] <= spec['value'] <= spec['high']:
            raise ValueError(f'{name}: value outside its range')
    return data


def central(parameters):
    return {name: spec['value'] for name, spec in parameters['parameters'].items()}


def draw(parameters, rng):
    return {name: rng.triangular(spec['low'], spec['high'], spec['value'])
            for name, spec in parameters['parameters'].items()}


def seconds_of(kind, amount, p):
    """Seconds for one quantity of human work."""
    return {
        'reading_prose': amount * 60 / p['prose_reading_words_per_minute'],
        'reading_chart': amount * 60 / p['chart_reading_words_per_minute'],
        'writing': amount * 60 / p['writing_words_per_minute'],
        'editing': amount * 60 / p['writing_words_per_minute'],
        'dictation': amount * 60 / p['monologue_words_per_minute'],
        'lookup': amount * p['lookup_seconds'],
        'entry': amount * p['entry_seconds'],
        'decision': amount * p['decision_seconds'],
    }[kind]


def price(load, p, *, timeline=False):
    """Seconds per actor and per kind of work. Actions follow call order; each dialogue phase is placed
    before the first call made in that phase. Elapsed time assumes no overlap within the encounter."""
    physician, pharmacist = Counter(), Counter()
    patient = 0.0
    waiting = 0.0
    entries = []
    dialogue = {item['phase']: item for item in load['dialogue']}
    placed = set()
    clock = 0.0

    def add(entry, seconds):
        nonlocal clock
        if timeline:
            entries.append({**entry, 'start': round(clock, 2), 'end': round(clock + seconds, 2)})
        clock += seconds

    def place_dialogue(phase):
        nonlocal patient
        item = dialogue.get(phase)
        if item is None or phase in placed:
            return
        placed.add(phase)
        seconds = item['words'] * p['dialogue_seconds_per_word'] + item['turns'] * p['dialogue_seconds_per_turn']
        if 'doctor' in item['speakers']:
            physician['dialogue'] += seconds
        if 'patient' in item['speakers']:
            patient += seconds
        add({'kind': 'dialogue', 'phase': phase, 'actors': [r for r in item['speakers'] if r in HUMAN_ROLES],
             'words': item['words'], 'turns': item['turns']}, seconds)

    for action in load['actions']:
        place_dialogue(action['phase'])
        if action['kind'] == 'ai':
            seconds = p['ai_latency_seconds']
            if action['waited']:
                waiting += seconds
            add({'kind': 'ai', 'role': action['role'], 'action': action['action'], 'sequence': action['sequence'],
                 'physician_waits': action['waited']}, seconds)
            continue
        if action['role'] == 'patient':
            continue
        target = physician if action['role'] == 'doctor' else pharmacist
        seconds = 0.0
        for kind, amount in action['quantities'].items():
            spent = seconds_of(kind, amount, p)
            target[kind] += spent
            seconds += spent
        add({'kind': 'human', 'role': action['role'], 'action': action['action'], 'sequence': action['sequence'],
             'quantities': action['quantities']}, seconds)
    for phase in dialogue:
        place_dialogue(phase)
    result = {
        'physician_active_seconds': sum(physician.values()),
        'physician_seconds_by_kind': {kind: physician.get(kind, 0.0) for kind in KINDS},
        'physician_waiting_ai_seconds': waiting,
        'patient_seconds': patient,
        'pharmacist_seconds': sum(pharmacist.values()),
        'elapsed_seconds': clock,
        'audit_log_proxy_seconds': {
            'documentation': physician['writing'] + physician['editing'],
            'record_review': physician['reading_chart'] + physician['reading_prose'] + physician['lookup'],
            'order_entry': physician['entry']},
    }
    if timeline:
        result['timeline'] = entries
    return result


def quantities(load):
    totals = Counter()
    for action in load['actions']:
        if action['kind'] == 'human' and action['role'] == 'doctor':
            totals.update(action['quantities'])
    return {**{kind: totals.get(kind, 0) for kind in KINDS if kind != 'dialogue'},
            'dialogue_words': sum(d['words'] for d in load['dialogue'] if 'doctor' in d['speakers']),
            'dialogue_turns': sum(d['turns'] for d in load['dialogue'] if 'doctor' in d['speakers']),
            'ai_calls': sum(a['kind'] == 'ai' for a in load['actions'])}


def summarize(load, parameters):
    p = central(parameters)
    priced = price(load, p, timeline=True)
    return {key: load[key] for key in ('run_id', 'case_id', 'group', 'config_id', 'scenario_design', 'status',
                                       'prescribing_diagnosis', 'excluded_calls', 'unclassified',
                                       'default_timing')} | {
        'workflow': list(load['workflow']) if load['workflow'] else None,
        'timing_source': TIMING_SOURCE, 'reconstruction': VERSION,
        'physician_quantities': quantities(load), **priced}


def _quantile(values, q):
    values = sorted(values)
    return values[min(len(values) - 1, max(0, round(q * (len(values) - 1))))]


def contrasts(loads, parameters, *, draws=1000, seed=0):
    """Within-case factor contrasts of physician active time, under the constants and the reconstruction.

    A contrast compares two levels of one factor among runs of the same case, design and setting that
    share the other two factors. Cases weigh equally. Each draw takes one parameter set for every run.
    When every disease group holds at least two contributing cases, each draw also resamples cases within
    groups, as the study's stratified bootstrap does; otherwise the interval covers parameters only."""
    groups = defaultdict(dict)
    strata = {}
    for load in loads:
        if load['status'] == 'completed' and load['workflow']:
            key = (load['case_id'], load['scenario_design'], load['prescribing_diagnosis'])
            groups[key][load['workflow']] = load
            strata[key] = load.get('group')
    rng = random.Random(seed)
    parameter_draws = [central(parameters)] + [draw(parameters, rng) for _ in range(draws)]
    case_keys = sorted(groups, key=str)
    priced = {key: {wf: [price(load, p)['physician_active_seconds'] for p in parameter_draws]
                    for wf, load in groups[key].items()} for key in case_keys}
    default = {key: {wf: load['default_timing'].get('doctor', 0.0) for wf, load in groups[key].items()}
               for key in case_keys}
    tasks = list(WORKFLOWS)
    results = []
    for index, task in enumerate(tasks):
        levels = WORKFLOWS[task]
        for a in range(len(levels)):
            for b in range(a + 1, len(levels)):
                per_case = {}
                for key in case_keys:
                    runs = groups[key]
                    pairs = []
                    for wf in runs:
                        if wf[index] != levels[a]:
                            continue
                        other = wf[:index] + (levels[b],) + wf[index + 1:]
                        if other in runs:
                            pairs.append((wf, other))
                    if pairs:
                        per_case[key] = pairs
                if not per_case:
                    continue
                cases = sorted(per_case, key=str)

                def case_diff(key, values):
                    return statistics.fmean(values[key][o] - values[key][w] for w, o in per_case[key])

                default_diff = statistics.fmean(case_diff(k, default) for k in cases)
                central_diff = statistics.fmean(
                    statistics.fmean(priced[k][o][0] - priced[k][w][0] for w, o in per_case[k]) for k in cases)
                by_stratum = defaultdict(list)
                for k in cases:
                    by_stratum[strata[k]].append(k)
                resample = all(len(members) >= 2 for members in by_stratum.values())
                diffs = []
                for d in range(1, len(parameter_draws)):
                    sample = cases if not resample else [
                        members[rng.randrange(len(members))]
                        for members in by_stratum.values() for _ in members]
                    diffs.append(statistics.fmean(
                        statistics.fmean(priced[k][o][d] - priced[k][w][d] for w, o in per_case[k])
                        for k in sample))
                sign = (central_diff > 0) - (central_diff < 0)
                default_sign = (default_diff > 0) - (default_diff < 0)
                results.append({
                    'factor': task, 'from': levels[a], 'to': levels[b], 'cases': len(cases),
                    'pairs': sum(len(v) for v in per_case.values()),
                    'default_timing_seconds': round(default_diff, 2),
                    'reconstructed_seconds': round(central_diff, 2),
                    'interval_95': [round(_quantile(diffs, 0.025), 2), round(_quantile(diffs, 0.975), 2)],
                    'share_of_draws_with_same_sign': round(
                        sum(((x > 0) - (x < 0)) == sign for x in diffs) / len(diffs), 3) if diffs else None,
                    'sign_agrees_with_default_timing': sign == default_sign,
                    'uncertainty': 'parameters_and_cases_within_groups' if resample else 'parameters_only',
                })
    return {'draws': draws, 'seed': seed, 'contrasts': results}


def baseline_calibration(summaries):
    """Reconstructed audit-log categories for the unassisted workflow, beside the ED audit-log medians."""
    baseline = [s for s in summaries if s['workflow'] and set(s['workflow']) <= BASELINES
                and s['status'] == 'completed']
    if not baseline:
        return None
    return {
        'runs': len(baseline),
        'reconstructed_median_minutes': {
            key: round(statistics.median(s['audit_log_proxy_seconds'][key] for s in baseline) / 60, 2)
            for key in ('documentation', 'record_review', 'order_entry')},
        'audit_log_median_minutes': {'documentation': 3.72, 'record_review': 1.05, 'order_entry': 0.60},
        'audit_log_source': 'Iscoe et al. 2024, JAMA Netw Open 7(8):e2427389; attending EHR time per encounter',
    }


def run_files(paths):
    for path in map(Path, paths):
        if path.is_dir():
            yield from sorted({*path.rglob('run.json'), *path.rglob('*.run.json')})
        else:
            yield path


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__.split('\n\n')[0])
    parser.add_argument('runs', nargs='+', help='run.json files or folders')
    parser.add_argument('--parameters', default=str(Path(__file__).resolve().parents[1] / 'config'
                                                    / 'timing_parameters.json'))
    parser.add_argument('--draws', type=int, default=1000)
    parser.add_argument('--seed', type=int, default=0)
    parser.add_argument('--output', type=Path, required=True)
    args = parser.parse_args(argv)
    parameters = load_parameters(args.parameters)
    loads, seen = [], set()
    for path in run_files(args.runs):
        run = json.loads(path.read_text(encoding='utf-8'))
        if run.get('run_id') in seen:
            continue
        seen.add(run.get('run_id'))
        loads.append(workload(run))
    summaries = [summarize(load, parameters) for load in loads]
    result = {'reconstruction': VERSION, 'parameters': parameters, 'runs': summaries,
              'baseline_calibration': baseline_calibration(summaries),
              **contrasts(loads, parameters, draws=args.draws, seed=args.seed)}
    args.output.write_text(json.dumps(result, ensure_ascii=False, indent=1) + '\n', encoding='utf-8')
    unclassified = sorted({k for s in summaries for k in s['unclassified']['keys']})
    print(json.dumps({'runs': len(summaries), 'contrasts': len(result['contrasts']),
                      'unclassified_keys': unclassified}, indent=1))
    return result


if __name__ == '__main__':
    main()
