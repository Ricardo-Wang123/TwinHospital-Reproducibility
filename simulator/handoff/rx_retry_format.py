"""Structured corrections for rejected technical outputs in a resumed local encounter."""

from collections import Counter, defaultdict
from functools import lru_cache
import json
import string

from sandbox.experiments.linked import ollama
from sandbox.experiments.linked.formulary_search import terms


def correction(reason, observation, rejected, fallback, previous_queries=(), previous_pages=()):
    action = observation.get('action')
    if (reason == 'model_output_contract_invalid' and action == 'prepare_consultation'
            and observation.get('source_quote_required') and fact_ids(observation)):
        return {'mode': 'intake_receipt',
                'instruction': 'Select the exact ID of one fact you read in the supplied handoff. '
                               'The interface resolves your selected ID to its recorded text.'}
    if reason == 'repeated_history_lookup' and action == 'choose_ed_destination':
        history = observation['clinical_context']['hospital_history']
        feedback = history.get('last_query_feedback') or {}
        answered = []
        for query in (*previous_queries, rejected):
            if query.get('section') and str(query.get('term') or '').strip():
                item = {k:query[k] for k in ('section','term','offset','encounter_key') if k in query}
                if item not in answered:
                    answered.append(item)
        if not answered:
            return fallback
        directory = history.get('ed_diagnostic_directory') or {}
        return {'mode': 'answered_chart_query',
                'instruction': 'Register your final ED destination using the available evidence. '
                    'If ready, put code first (admit or discharge), then action ed_disposition. '
                    'Only if a different missing fact would change the decision, put its search term first. '
                    'An unavailable result remains unknown. The chart already answered the listed requests.',
                'answered_requests': answered,
                'last_chart_feedback': {k: feedback[k] for k in
                    ('section', 'status', 'next_offset', 'returned_count', 'instruction') if k in feedback},
                'released_sections': directory.get('released_sections', []),
                'available_tests_by_section': {s:names for s,names in directory.get('tests_by_section', {}).items()
                                              if s in directory.get('released_sections', [])}}
    if (reason == 'repeated_formulary_lookup' and action in ('sign_medication_names', 'propose_medication_names')
            and observation.get('names_only_response')):
        searched = {(q.strip().casefold(), lookup.get('offset',0)) for lookup in (*previous_queries,rejected)
                    if lookup.get('action') == 'search_formulary' for q in lookup.get('queries',[]) if q.strip()}
        if not searched:
            return fallback
        pages = {(p['query'].strip().casefold(),p['offset']):{k:p[k] for k in ('query','offset','page_size','total')}
                 for p in (*previous_pages,*observation.get('medication_name_search_results',[]))}
        return {'mode': 'literal_catalogue_lookup',
                'instruction': 'This step selects medication names. When ready, give medication_names first '
                    'and the requested action. The medication catalogue accepts literal drug names or '
                    'name fragments. Lab tests, indications and diagnoses belong to the clinical record. '
                    'If a further drug lookup is needed, select a different name, name fragment, or available page.',
                'answered_catalogue_pages': [{'term':q,'offset':off} for q,off in sorted(searched | set(pages))],
                'page_summaries': list(pages.values())}
    return fallback


def fact_ids(observation):
    facts = observation.get('handoff', {}).get('facts', [])
    counts = Counter(f.get('fact_id') for f in facts)
    return [f['fact_id'] for f in facts if f.get('fact_id') and counts[f['fact_id']] == 1
            and isinstance(f.get('value'), str) and f['value'].strip()]


@lru_cache(maxsize=1)
def catalogue_terms(directory):
    words = {w for name in directory.orderable_names for w in terms(name)}
    whole = {name.strip().casefold() for name in directory.orderable_names if 0 < len(name.strip()) <= 120 and terms(name)}
    return sorted(whole | words | {word[:3] for word in words})


def other_keywords(words):
    """Use finite JSON fields; exclude the normalized keywords already returned in this scope."""
    alphabet = string.ascii_letters + string.digits + ' .,_/+%():#=-'
    def character_class(chars):
        return '[' + ''.join(('\\' + c if c in '\\^-]' else c) for c in chars) + ']'
    safe = character_class(alphabet)
    def alternative(tails):
        remaining = len(tails[0]) - 1
        children = defaultdict(list)
        for word in tails:
            children[word[0]].append(word[1:])
        unused = [c for c in alphabet if c.casefold() not in children]
        branches = []
        if unused:
            branches.append(character_class(unused) + (safe + '{' + str(remaining) + '}' if remaining else ''))
        if remaining:
            for initial, suffixes in children.items():
                chars = [c for c in alphabet if c.casefold() == initial]
                if chars:
                    suffix = alternative(suffixes)
                    if suffix:
                        branches.append(character_class(chars) + suffix)
        return '(' + '|'.join(branches) + ')' if branches else None
    by_length = defaultdict(list)
    for word in sorted(set(words)):
        if 0 < len(word) <= 128:
            by_length[len(word)].append(word)
    lower = 1
    for n in sorted(by_length):
        if lower < n:
            yield {'type':'string', 'minLength':lower, 'maxLength':n-1}
        expression = alternative(by_length[n])
        if expression:
            yield {'type':'string', 'pattern':'^' + expression + '$'}
        lower = n+1
    if lower <= 128:
        yield {'type':'string', 'minLength':lower, 'maxLength':128}


def visible_encounters(value):
    if isinstance(value, dict):
        for key, child in value.items():
            if key in ('encounter_ref', 'source_encounter_ref') and isinstance(child, str) and child:
                yield child
            else:
                yield from visible_encounters(child)
    elif isinstance(value, list):
        for child in value:
            yield from visible_encounters(child)


def chart_format(observation, feedback):
    # Put the actual disposition or the missing term first, not the verb of the rejected tool call.
    decision = ollama.closed_object({'code': {'enum': ['admit', 'discharge']},
                                     'action': {'enum': ['ed_disposition']}})
    if observation.get('choice_required'):
        return decision
    history = observation['clinical_context']['hospital_history']
    tried = {(q['section'], q['term'].strip().casefold(), q.get('offset',0), q.get('encounter_key'))
             for q in feedback['answered_requests']}
    sections = sorted({s for s,_,_,_ in tried} | set(history.get('initial_view',{}).get('sections',{}))
                      | set(feedback['released_sections']))
    keys = sorted(set(visible_encounters(history)) | {key for *_, key in tried if key})
    def lookup(sections, term, offset, encounters):
        fields = {'term':term, 'section':{'enum':sections}, 'offset':{'enum':[offset]},
                  'limit':{'enum':list(range(1,21))}, 'action':{'enum':['read_history']}}
        if encounters:
            fields['encounter_key'] = {'enum':encounters}
        return ollama.closed_object(fields)
    alternatives = [decision]
    groups = defaultdict(list)
    for key in [None, *keys]:
        same_terms = defaultdict(list)
        for section in sections:
            if key and section.startswith(('ed_', 'current_')):
                continue
            excluded = tuple(sorted(term for s,term,offset,k in tried if (s,offset,k)==(section,0,key)))
            same_terms[excluded].append(section)
        for excluded, group in same_terms.items():
            groups[(tuple(group),excluded,key is None)].append(key)
    for (group, excluded, unscoped), scopes in groups.items():
        for rule in other_keywords(excluded):
            alternatives.append(lookup(list(group), rule, 0, [] if unscoped else scopes))
    # A different page of an earlier search is available only when the chart actually supplied a cursor.
    cursors = set()
    for entry in history.get('queried_pages',[]):
        page = entry.get('page',{})
        selection = page.get('selection') or {}
        if page.get('section') and selection.get('term') and type(page.get('next_offset')) is int:
            cursors.add((page['section'],selection['term'],page['next_offset'],selection.get('encounter_key')))
    last = feedback['answered_requests'][-1]
    status = feedback['last_chart_feedback']
    if status.get('section') == last['section'] and type(status.get('next_offset')) is int:
        cursors.add((last['section'],last['term'],status['next_offset'],last.get('encounter_key')))
    for section,term,offset,key in sorted(cursors, key=str):
        if offset > 0 and (section,term.strip().casefold(),offset,key) not in tried:
            alternatives.append(lookup([section], {'enum':[term]}, offset, [key] if key else []))
    return {'oneOf': alternatives}


def catalogue_format(observation, feedback, base, directory):
    if directory is None or len(directory.orderable_names) != observation['formulary_search']['orderable_names']:
        raise ValueError('Technical lookup requires the encounter’s verified shared catalogue')
    options = base.get('oneOf', [base])
    options = [o for o in options if o.get('properties', {}).get('action', {}).get('enum') != ['search_formulary']]
    for option in options:
        props = option.get('properties',{})
        if 'medication_names' in props:
            option['properties'] = {'medication_names':props['medication_names'], **props}
            option['required'] = ['medication_names', *(field for field in option['required'] if field!='medication_names')]
    pages = feedback['page_summaries']
    returned = {(p['term'],p['offset']) for p in feedback['answered_catalogue_pages']}
    # All offered lookup terms match a real name in the complete common catalogue.
    fresh = [word for word in catalogue_terms(directory) if (word,0) not in returned]
    if fresh:
        options.append(ollama.closed_object({'queries': {'type': 'array', 'minItems': 1, 'maxItems': 1, 'items': {'enum': fresh}},
            'action': {'enum': ['search_formulary']}, 'offset': {'enum': [0]}}, ['queries','action']))
    for p in pages:
        offset = p['offset'] + p['page_size']
        if offset < p['total'] and (p['query'].strip().casefold(),offset) not in returned:
            options.append(ollama.closed_object({'queries': {'type': 'array', 'minItems': 1, 'maxItems': 1,
                'items': {'enum': [p['query']]}}, 'offset': {'enum': [offset]}, 'action': {'enum': ['search_formulary']}}))
    if not options:
        raise ValueError('No valid independent catalogue action available')
    return options[0] if len(options) == 1 else {'oneOf': options}


def response_format(messages, base_format, directory):
    user = next((m['content'] for m in reversed(messages) if m['role'] == 'user'), '')
    observation = json.loads(user) if user.startswith('{') else {}
    feedback = observation.get('technical_retry_feedback')
    if isinstance(feedback, dict):
        if feedback.get('mode') == 'intake_receipt':
            return ollama.closed_object({'action': {'enum': ['report_read']},
                                         'evidence_fact_id': {'enum': fact_ids(observation)}})
        if feedback.get('mode') == 'answered_chart_query':
            return chart_format(observation, feedback)
        if feedback.get('mode') == 'literal_catalogue_lookup':
            return catalogue_format(observation, feedback, base_format(messages), directory)
    return base_format(messages)
