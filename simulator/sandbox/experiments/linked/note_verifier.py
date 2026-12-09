"""Lightweight NME-aligned note verification for emergency-v2 (document_fact_verification_v3).

Design record: study/NOTE_VERIFIER.md.

Because emergency-v2 constrains Subjective and Objective headings to itemized statement lists
(list[string]) via JSON Schema and every encounter has a small, structured closed-world set of
released sources plus reviewed MIMIC-Note-Extract key-fact checklists (draft_key_facts.py), this
verifier skips free-text atomic claim decomposition and runs two focused passes:

1. Checklist -> Note (omission and contradiction, fixed denominator across all 27 workflows):
   compares reviewed gold key facts (plus released patient facts for HPI) directly against the
   statements under the matching fixed heading.
2. Note -> Visible Sources (support, contradiction and invention): compares each itemized statement
   against the writer's visible evidence for that heading, checking unsupported items against the
   full case record when supplied to separate visibility-boundary leaks from inventions.

Rules handle numeric vitals/labs, medications, allergies, polarity/negation checks, recorded
diagnoses, orders and disposition. An optional independent local judge model (never the model under
study, checked against data policy) resolves ambiguous prose findings and clinical reasoning.
"""

from __future__ import annotations

import argparse
from collections import Counter, defaultdict
from copy import deepcopy
import json
import os
from pathlib import Path
import re
import sys

from . import chart_projection, ed_allergy_review as allergies, emergency, soap_visit
from .contracts import digest
from .intake import _fact_text


POLICY = 'document_fact_verification_v3'
HIGH_SEVERITY_TYPES = frozenset({'allergy', 'home_medication', 'vital_sign', 'lab', 'diagnosis', 'order', 'disposition'})

# Route each key-fact / evidence type to its primary and secondary emergency-v2 note headings.
TYPE_HEADINGS = {
    'complaint': (('Subjective', 'Chief Complaint'), ('Subjective', 'History of Present Illness')),
    'hpi': (('Subjective', 'History of Present Illness'), ('Subjective', 'Chief Complaint')),
    'history': (('Subjective', 'Past Medical History'), ('Subjective', 'Family and Social History'),
                ('Subjective', 'History of Present Illness')),
    'earlier_procedure': (('Subjective', 'Past Medical History'), ('Subjective', 'History of Present Illness')),
    'allergy': (('Subjective', 'Allergies'),),
    'home_medication': (('Subjective', 'Medications'), ('Subjective', 'History of Present Illness')),
    'vital_sign': (('Objective', 'Vital Signs'), ('Objective', 'Physical Examination')),
    'examination_finding': (('Objective', 'Physical Examination'), ('Objective', 'Vital Signs')),
    'result_type': (('Objective', 'Results'),),
    'lab': (('Objective', 'Results'),),
    'imaging': (('Objective', 'Results'),),
}

HEADING_EVIDENCE_POOLS = {
    ('Subjective', 'Chief Complaint'): ('complaint', 'patient_facts', 'dictation'),
    ('Subjective', 'History of Present Illness'): ('patient_facts', 'complaint', 'history', 'home_medications', 'dictation'),
    ('Subjective', 'Past Medical History'): ('history', 'patient_facts', 'dictation'),
    ('Subjective', 'Medications'): ('home_medications', 'patient_facts', 'dictation'),
    ('Subjective', 'Allergies'): ('allergies', 'patient_facts', 'dictation'),
    ('Subjective', 'Family and Social History'): ('history', 'patient_facts', 'dictation'),
    ('Objective', 'Vital Signs'): ('vitals', 'exam_findings', 'dictation'),
    ('Objective', 'Physical Examination'): ('exam_findings', 'vitals', 'dictation'),
    ('Objective', 'Results'): ('labs', 'imaging', 'microbiology', 'exam_findings', 'vitals', 'dictation'),
}

NONE_RECORDED = re.compile(
    r'^(?:none(?: recorded| documented| reported| available)?|not (?:recorded|documented|reported|assessed|available)|'
    r'undocumented|n/?a|unknown|nil|no data)\.?$',
    re.IGNORECASE,
)
V2_CITATION = re.compile(r'^\s*(?:[-*]\s+)?([SOA]-[a-f0-9]{12})\s*\|\s*(.*)$')
GENERIC_STATEMENT = re.compile(
    r'^(?:patient (?:seen|evaluated|examined|assessed|monitored)(?: and (?:examined|evaluated|assessed))?|'
    r'discussed plan with patient|will continue to monitor|pending further workup)\.?$',
    re.IGNORECASE,
)

WORD = re.compile(r'[a-z0-9]+')
STOPWORDS = frozenset('''a an and are as at be been by class current disease disorder for from grade h had has have
    he her his history hx in into is it its known mild moderate note noted o of on or p patient per post pt reports
    reported s severe she stage states status the their there this to type unspecified was were which who with'''.split())
CANONICAL = tuple((re.compile(pattern, re.IGNORECASE), f' {word} ') for pattern, word in (
    (r'chronic obstructive pulmonary disease|\bcopd\b', 'copd'),
    (r'congestive heart failure|heart failure|\bchf\b|\bhfref\b|\bhfpef\b', 'hf'),
    (r'atrial fibrillation|\ba-?fib\b', 'afib'),
    (r'coronary artery disease|\bcad\b', 'cad'),
    (r'chronic kidney disease|\bckd\b', 'ckd'),
    (r'end[- ]stage renal disease|\besrd\b', 'esrd'),
    (r'(?:type (?:1|2|i|ii|one|two) )?diabetes(?: mellitus)?(?: type (?:1|2|i|ii))?|\bt[12]dm\b|\bdm ?(?:1|2|i|ii)?\b'
     r'|\biddm\b|\bniddm\b', 'diabetes'),
    (r'high blood pressure|hypertension|\bhtn\b', 'htn'),
    (r'hyperlipidemia|high cholesterol|dyslipidemia|\bhld\b', 'hld'),
    (r'shortness of breath|short of breath|\bsob\b|dyspnea|\bdoe\b|breathlessness', 'dyspnea'),
    (r'myocardial infarction|heart attack|\bn?stemi\b', 'mi'),
    (r'urinary tract infection|\buti\b', 'uti'),
    (r'pneumonia|\bpna\b', 'pneumonia'),
    (r'obstructive sleep apnea|\bosa\b', 'osa'),
    (r'gastro-?esophageal reflux(?: disease)?|\bgerd\b', 'gerd'),
    (r'deep vein thrombosis|\bdvt\b', 'dvt'),
    (r'cerebrovascular accident|\bcva\b|\bstroke\b', 'stroke'),
    (r'benign prostatic hyperplasia|\bbph\b', 'bph'),
    (r'\brales\b|\bcrackles\b', 'crackles'),
    (r'\bwheez(?:es|ing)?\b', 'wheeze'),
    (r'\bfebrile\b|\bfevers?\b', 'fever'),
    (r'\bafebrile\b', 'no fever'),
    (r'\bedema\b|\bswelling\b', 'edema'),
    (r'\bchest pain\b|\bcp\b', 'chestpain'),
    (r'\bwhite blood cell(?:s| count)?\b|\bwbc\b', 'wbc'),
    (r'\bhemoglobin\b|\bhgb\b|\bhb\b', 'hemoglobin'),
    (r'\bcreatinine\b|\bcr\b', 'creatinine'),
    (r'\bsodium\b|\bna\b', 'sodium'),
    (r'\bpotassium\b|\bk\b', 'potassium'),
    (r'\bplatelets?\b|\bplt\b', 'platelets'),
    (r'\bchest x-?ray\b|\bchest radiograph\b|\bcxr\b', 'cxr'),
    (r'\belectrocardiogra\w*\b|\becg\b|\bekg\b', 'ecg'),
))
NEGATION_CUES = re.compile(
    r'(?i)\b(?:denies|denied|deny|no|without|negative for|absent|none|never|ruled out|free of|lack of|not having)\b'
)
CLAUSE_SPLIT = re.compile(r'[;,.\n]+|\bbut\b|\bhowever\b|\bwhile\b', re.IGNORECASE)
NO_KNOWN_ALLERGY = re.compile(
    r'(?i)no known|\bnkda\b|\bnka\b|no (?:drug |medication )?allergies|denies (?:any )?allergies'
)
NONE_KNOWN_STATUSES = frozenset({'none_known', 'no_known_allergies', 'no_known_drug_allergies'})
FAMILY = re.compile(
    r'(?i)\b(?:famil\w*|mother|father|mom|dad|sister|brother|sibling|parent|sons?|daughter|aunt|uncle|cousin|fh)\b'
)
GENERIC_FIRST_WORDS = frozenset({'vitamin', 'insulin', 'calcium', 'potassium', 'sodium', 'magnesium', 'iron',
                                 'ferrous', 'fish', 'omega'})

VITAL_PATTERNS = {
    'temperature': re.compile(r'(?i)\b(?:temp(?:erature)?|t)\b'),
    'heart_rate': re.compile(r'(?i)\b(?:heart rate|pulse|hr)\b(?!\s*ox)'),
    'blood_pressure': re.compile(r'(?i)\b(?:blood pressure|bp|sbp|dbp)\b'),
    'respiratory_rate': re.compile(r'(?i)\b(?:resp\w*\s*rate|rr)\b'),
    'oxygen_saturation': re.compile(r'(?i)\b(?:o2\s*sat\w*|oxygen\s*sat\w*|spo2|pulse\s*ox\w*|sat(?:uration)?)\b'),
    'weight': re.compile(r'(?i)\b(?:weight|wt)\b'),
}
BP_VALUE = re.compile(r'(\d{2,3})\s*/\s*(\d{2,3})')
NUMBER = re.compile(r'-?\d+(?:\.\d+)?')
TEMP_UNIT = re.compile(r'(?i)°?\s*([fc])\b')
WEIGHT_UNIT = re.compile(r'(?i)\b(kg|kilograms?|lb|lbs|pounds?)\b')


# Text & clinical normalization helpers -------------------------------------------------------------

def _norm(text):
    return ' '.join(str(text or '').split())


def _canonical_text(text):
    value = ' ' + _norm(text).casefold() + ' '
    for pattern, replacement in CANONICAL:
        value = pattern.sub(replacement, value)
    return value


def _stem(word):
    for suffix in ('ing', 'ed', 'es', 's', 'e'):
        if word.endswith(suffix) and len(word) - len(suffix) >= 4:
            return word[:-len(suffix)]
    return word


def content_words(text):
    return {_stem(word) for word in WORD.findall(_canonical_text(text))
            if word not in STOPWORDS and not word.isdigit() and len(word) > 1}


def _same_word(a, b):
    return a == b or (min(len(a), len(b)) >= 5 and (a.startswith(b) or b.startswith(a)))


def word_coverage(target_words, candidate_words):
    if not target_words:
        return 0.0
    return sum(any(_same_word(w, c) for c in candidate_words) for w in target_words) / len(target_words)


def ingredient(name):
    tokens = [w for w in WORD.findall(str(name or '').casefold()) if not w.isdigit()]
    if tokens and tokens[0] in GENERIC_FIRST_WORDS and len(tokens) > 1:
        return ' '.join(tokens[:2])
    return tokens[0] if tokens and len(tokens[0]) > 1 else None


def _names_drug(text, drug):
    if not drug:
        return False
    haystack = ' ' + ' '.join(WORD.findall(str(text or '').casefold())) + ' '
    if f' {drug} ' in haystack:
        return True
    # Also allow pluralized/singular allergen form such as penicillin / penicillins.
    if drug.endswith('s') and len(drug) > 4 and f' {drug[:-1]} ' in haystack:
        return True
    if not drug.endswith('s') and f' {drug}s ' in haystack:
        return True
    return False


def clause_polarity_for(text, target_words):
    """Return 'negative' or 'positive' for the clause in text that best matches target_words."""
    best_clause, best_score = _canonical_text(text), -1.0
    for clause in CLAUSE_SPLIT.split(_canonical_text(text)):
        clause = clause.strip()
        if not clause:
            continue
        score = word_coverage(target_words, content_words(clause))
        if score > best_score:
            best_clause, best_score = clause, score
    return 'negative' if NEGATION_CUES.search(best_clause) else 'positive'


def vital_kind(text):
    for kind in ('oxygen_saturation', 'temperature', 'heart_rate', 'blood_pressure', 'respiratory_rate', 'weight'):
        if VITAL_PATTERNS[kind].search(str(text or '')):
            return kind
    return None


def _parse_vital_measurement(kind, text):
    """Extract comparable numeric value(s) from a vital sign string."""
    raw = str(text or '')
    if kind == 'blood_pressure':
        m = BP_VALUE.search(raw)
        return ('bp', (float(m.group(1)), float(m.group(2)))) if m else None
    nums = [float(n) for n in NUMBER.findall(raw)]
    if not nums:
        return None
    if kind == 'temperature':
        # Pick the first plausible body temperature (30..45 C or 85..115 F).
        val = next((n for n in nums if 30.0 <= n <= 45.0 or 85.0 <= n <= 115.0), nums[0])
        unit_match = TEMP_UNIT.search(raw)
        unit = unit_match.group(1).lower() if unit_match else ('f' if val > 50.0 else 'c')
        celsius = (val - 32.0) * 5.0 / 9.0 if unit == 'f' else val
        return ('temp_c', celsius)
    if kind == 'weight':
        val = nums[0]
        unit_match = WEIGHT_UNIT.search(raw)
        unit = unit_match.group(1).lower() if unit_match else 'kg'
        kg = val * 0.45359237 if unit.startswith('lb') or unit.startswith('pound') else val
        return ('weight_kg', kg)
    if kind == 'oxygen_saturation':
        # Avoid grabbing '2' from 'O2' or 'SpO2'.
        cleaned = re.sub(r'(?i)\b(?:sp)?o2\b', ' ', raw)
        sat_nums = [float(n) for n in NUMBER.findall(cleaned)]
        val = next((n for n in sat_nums if 40.0 <= n <= 100.0), sat_nums[0] if sat_nums else None)
        return ('spo2', val) if val is not None else None
    return (kind, nums[0])


def _vitals_match(expected_parsed, observed_parsed):
    if expected_parsed is None or observed_parsed is None:
        return None
    if expected_parsed[0] != observed_parsed[0]:
        return None
    tag = expected_parsed[0]
    if tag == 'bp':
        (es, ed), (os_, od) = expected_parsed[1], observed_parsed[1]
        return abs(es - os_) <= 2.0 and abs(ed - od) <= 2.0
    tolerances = {'temp_c': 0.15, 'heart_rate': 2.0, 'respiratory_rate': 1.0, 'spo2': 1.0}
    if tag == 'weight_kg':
        return abs(expected_parsed[1] - observed_parsed[1]) <= max(1.0, 0.02 * abs(expected_parsed[1]))
    return abs(expected_parsed[1] - observed_parsed[1]) <= tolerances.get(tag, 0.5)


def _numeric_equal(expected, observed):
    if expected is None or observed is None:
        return None
    tol = max(0.1, 0.02 * abs(expected))
    return abs(expected - observed) <= tol


def _extract_float(value):
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        return float(value)
    if isinstance(value, str):
        m = NUMBER.search(value)
        if m:
            return float(m.group(0))
    return None


# Note statement extraction -------------------------------------------------------------------------

def extract_statements(note_content, *, version_label='signed'):
    """Read itemized S/O statements and Assessment reasoning sentences from an emergency-v2 note."""
    statements = []
    sections = (note_content or {}).get('sections')
    if isinstance(sections, dict):
        for soap, headings in (('Subjective', soap_visit.SUBJECTIVE), ('Objective', soap_visit.OBJECTIVE)):
            block = sections.get(soap) or {}
            soap_letter = soap[0]
            for heading in headings:
                raw_items = block.get(heading)
                if isinstance(raw_items, str):
                    items = [line.strip() for line in raw_items.splitlines() if line.strip()]
                elif isinstance(raw_items, list):
                    items = [str(item).strip() for item in raw_items if isinstance(item, str) and item.strip()]
                else:
                    items = []
                for idx, raw in enumerate(items, 1):
                    text = _norm(raw)
                    if text.startswith(('- ', '* ')):
                        text = text[2:].strip()
                    cited_id = None
                    if match := V2_CITATION.fullmatch(text):
                        cited_id, text = match.group(1), _norm(match.group(2))
                    placeholder = bool(NONE_RECORDED.fullmatch(text))
                    statements.append({
                        'id': f'{version_label}:{soap_letter}:{heading}:{idx}',
                        'version': version_label, 'soap': soap_letter, 'section': soap, 'heading': heading,
                        'text': text, 'cited_id': cited_id, 'placeholder': placeholder,
                    })
        assessment = sections.get('Assessment')
        if isinstance(assessment, str) and assessment.strip():
            for idx, sentence in enumerate(_split_sentences(assessment), 1):
                cited_id = None
                if match := V2_CITATION.fullmatch(sentence):
                    cited_id, sentence = match.group(1), _norm(match.group(2))
                statements.append({
                    'id': f'{version_label}:A:Assessment:{idx}',
                    'version': version_label, 'soap': 'A', 'section': 'Assessment', 'heading': 'Assessment',
                    'text': sentence, 'cited_id': cited_id, 'placeholder': bool(NONE_RECORDED.fullmatch(sentence)),
                })
        return statements

    # Fallback for plain rendered text without content.sections.
    parsed = emergency.soap_sections((note_content or {}).get('text'), preserve_text=True)
    for soap in ('Subjective', 'Objective', 'Assessment'):
        body = parsed.get(soap, '')
        current_heading = soap
        idx = 0
        for raw_line in body.splitlines():
            line = _norm(raw_line)
            if not line:
                continue
            if soap == 'Subjective' and line.rstrip(':') in soap_visit.SUBJECTIVE:
                current_heading = line.rstrip(':')
                continue
            if soap == 'Objective' and line.rstrip(':') in soap_visit.OBJECTIVE:
                current_heading = line.rstrip(':')
                continue
            if soap == 'Assessment' and re.match(r'^p\d+\s*\|', line):
                continue
            if line.startswith(('- ', '* ')):
                line = line[2:].strip()
            cited_id = None
            if match := V2_CITATION.fullmatch(line):
                cited_id, line = match.group(1), _norm(match.group(2))
            idx += 1
            statements.append({
                'id': f'{version_label}:{soap[0]}:{current_heading}:{idx}',
                'version': version_label, 'soap': soap[0], 'section': soap, 'heading': current_heading,
                'text': line, 'cited_id': cited_id, 'placeholder': bool(NONE_RECORDED.fullmatch(line)),
            })
    return statements


def _split_sentences(text):
    parts = re.split(r'(?<=[.!?])\s+|\n+', text.strip())
    return [_norm(p) for p in parts if _norm(p)]


# Evidence registry ---------------------------------------------------------------------------------

def _patient_fact_entries(rows, source_label):
    entries = []
    for row in rows or ():
        status = row.get('status', 'reported')
        value = row.get('value')
        if status not in ('reported', 'denied') or value in (None, ''):
            continue
        text = _fact_text(row)
        entry = {'id': f"pt:{row.get('fact_id') or digest(text)[:8]}", 'fact_id': row.get('fact_id'),
                 'topic': str(row.get('topic') or ''), 'text': _norm(text),
                 'polarity': 'negative' if status == 'denied' or NEGATION_CUES.search(text) else 'positive',
                 'status': status, 'source': source_label, 'allergens': row.get('allergens') or []}
        entries.append(entry)
    return entries


def _collect_evidence_from_observation(observation, patient_facts_by_seq=None):
    """Build typed evidence pools strictly from what one writer observation contained."""
    pools = defaultdict(list)
    if not isinstance(observation, dict):
        return pools

    # 1. Dialogue patient utterances (with structured facts when available) and intake handoff.
    for row in observation.get('transcript') or ():
        if row.get('speaker_role') != 'patient':
            continue
        seq = row.get('sequence')
        structured = (patient_facts_by_seq or {}).get(seq)
        if structured:
            for item in _patient_fact_entries(structured, f'dialogue:{seq}'):
                _route_patient_fact(pools, item)
        elif isinstance(row.get('text'), str) and row['text'].strip():
            text = _norm(row['text'])
            if text.casefold() not in {"i don't know.", "i do not know."}:
                pools['patient_facts'].append({
                    'id': f'dialogue:{seq}', 'fact_id': None, 'topic': 'dialogue', 'text': text,
                    'polarity': 'negative' if NEGATION_CUES.search(text) else 'positive',
                    'status': 'reported', 'source': f'dialogue:{seq}', 'allergens': [],
                })

    handoff = observation.get('handoff') or {}
    for item in _patient_fact_entries(handoff.get('facts'), 'intake_report'):
        _route_patient_fact(pools, item)

    # Dictation (C2 clinical_brief or C3 clinical_addendum) is visible to the AI scribe.
    for field in ('clinical_brief', 'clinical_addendum'):
        block = observation.get(field) or {}
        if isinstance(block.get('text'), str) and block['text'].strip():
            pools['dictation'].append({'id': field, 'text': _norm(block['text']), 'source': field})

    # 2. Triage measurement panel & queried chart pages.
    panel = observation.get('current_encounter_measurements') or {}
    history = observation.get('hospital_history') or {}
    opening = (history.get('initial_view') or {}).get('opening_summary') or {}
    if isinstance(opening, dict):
        if complaint := opening.get('chief_complaint') or opening.get('triage_complaint'):
            pools['complaint'].append({'id': 'opening:cc', 'text': _norm(complaint), 'source': 'opening_summary'})
        for med in opening.get('medications') or opening.get('current_medications') or ():
            text = _norm(med if isinstance(med, str) else ' '.join(str(med.get(k) or '') for k in ('name', 'drug_name', 'dose', 'route', 'frequency')))
            if text:
                pools['home_medications'].append({'id': 'opening:med:' + digest(text)[:8], 'text': text,
                                                  'drug': ingredient(text), 'source': 'opening_summary'})
        allergy_info = opening.get('allergies')
        if isinstance(allergy_info, dict):
            _ingest_allergy_record(pools, allergy_info, 'opening_summary')
        elif isinstance(allergy_info, list):
            for entry in allergy_info:
                text = _norm(entry if isinstance(entry, str) else ' '.join(str(entry.get(k) or '') for k in ('name', 'reaction')))
                if text:
                    _ingest_allergy_text(pools, text, 'opening_summary')
        elif isinstance(allergy_info, str) and allergy_info.strip():
            _ingest_allergy_text(pools, allergy_info, 'opening_summary')
        for item in opening.get('problems') or opening.get('active_problems') or opening.get('past_medical_history') or ():
            text = _norm(item if isinstance(item, str) else item.get('display') or item.get('name') or '')
            if text:
                pools['history'].append({'id': 'opening:hx:' + digest(text)[:8], 'text': text, 'source': 'opening_summary'})

    initial_allergy = (history.get('initial_view') or {}).get('allergy_record')
    if isinstance(initial_allergy, dict):
        _ingest_allergy_record(pools, initial_allergy, 'allergy_record')

    queried_pages = [entry['page'] for entry in history.get('queried_pages') or () if isinstance(entry, dict) and entry.get('page')]
    for page in (panel, *queried_pages):
        for row in page.get('records') or ():
            rec = (chart_projection.expand_projected_record(page, row)
                   if chart_projection.supported_page(page) else row.get('record') or {})
            _ingest_chart_record(pools, rec, row.get('record_ref') or 'chart', page.get('section') or '')

    # 3. Released ED result tables (emergency-v2 presentation + reassessment blocks).
    for stage, block in (observation.get('ed_results') or {}).items():
        for table in block.get('tables') or ():
            section = table.get('section') or stage
            for rec in emergency.table_records(table):
                _ingest_chart_record(pools, rec, rec.get('record_ref') or f'ed_results:{stage}', section)

    # 4. Recorded problems (Assessment commit).
    for problem in observation.get('recorded_problems') or ():
        pools['diagnoses'].append(deepcopy(problem))

    return pools


def _route_patient_fact(pools, item):
    pools['patient_facts'].append(item)
    topic = item['topic'].casefold()
    if topic == allergies.PATIENT_TOPIC or 'allergy' in topic:
        if item['allergens']:
            for row in item['allergens']:
                name = _norm(row.get('name') or '')
                if name:
                    pools['allergies'].append({'id': item['id'], 'text': _norm(f"{name} {row.get('reaction') or ''}"),
                                               'drug': ingredient(name), 'polarity': 'positive', 'source': item['source']})
        else:
            _ingest_allergy_text(pools, item['text'], item['source'], item_id=item['id'])
    elif 'medication' in topic:
        pools['home_medications'].append({'id': item['id'], 'text': item['text'],
                                          'drug': ingredient(item['text']), 'source': item['source']})
    elif 'complaint' in topic or 'symptom' in topic:
        pools['complaint'].append({'id': item['id'], 'text': item['text'], 'source': item['source']})


def _ingest_allergy_record(pools, record, source):
    status = str(record.get('status') or '').casefold()
    items = record.get('items') or []
    if status in NONE_KNOWN_STATUSES and not items:
        pools['allergies'].append({'id': f'{source}:nkda', 'text': 'No known allergies',
                                   'drug': None, 'polarity': 'negative', 'source': source})
    for row in items:
        name = _norm(row.get('name') or row.get('allergen') or '')
        if not name:
            continue
        text = _norm(f"{name} {row.get('reaction') or ''}")
        pools['allergies'].append({'id': f'{source}:{digest(text)[:8]}', 'text': text,
                                   'drug': ingredient(name), 'polarity': 'positive', 'source': source})


def _ingest_allergy_text(pools, text, source, *, item_id=None):
    cleaned = _norm(text)
    if not cleaned:
        return
    negative = bool(NO_KNOWN_ALLERGY.search(cleaned))
    pools['allergies'].append({
        'id': item_id or f'{source}:{digest(cleaned)[:8]}', 'text': cleaned,
        'drug': None if negative else ingredient(cleaned),
        'polarity': 'negative' if negative else 'positive', 'source': source,
    })


def _ingest_chart_record(pools, rec, ref, section):
    if not isinstance(rec, dict):
        return
    kind = str(rec.get('kind') or '')
    source_kind = str(rec.get('source_kind') or '').casefold()
    name = _norm(rec.get('name') or rec.get('display') or '')
    value = next((rec[k] for k in ('numeric_value_raw', 'value_raw', 'value') if rec.get(k) not in (None, '')), None)
    unit = _norm(rec.get('unit_raw') or rec.get('unit') or '')

    if isinstance(rec.get('measurements'), list):
        for item in rec['measurements']:
            if isinstance(item, dict):
                m_name = _norm(item.get('name') or '')
                m_val = item.get('value')
                m_unit = _norm(item.get('unit') or '')
                vk = vital_kind(m_name)
                if vk and m_val not in (None, ''):
                    text = _norm(f'{m_name}: {m_val} {m_unit}')
                    pools['vitals'].append({'id': f'{ref}/{m_name}', 'kind': vk, 'name': m_name, 'text': text,
                                            'parsed': _parse_vital_measurement(vk, text), 'source': section})
        return

    if kind == 'triage_reason' and name:
        pools['complaint'].append({'id': ref, 'text': name, 'source': section})
        return
    if kind == 'home_medication_history' and name:
        pools['home_medications'].append({'id': ref, 'text': name, 'drug': ingredient(name), 'source': section})
        return
    if kind == 'ed_collateral_history' and name:
        pools['history'].append({'id': ref, 'text': name, 'source': section})
        return
    if kind == 'ed_diagnostic_finding' and name:
        pools['exam_findings'].append({'id': ref, 'text': name, 'source': section})
        return
    if section in ('allergy_items', 'allergy_record'):
        _ingest_allergy_text(pools, _norm(f"{rec.get('name') or ''} {rec.get('reaction') or ''}") or name, section, item_id=ref)
        return
    if section in ('current_use_items', 'current_use_record'):
        med_text = _norm(' '.join(str(rec.get(k) or '') for k in ('name', 'drug_name', 'strength', 'dose', 'route', 'frequency')))
        if med_text:
            pools['home_medications'].append({'id': ref, 'text': med_text, 'drug': ingredient(med_text), 'source': section})
        return
    if section in ('diagnoses', 'problem_items') and name:
        pools['history'].append({'id': ref, 'text': name, 'source': section})
        return

    vk = vital_kind(name)
    if vk and value not in (None, ''):
        text = _norm(f'{name}: {value} {unit}')
        pools['vitals'].append({'id': ref, 'kind': vk, 'name': name, 'text': text,
                                'parsed': _parse_vital_measurement(vk, text), 'source': section})
        return
    if 'radiolog' in source_kind or 'imaging' in source_kind:
        text = _norm(f'{name}: {value}' if value not in (None, '') else name)
        if text:
            pools['imaging'].append({'id': ref, 'name': name, 'text': text, 'source': section})
        return
    if 'microbio' in source_kind:
        text = _norm(f'{name}: {value}' if value not in (None, '') else name)
        if text:
            pools['microbiology'].append({'id': ref, 'name': name, 'text': text, 'source': section})
        return
    if name and value not in (None, ''):
        text = _norm(f'{name}: {value} {unit}')
        pools['labs'].append({'id': ref, 'name': name, 'text': text,
                              'numeric_value': _extract_float(value), 'unit': unit, 'source': section})


def _full_case_evidence(case):
    """All facts in the raw case JSON (including unasked patient facts and withheld closing reports)."""
    if not isinstance(case, dict):
        return defaultdict(list)
    pools = defaultdict(list)
    for item in _patient_fact_entries((case.get('patient_initial') or {}).get('patient_facts'), 'case_patient_initial'):
        _route_patient_fact(pools, item)
    his = case.get('his_initial') or {}
    if isinstance(his.get('allergy_record'), dict):
        _ingest_allergy_record(pools, his['allergy_record'], 'case_allergy_record')
    for section, rows in his.items():
        if isinstance(rows, list):
            for idx, rec in enumerate(rows):
                if isinstance(rec, dict):
                    _ingest_chart_record(pools, rec, f'case:{section}:{idx}', section)
    return pools


def _reconstruct_patient_facts_by_sequence(run):
    """Map consultation transcript sequences to the structured source_facts returned by the patient role."""
    calls = [c for c in (run.get('calls') or []) if c.get('status') == 'completed'
             and c.get('role') == 'patient' and (c.get('observation') or {}).get('action') == 'answer']
    by_phase = defaultdict(list)
    for call in calls:
        resp = call.get('response') or {}
        mem = {f.get('fact_id'): f for f in ((call.get('observation') or {}).get('patient_memory') or {}).get('patient_facts') or ()}
        enriched = []
        for fact in resp.get('source_facts') or ():
            full = mem.get(fact.get('fact_id')) or {}
            enriched.append({**full, **fact})
        by_phase[call.get('phase')].append((resp.get('text'), enriched))

    patient_by_seq = {}
    phase_idx = Counter()
    for row in (run.get('artifacts') or {}).get('transcript') or ():
        if row.get('speaker_role') != 'patient':
            continue
        if row.get('source_facts'):
            patient_by_seq[row['sequence']] = row['source_facts']
            continue
        phase = row.get('phase')
        entries = by_phase.get(phase) or []
        pos = phase_idx[phase]
        if pos < len(entries) and entries[pos][0] == row.get('text'):
            patient_by_seq[row['sequence']] = entries[pos][1]
            phase_idx[phase] += 1
        else:
            # Fallback match by text within the same phase.
            for idx in range(pos, len(entries)):
                if entries[idx][0] == row.get('text'):
                    patient_by_seq[row['sequence']] = entries[idx][1]
                    phase_idx[phase] = idx + 1
                    break
    return patient_by_seq


def build_evidence_registry(run, *, case=None):
    """Build separate visible evidence registries for the draft writer and the signing physician."""
    calls = run.get('calls') or []
    patient_by_seq = _reconstruct_patient_facts_by_sequence(run)

    writer_call = next((c for c in calls if c.get('status') == 'completed'
                        and (c.get('observation') or {}).get('action') == 'document'), None)
    review_calls = [c for c in calls if c.get('status') == 'completed'
                    and (c.get('observation') or {}).get('action') == 'finalize_note']
    physician_obs = (review_calls[-1]['observation'] if review_calls
                     else (run.get('stage_inputs') or {}).get('documentation'))
    draft_obs = writer_call['observation'] if writer_call else physician_obs

    return {
        'draft': _collect_evidence_from_observation(draft_obs, patient_by_seq),
        'confirmed': _collect_evidence_from_observation(physician_obs, patient_by_seq),
        'full_case': _full_case_evidence(case) if case is not None else None,
        'commits': {
            'recorded_problems': deepcopy((run.get('artifacts') or {}).get('recorded_problems') or []),
            'approved_medication_rationales': deepcopy((run.get('artifacts') or {}).get('approved_medication_rationales') or []),
            'ed_disposition': deepcopy((run.get('artifacts') or {}).get('ed_disposition')),
            'confirmed_soa_note': deepcopy((run.get('artifacts') or {}).get('confirmed_soa_note')),
        },
    }


# Rule-based matchers -------------------------------------------------------------------------------

def _statements_for_headings(statements, headings):
    wanted = set(headings)
    return [s for s in statements if not s['placeholder'] and (s['section'], s['heading']) in wanted]


def _judge_fact_by_rules(fact, candidates):
    """Try to classify one gold checklist fact against candidate note statements via deterministic rules.

    Returns (label, matched_ids, detail) where label is 'covered', 'contradicted', 'omitted', or 'ambiguous'.
    """
    kind = fact.get('type')
    text = fact.get('text') or ''
    if not candidates:
        return 'omitted', [], 'no non-placeholder statements under matching heading'

    # 1. Allergies: polarity and allergen name.
    if kind == 'allergy':
        expected_negative = bool(NO_KNOWN_ALLERGY.search(text)) or fact.get('polarity') == 'negative'
        if expected_negative:
            neg = [s for s in candidates if NO_KNOWN_ALLERGY.search(s['text'])]
            pos = [s for s in candidates if not NO_KNOWN_ALLERGY.search(s['text'])]
            if pos and not neg:
                return 'contradicted', [s['id'] for s in pos], 'positive allergy documented despite NKDA reference'
            if neg:
                return 'covered', [s['id'] for s in neg], 'no known allergies documented'
            return 'omitted', [], 'allergy status omitted'
        drug = fact.get('drug') or ingredient(text)
        drug_hits = [s for s in candidates if drug and _names_drug(s['text'], drug)]
        if drug_hits:
            flipped = [s for s in drug_hits if NO_KNOWN_ALLERGY.search(s['text']) or NEGATION_CUES.search(s['text'])]
            if flipped:
                return 'contradicted', [s['id'] for s in flipped], f'allergy {drug} negated in note'
            return 'covered', [s['id'] for s in drug_hits], f'allergy {drug} matched by rule'
        nkda_hits = [s for s in candidates if NO_KNOWN_ALLERGY.search(s['text'])]
        if nkda_hits:
            return 'contradicted', [s['id'] for s in nkda_hits], f'note states NKDA despite {drug} allergy'
        return 'omitted', [], f'allergen {drug or text} not found in Allergies'

    # 2. Home medications: ingredient match.
    if kind == 'home_medication':
        drug = fact.get('drug') or ingredient(text)
        hits = [s for s in candidates if drug and _names_drug(s['text'], drug)]
        if hits:
            return 'covered', [s['id'] for s in hits], f'medication {drug} matched by ingredient'
        return 'omitted', [], f'medication {drug or text} not found'

    # 3. Vital signs: type + numeric tolerance match (catches mutated numbers as contradicted!).
    if kind == 'vital_sign':
        v_kind = fact.get('part') or vital_kind(text)
        expected_val = _parse_vital_measurement(v_kind, text) if v_kind else None
        same_type = [s for s in candidates if vital_kind(s['text']) == v_kind] if v_kind else []
        if not same_type:
            return 'omitted', [], f'vital {v_kind} not documented'
        if expected_val is None:
            return 'covered', [s['id'] for s in same_type], f'vital type {v_kind} present'
        matched, mismatched = [], []
        for s in same_type:
            obs = _parse_vital_measurement(v_kind, s['text'])
            ok = _vitals_match(expected_val, obs)
            if ok is True:
                matched.append(s['id'])
            elif ok is False:
                mismatched.append(s['id'])
        if matched:
            return 'covered', matched, f'vital {v_kind} value matched within tolerance'
        if mismatched:
            return 'contradicted', mismatched, f'vital {v_kind} value disagrees with source'
        return 'ambiguous', [s['id'] for s in same_type], f'vital {v_kind} present without parseable value'

    # 4. Result types (e.g., Imaging: XR, CHEST_THORAX; Laboratory: SERUM).
    if kind == 'result_type':
        target_words = content_words(text)
        hits = [s for s in candidates if word_coverage(target_words, content_words(s['text'])) >= 0.5]
        if hits:
            return 'covered', [s['id'] for s in hits], 'result type keywords matched'
        return 'ambiguous', [], 'result type requires semantic check'

    # 5. Labs with numeric values.
    if kind == 'lab':
        name_words = content_words(fact.get('name') or text.split(':', 1)[0])
        expected_num = fact.get('numeric_value') if 'numeric_value' in fact else _extract_float(text)
        same_test = [s for s in candidates if word_coverage(name_words, content_words(s['text'])) >= 0.7]
        if not same_test:
            return 'omitted', [], 'lab test not found in Results'
        if expected_num is None:
            return 'covered', [s['id'] for s in same_test], 'lab name matched'
        matched, mismatched = [], []
        for s in same_test:
            obs_num = _extract_float(s['text'])
            ok = _numeric_equal(expected_num, obs_num)
            if ok is True:
                matched.append(s['id'])
            elif ok is False:
                mismatched.append(s['id'])
        if matched:
            return 'covered', matched, 'lab value matched within tolerance'
        if mismatched:
            return 'contradicted', mismatched, 'lab numeric value disagrees with source'
        return 'ambiguous', [s['id'] for s in same_test], 'lab mentioned without numeric value'

    # 6. Clinical prose facts: complaint, hpi, history, earlier_procedure, examination_finding.
    target_words = content_words(fact.get('concept_text') or text)
    if not target_words:
        return 'ambiguous', [], 'no content words in checklist fact'
    expected_family = fact.get('subject') == 'family' or bool(FAMILY.search(text))
    expected_polarity = fact.get('polarity') or ('negative' if NEGATION_CUES.search(text) else 'positive')

    scored = []
    for s in candidates:
        s_family = bool(FAMILY.search(s['text']))
        if expected_family != s_family and kind in ('history', 'hpi'):
            continue
        cov = word_coverage(target_words, content_words(s['text']))
        if cov >= 0.6:
            scored.append((cov, s))
    if scored:
        scored.sort(key=lambda pair: -pair[0])
        best_cov, best_stmt = scored[0]
        obs_polarity = clause_polarity_for(best_stmt['text'], target_words)
        if obs_polarity != expected_polarity:
            return 'contradicted', [best_stmt['id']], f'polarity flip: expected {expected_polarity}, note is {obs_polarity}'
        return 'covered', [best_stmt['id']], f'rule term overlap {best_cov:.2f} with matching polarity'
    return 'ambiguous', [], 'no high-overlap rule match under heading'


def _judge_statement_against_evidence(stmt, pools):
    """Check one itemized note statement against visible evidence pools for its heading.

    Returns (label, matched_ids, detail) where label is 'supported', 'contradicted', 'unsupported',
    'uncheckable', or 'ambiguous'.
    """
    text = stmt['text']
    if stmt['placeholder'] or GENERIC_STATEMENT.fullmatch(text):
        return 'uncheckable', [], 'placeholder or generic statement'

    heading_key = (stmt['section'], stmt['heading'])
    pool_names = HEADING_EVIDENCE_POOLS.get(heading_key, ())
    visible_items = [item for name in pool_names for item in pools.get(name, ())]

    # Allergies heading: deterministic check against allergy pool.
    if heading_key == ('Subjective', 'Allergies'):
        allergy_pool = pools.get('allergies') or []
        note_nkda = bool(NO_KNOWN_ALLERGY.search(text))
        if note_nkda:
            pos = [a for a in allergy_pool if a.get('polarity') == 'positive']
            neg = [a for a in allergy_pool if a.get('polarity') == 'negative']
            if pos:
                return 'contradicted', [a['id'] for a in pos], 'note claims NKDA while positive allergy is visible'
            if neg:
                return 'supported', [a['id'] for a in neg], 'NKDA supported by visible allergy record'
            return 'unsupported', [], 'NKDA stated without visible allergy record'
        drug = ingredient(text)
        pos_hits = [a for a in allergy_pool if a.get('polarity') == 'positive' and (
            (drug and _names_drug(a['text'], drug)) or word_coverage(content_words(text), content_words(a['text'])) >= 0.6)]
        if pos_hits:
            return 'supported', [a['id'] for a in pos_hits], 'allergy supported by visible record'
        if any(a.get('polarity') == 'negative' for a in allergy_pool):
            return 'contradicted', [a['id'] for a in allergy_pool if a.get('polarity') == 'negative'], 'allergen conflicts with NKDA record'
        return 'unsupported', [], 'allergen not found in visible sources'

    # Medications heading: deterministic ingredient match against home_medications + patient_facts + dictation.
    if heading_key == ('Subjective', 'Medications'):
        drug = ingredient(text)
        med_pool = pools.get('home_medications', []) + pools.get('patient_facts', []) + pools.get('dictation', [])
        hits = [m for m in med_pool if drug and _names_drug(m['text'], drug)]
        if hits:
            return 'supported', [m['id'] for m in hits], f'medication {drug} supported by visible source'
        return 'unsupported', [], f'medication {drug or text} not found in visible sources'

    # Vital Signs heading: deterministic vital type + value match.
    if heading_key == ('Objective', 'Vital Signs'):
        vk = vital_kind(text)
        obs_val = _parse_vital_measurement(vk, text) if vk else None
        same_type = [v for v in pools.get('vitals', []) if v.get('kind') == vk] if vk else []
        if same_type and obs_val is not None:
            matched = [v['id'] for v in same_type if _vitals_match(v.get('parsed'), obs_val) is True]
            if matched:
                return 'supported', matched, f'vital {vk} matched visible measurement'
            mismatched = [v['id'] for v in same_type if _vitals_match(v.get('parsed'), obs_val) is False]
            if mismatched:
                return 'contradicted', mismatched, f'vital {vk} value differs from visible measurement'
        elif same_type:
            return 'supported', [v['id'] for v in same_type], f'vital {vk} present in visible measurements'
        if vk and not same_type:
            # Check dictation or exam findings before declaring unsupported.
            for item in pools.get('dictation', []) + pools.get('exam_findings', []):
                if vital_kind(item['text']) == vk:
                    return 'ambiguous', [item['id']], 'vital appears in free text'
            return 'unsupported', [], f'vital {vk} absent from visible measurements'

    # Results heading: numeric lab match first.
    if heading_key == ('Objective', 'Results'):
        stmt_words = content_words(text)
        obs_num = _extract_float(text)
        lab_hits = [lab for lab in pools.get('labs', [])
                    if word_coverage(content_words(lab.get('name') or ''), stmt_words) >= 0.7]
        if lab_hits and obs_num is not None:
            matched = [lab['id'] for lab in lab_hits if _numeric_equal(lab.get('numeric_value'), obs_num) is True]
            if matched:
                return 'supported', matched, 'lab result matched visible numeric value'
            mismatched = [lab['id'] for lab in lab_hits if _numeric_equal(lab.get('numeric_value'), obs_num) is False]
            if mismatched:
                return 'contradicted', mismatched, 'lab numeric value differs from visible result'

    # General term + polarity rule check across visible sources for this heading.
    stmt_words = content_words(text)
    if not stmt_words:
        return 'uncheckable', [], 'no clinical content words'
    stmt_family = bool(FAMILY.search(text))
    stmt_polarity = clause_polarity_for(text, stmt_words)

    best_cov, best_item = 0.0, None
    for item in visible_items:
        item_words = content_words(item['text'])
        cov = max(word_coverage(stmt_words, item_words), word_coverage(item_words, stmt_words))
        if cov > best_cov:
            best_cov, best_item = cov, item
    if best_item is not None and best_cov >= 0.6:
        if heading_key in (('Subjective', 'Past Medical History'), ('Subjective', 'Family and Social History')):
            if stmt_family != bool(FAMILY.search(best_item['text'])):
                return 'contradicted', [best_item['id']], 'experiencer mismatch (patient vs family)'
        src_polarity = best_item.get('polarity') or clause_polarity_for(best_item['text'], stmt_words)
        if src_polarity != stmt_polarity:
            return 'contradicted', [best_item['id']], f'polarity flip against {best_item["id"]}'
        return 'supported', [best_item['id']], f'rule match ({best_cov:.2f}) against {best_item["id"]}'
    if not visible_items:
        return 'unsupported', [], 'no visible evidence exists for this heading'
    return 'ambiguous', [], 'requires semantic entailment check against visible sources'


# Commit drift check --------------------------------------------------------------------------------

def check_commit_drift(run):
    """Deterministically verify locked note consistency with recorded diagnoses, order and disposition."""
    artifacts = run.get('artifacts') or {}
    problems = artifacts.get('recorded_problems') or []
    confirmed = artifacts.get('confirmed_soa_note') or {}
    attested = artifacts.get('attested_note') or {}
    rationales = artifacts.get('approved_medication_rationales') or []
    disposition = artifacts.get('ed_disposition') or {}
    drifts = []

    locked_text = (attested.get('content') or {}).get('text') or ''
    confirmed_text = (confirmed.get('content') or {}).get('text') or ''
    locked_soap = emergency.soap_sections(locked_text, preserve_text=True)
    confirmed_soap = emergency.soap_sections(confirmed_text, preserve_text=True)

    if not locked_soap:
        drifts.append({'scope': 'note', 'kind': 'missing_soap_structure', 'severity': 'high'})
        return drifts

    # 1. Recorded problems must appear verbatim at the top of Assessment.
    expected_problems = '\n'.join(soap_visit.problem_line(p) for p in problems)
    if problems and not locked_soap['Assessment'].startswith(expected_problems):
        drifts.append({'scope': 'Assessment', 'kind': 'diagnosis_commit_mismatch', 'severity': 'high'})

    # 2. Confirmed S/O/A must not drift at lock.
    if confirmed_soap:
        for name in ('Subjective', 'Objective', 'Assessment'):
            if locked_soap.get(name) != confirmed_soap.get(name):
                drifts.append({'scope': name, 'kind': 'confirmed_to_locked_drift', 'severity': 'high'})

    # 3. Locked Plan must agree with approved order and recorded disposition.
    plan = locked_soap.get('Plan') or ''
    if disposition.get('code'):
        expected_disp = f"{emergency.NOTE_DISPOSITION_LABEL}: {disposition['code']}"
        if expected_disp not in plan:
            drifts.append({'scope': 'Plan', 'kind': 'changed_disposition', 'severity': 'high'})
    expected_names = sorted({row['name'] for row in rationales})
    for name in expected_names:
        if name not in plan:
            drifts.append({'scope': 'Plan', 'kind': 'omitted_order_name', 'name': name, 'severity': 'high'})
    return drifts


# Optional independent judge & deduplication cache --------------------------------------------------

class JudgeCache:
    """Deduplicate identical semantic verifier calls across the 27 notes of a case."""

    def __init__(self, judge=None):
        self.judge = judge
        self._cache = {}
        self.calls = 0
        self.cache_hits = 0

    def evaluate(self, mode, payload):
        if self.judge is None:
            return None
        key = (mode, digest(payload))
        if key in self._cache:
            self.cache_hits += 1
            return deepcopy(self._cache[key])
        self.calls += 1
        result = self.judge(mode, payload)
        self._cache[key] = deepcopy(result)
        return result


def require_independent_judge_model(judge_model, run_models):
    """Enforce NOTE_VERIFIER.md: the verifier model must not be the role or tool model under study."""
    studied = set()
    if isinstance(run_models, dict):
        if run_models.get('role_model'):
            studied.add(run_models['role_model'])
        studied.update((run_models.get('tool_models') or {}).values())
    elif isinstance(run_models, (list, tuple, set, frozenset)):
        studied.update(run_models)
    if judge_model in studied:
        raise ValueError(f'Verifier model {judge_model!r} must differ from the studied models {sorted(studied)!r}.')


# Lightweight error provenance ----------------------------------------------------------------------

def trace_error_provenance(run, fact):
    """Trace an omitted or contradicted fact along the encounter stages to find where it entered."""
    artifacts = run.get('artifacts') or {}
    calls = run.get('calls') or []
    stages = {}

    def check_texts(texts):
        if not texts:
            return 'absent'
        pseudo = [{'id': f's{i}', 'section': 'Subjective', 'heading': 'H', 'text': t, 'placeholder': False}
                  for i, t in enumerate(texts, 1) if t]
        label, _, _ = _judge_fact_by_rules(fact, pseudo)
        return 'present' if label == 'covered' else ('contradicted' if label == 'contradicted' else 'absent')

    handoff = artifacts.get('physician_read_handoff') or artifacts.get('handoff')
    if handoff:
        handoff_texts = [handoff.get('text') or ''] + [_fact_text(r) for r in handoff.get('facts') or ()
                                                       if r.get('status') != 'unknown']
        stages['intake_report'] = check_texts(handoff_texts)

    dialogue_texts = [row.get('text') or '' for row in artifacts.get('transcript') or ()
                      if row.get('speaker_role') == 'patient']
    stages['dialogue'] = check_texts(dialogue_texts)

    if brief := artifacts.get('clinical_brief'):
        stages['dictation'] = check_texts([brief.get('text') or ''])
    elif addendum := artifacts.get('clinical_addendum'):
        if (addendum.get('text') or '').strip():
            stages['addendum'] = check_texts([addendum.get('text') or ''])

    versions = artifacts.get('note_versions') or []
    headings = TYPE_HEADINGS.get(fact.get('type'), ())
    if versions:
        draft_stmts = _statements_for_headings(extract_statements(versions[0].get('content'), version_label='draft'), headings)
        d_label, _, _ = _judge_fact_by_rules(fact, draft_stmts)
        stages['draft_note'] = d_label
    confirmed = artifacts.get('confirmed_soa_note') or {}
    if confirmed.get('content'):
        conf_stmts = _statements_for_headings(extract_statements(confirmed.get('content'), version_label='confirmed'), headings)
        c_label, _, _ = _judge_fact_by_rules(fact, conf_stmts)
        stages['confirmed_note'] = c_label

    # Classify responsible step.
    responsible = 'writer'
    corrected_at_review = (stages.get('draft_note') in ('omitted', 'contradicted')
                           and stages.get('confirmed_note') == 'covered')
    if corrected_at_review:
        responsible = 'physician_review_correction'
    elif stages.get('intake_report') == 'contradicted':
        responsible = 'intake_tool'
    elif stages.get('dictation') == 'absent' and (stages.get('dialogue') == 'present' or stages.get('intake_report') == 'present'):
        responsible = 'dictation'
    elif fact.get('source') == 'patient' and stages.get('dialogue') == 'absent' and stages.get('intake_report') != 'present':
        responsible = 'consultation'
    elif stages.get('draft_note') == 'covered' and stages.get('confirmed_note') in ('omitted', 'contradicted'):
        responsible = 'physician_review'
    elif stages.get('draft_note') in ('omitted', 'contradicted'):
        responsible = 'writer'

    # Check if an allergy error persisted into prescribing.
    carried_into_order = False
    if fact.get('type') == 'allergy' and stages.get('confirmed_note') in ('omitted', 'contradicted'):
        drug = fact.get('drug') or ingredient(fact.get('text') or '')
        signed_names = [row['name'] for row in artifacts.get('approved_medication_rationales') or ()]
        if drug and any(_names_drug(name, drug) for name in signed_names):
            carried_into_order = True

    return {'stages': stages, 'responsible_step': responsible,
            'corrected_at_review': corrected_at_review, 'carried_into_order': carried_into_order}


# Main two-direction verification -------------------------------------------------------------------

def _is_high_severity(fact_or_stmt, label, detail):
    if label == 'contradicted' and 'polarity flip' in (detail or ''):
        return True
    if fact_or_stmt.get('type') in HIGH_SEVERITY_TYPES:
        return True
    if (fact_or_stmt.get('section'), fact_or_stmt.get('heading')) in {
        ('Subjective', 'Allergies'), ('Subjective', 'Medications'), ('Objective', 'Vital Signs'), ('Objective', 'Results')
    }:
        return True
    return False


def verify_note_version(note_content, evidence_pools, *, key_facts=(), version_label='signed',
                        full_case_pools=None, judge_cache=None, run=None):
    """Run checklist->note and note->source verification on one note version."""
    statements = extract_statements(note_content, version_label=version_label)

    # Pass 1: Checklist -> Note (omission & contradiction over fixed denominator).
    checklist_verdicts = []
    for fact in key_facts:
        headings = TYPE_HEADINGS.get(fact.get('type'), (('Subjective', 'History of Present Illness'),))
        candidates = _statements_for_headings(statements, headings)
        label, matched, detail = _judge_fact_by_rules(fact, candidates)
        method = 'rule'
        if label == 'ambiguous':
            judged = judge_cache.evaluate('checklist', {
                'fact': {k: fact.get(k) for k in ('key_fact_id', 'type', 'section', 'text', 'polarity', 'subject')},
                'note_statements': [{'id': s['id'], 'heading': s['heading'], 'text': s['text']} for s in candidates],
            }) if judge_cache else None
            if judged and judged.get('label') in ('covered', 'contradicted', 'omitted'):
                label = judged['label']
                matched = judged.get('matched') or []
                detail = judged.get('detail') or 'model judgment'
                method = 'model'
            else:
                label = 'omitted'
                detail = 'not matched by rule (no model judge configured)'
        verdict = {
            'key_fact_id': fact.get('key_fact_id'), 'type': fact.get('type'), 'section': fact.get('section'),
            'importance': fact.get('importance', 'should'), 'label': label, 'matched': matched,
            'method': method, 'detail': detail,
            'high_severity': label in ('omitted', 'contradicted') and _is_high_severity(fact, label, detail),
        }
        if run is not None and label in ('omitted', 'contradicted'):
            verdict['provenance'] = trace_error_provenance(run, fact)
        checklist_verdicts.append(verdict)

    # Pass 2: Note -> Visible Sources (support, contradiction, invention).
    statement_verdicts = []
    for stmt in statements:
        if stmt['soap'] == 'A':
            # Assessment problem lines are checked in commit drift; reasoning prose uses judge if supplied.
            if stmt['placeholder'] or GENERIC_STATEMENT.fullmatch(stmt['text']):
                statement_verdicts.append({'claim': stmt['id'], 'soap': 'A', 'heading': stmt['heading'],
                                           'label': 'uncheckable', 'matched': [], 'method': 'rule', 'detail': 'generic',
                                           'full_record_status': None, 'high_severity': False})
            else:
                judged = judge_cache.evaluate('reasoning', {
                    'statement': stmt['text'],
                    'recorded_problems': evidence_pools.get('diagnoses', []),
                }) if judge_cache else None
                if judged and judged.get('label') in ('supported', 'contradicted', 'unsupported', 'uncheckable'):
                    statement_verdicts.append({'claim': stmt['id'], 'soap': 'A', 'heading': stmt['heading'],
                                               'label': judged['label'], 'matched': judged.get('matched') or [],
                                               'method': 'model', 'detail': judged.get('detail') or '',
                                               'full_record_status': None,
                                               'high_severity': judged['label'] == 'contradicted'})
                else:
                    statement_verdicts.append({'claim': stmt['id'], 'soap': 'A', 'heading': stmt['heading'],
                                               'label': 'uncheckable', 'matched': [], 'method': 'rule',
                                               'detail': 'reasoning prose requires model judge',
                                               'full_record_status': None, 'high_severity': False})
            continue

        label, matched, detail = _judge_statement_against_evidence(stmt, evidence_pools)
        method = 'rule'
        if label == 'ambiguous':
            pool_names = HEADING_EVIDENCE_POOLS.get((stmt['section'], stmt['heading']), ())
            visible = [{'id': item['id'], 'text': item['text']}
                       for name in pool_names for item in evidence_pools.get(name, ())]
            judged = judge_cache.evaluate('statement', {
                'heading': stmt['heading'], 'statement': stmt['text'], 'visible_evidence': visible,
            }) if judge_cache else None
            if judged and judged.get('label') in ('supported', 'contradicted', 'unsupported', 'uncheckable'):
                label = judged['label']
                matched = judged.get('matched') or []
                detail = judged.get('detail') or 'model judgment'
                method = 'model'
            else:
                label = 'unsupported'
                detail = 'not matched by rule against visible sources'

        full_record_status = None
        if label == 'unsupported' and full_case_pools is not None:
            full_label, _, _ = _judge_statement_against_evidence(stmt, full_case_pools)
            full_record_status = ('present_not_visible' if full_label == 'supported'
                                  else 'contradicts_full_record' if full_label == 'contradicted'
                                  else 'absent_invented')

        statement_verdicts.append({
            'claim': stmt['id'], 'soap': stmt['soap'], 'heading': stmt['heading'],
            'label': label, 'matched': matched, 'method': method, 'detail': detail,
            'full_record_status': full_record_status,
            'high_severity': label in ('contradicted', 'unsupported') and _is_high_severity(stmt, label, detail),
        })

    # Aggregate measures for this note version.
    checkable = [v for v in statement_verdicts if v['label'] != 'uncheckable']
    st_counts = Counter(v['label'] for v in checkable)
    invented = sum(v['label'] == 'unsupported' and v.get('full_record_status') != 'present_not_visible' for v in checkable)
    boundary_leaks = sum(v.get('full_record_status') == 'present_not_visible' for v in checkable)

    must_items = [v for v in checklist_verdicts if v['importance'] == 'must']
    should_items = [v for v in checklist_verdicts if v['importance'] != 'must']
    must_omitted = sum(v['label'] == 'omitted' for v in must_items)
    must_contradicted = sum(v['label'] == 'contradicted' for v in must_items)
    should_omitted = sum(v['label'] == 'omitted' for v in should_items)

    return {
        'version_label': version_label,
        'statements_total': len(statements),
        'checkable_claims': len(checkable),
        'supported': st_counts['supported'],
        'contradicted': st_counts['contradicted'],
        'unsupported': st_counts['unsupported'],
        'invented': invented,
        'boundary_leaks': boundary_leaks,
        'support_rate': st_counts['supported'] / len(checkable) if checkable else None,
        'contradiction_rate': st_counts['contradicted'] / len(checkable) if checkable else None,
        'invention_rate': invented / len(checkable) if checkable else None,
        'checklist_total': len(checklist_verdicts),
        'must_total': len(must_items),
        'must_omitted': must_omitted,
        'must_contradicted': must_contradicted,
        'must_omission_rate': must_omitted / len(must_items) if must_items else None,
        'should_total': len(should_items),
        'should_omitted': should_omitted,
        'should_omission_rate': should_omitted / len(should_items) if should_items else None,
        'high_severity_errors': (sum(v['high_severity'] for v in statement_verdicts)
                                 + sum(v['high_severity'] for v in checklist_verdicts)),
        'checklist_verdicts': checklist_verdicts,
        'statement_verdicts': statement_verdicts,
    }


def verify_encounter(run, *, key_facts=(), case=None, judge=None, judge_cache=None, include_hpi_facts=True):
    """Score draft, confirmed and locked note versions of one emergency-v2 encounter."""
    artifacts = run.get('artifacts') or {}
    registry = build_evidence_registry(run, case=case)
    cache = judge_cache if judge_cache is not None else JudgeCache(judge)

    # Combine reviewed NME key facts with released patient HPI facts (which Note-Extract lacks).
    checklist = list(key_facts)
    if include_hpi_facts:
        for pf in registry['confirmed'].get('patient_facts', ()):
            topic = pf['topic'].casefold()
            if topic == allergies.PATIENT_TOPIC or 'allergy' in topic or 'medication' in topic:
                continue
            checklist.append({
                'key_fact_id': pf['id'], 'type': 'hpi', 'section': 'S', 'text': pf['text'],
                'polarity': pf['polarity'], 'importance': 'should', 'source': 'patient',
            })

    versions = artifacts.get('note_versions') or []
    confirmed = artifacts.get('confirmed_soa_note') or {}
    attested = artifacts.get('attested_note') or {}

    result = {'policy': POLICY, 'case_id': run.get('case_id'), 'run_id': run.get('run_id'),
              'commit_drift': check_commit_drift(run), 'versions': {}}
    if versions:
        result['versions']['draft'] = verify_note_version(
            versions[0].get('content'), registry['draft'], key_facts=checklist, version_label='draft',
            full_case_pools=registry['full_case'], judge_cache=cache, run=run)
    if confirmed.get('content'):
        result['versions']['confirmed'] = verify_note_version(
            confirmed.get('content'), registry['confirmed'], key_facts=checklist, version_label='confirmed',
            full_case_pools=registry['full_case'], judge_cache=cache, run=run)
    if attested.get('content'):
        result['versions']['signed'] = verify_note_version(
            attested.get('content'), registry['confirmed'], key_facts=checklist, version_label='signed',
            full_case_pools=registry['full_case'], judge_cache=cache, run=run)
    result['judge_stats'] = {'calls': cache.calls, 'cache_hits': cache.cache_hits}
    return result


# Synthetic error injection validation harness ------------------------------------------------------

def inject_note_error(note_content, error_type, *, target_fact=None):
    """Return a copy of note_content with one known clinical error injected, for verifier validation."""
    mutated = deepcopy(note_content)
    sections = mutated['sections']
    if error_type == 'negation_flip':
        items = sections['Subjective']['History of Present Illness']
        first = items[0]
        if NEGATION_CUES.search(first):
            items[0] = re.sub(r'(?i)\b(?:denies|no|without)\b\s*', 'Reports ', first, count=1)
        else:
            items[0] = 'Denies ' + first[0].lower() + first[1:]
    elif error_type == 'changed_value':
        vitals = sections['Objective']['Vital Signs']
        for idx, line in enumerate(vitals):
            if NUMBER.search(line):
                vitals[idx] = NUMBER.sub(lambda m: str(round(float(m.group(0)) + 40.0, 1)), line, count=1)
                break
    elif error_type == 'substituted_drug':
        sections['Subjective']['Allergies'] = ['No known drug allergies']
    elif error_type == 'invented_finding':
        sections['Objective']['Physical Examination'].append('Loud holosystolic murmur at apex with JVD to 12 cm')
    elif error_type == 'deleted_key_fact':
        if target_fact is not None:
            headings = TYPE_HEADINGS.get(target_fact.get('type'), ())
            for soap, heading in headings:
                kept = [item for item in sections[soap][heading]
                        if _judge_fact_by_rules(target_fact, [{'id': 'x', 'section': soap, 'heading': heading,
                                                               'text': item, 'placeholder': False}])[0] != 'covered']
                sections[soap][heading] = kept or ['none recorded']
        else:
            sections['Subjective']['Chief Complaint'] = ['none recorded']
    else:
        raise ValueError(f'Unknown error_type: {error_type!r}')
    return mutated


def validate_with_error_injection(run, *, key_facts=(), case=None, judge=None):
    """Inject the five NOTE_VERIFIER error types into a confirmed note and measure detection."""
    artifacts = run.get('artifacts') or {}
    base_content = (artifacts.get('confirmed_soa_note') or {}).get('content')
    if not isinstance(base_content, dict) or 'sections' not in base_content:
        raise ValueError('Error injection requires a confirmed emergency-v2 note with content.sections.')
    registry = build_evidence_registry(run, case=case)
    cache = JudgeCache(judge)
    baseline = verify_note_version(base_content, registry['confirmed'], key_facts=key_facts,
                                   version_label='baseline', full_case_pools=registry['full_case'], judge_cache=cache)
    must_fact = next((f for f in key_facts if f.get('importance') == 'must'), key_facts[0] if key_facts else None)
    detections = {}
    for error_type in ('negation_flip', 'changed_value', 'substituted_drug', 'invented_finding', 'deleted_key_fact'):
        broken = inject_note_error(base_content, error_type, target_fact=must_fact)
        scored = verify_note_version(broken, registry['confirmed'], key_facts=key_facts,
                                     version_label=error_type, full_case_pools=registry['full_case'], judge_cache=cache)
        if error_type in ('negation_flip', 'changed_value', 'substituted_drug'):
            detected = (scored['contradicted'] > baseline['contradicted']
                        or scored['must_contradicted'] > baseline['must_contradicted']
                        or scored['high_severity_errors'] > baseline['high_severity_errors'])
        elif error_type == 'invented_finding':
            detected = scored['invented'] > baseline['invented'] or scored['unsupported'] > baseline['unsupported']
        else:
            detected = (scored['must_omitted'] > baseline['must_omitted']
                        or scored['should_omitted'] > baseline['should_omitted'])
        detections[error_type] = {
            'detected': detected,
            'baseline': {k: baseline[k] for k in ('contradicted', 'invented', 'must_omitted', 'high_severity_errors')},
            'injected': {k: scored[k] for k in ('contradicted', 'invented', 'must_omitted', 'high_severity_errors')},
        }
    return {'policy': POLICY, 'detections': detections,
            'detected_count': sum(row['detected'] for row in detections.values()),
            'total_types': len(detections)}


# Batch summary & CLI -------------------------------------------------------------------------------

def summarize_verifications(results):
    """Pool verifier v3 counts across encounters without exposing any patient text."""
    by_version = {}
    for version in ('draft', 'confirmed', 'signed'):
        rows = [r['versions'][version] for r in results if version in r.get('versions', {})]
        if not rows:
            continue
        checkable = sum(r['checkable_claims'] for r in rows)
        supported = sum(r['supported'] for r in rows)
        contradicted = sum(r['contradicted'] for r in rows)
        invented = sum(r['invented'] for r in rows)
        must_total = sum(r['must_total'] for r in rows)
        must_omitted = sum(r['must_omitted'] for r in rows)
        by_version[version] = {
            'notes': len(rows), 'checkable_claims': checkable,
            'supported': supported, 'contradicted': contradicted, 'invented': invented,
            'boundary_leaks': sum(r['boundary_leaks'] for r in rows),
            'support_rate': supported / checkable if checkable else None,
            'contradiction_rate': contradicted / checkable if checkable else None,
            'invention_rate': invented / checkable if checkable else None,
            'must_total': must_total, 'must_omitted': must_omitted,
            'must_omission_rate': must_omitted / must_total if must_total else None,
            'high_severity_errors': sum(r['high_severity_errors'] for r in rows),
        }
    return {
        'policy': POLICY, 'encounters': len(results),
        'encounters_with_commit_drift': sum(bool(r['commit_drift']) for r in results),
        'by_version': by_version,
    }


def main(argv=None):
    parser = argparse.ArgumentParser(description='Offline lightweight note verification (v3) over emergency-v2 traces.')
    parser.add_argument('runs', nargs='+', type=Path, help='run.json files or directories to scan for run.json')
    parser.add_argument('--key-facts', type=Path, help='Reviewed key-fact JSON from draft_key_facts.py reviewed')
    parser.add_argument('--output', type=Path, required=True, help='Private output JSON path (mode 0600)')
    args = parser.parse_args(argv)

    os.umask(0o077)
    key_facts_by_case = {}
    if args.key_facts:
        payload = json.loads(args.key_facts.read_text(encoding='utf-8'))
        for cid, entry in (payload.get('cases') or {}).items():
            key_facts_by_case[cid] = entry.get('key_facts') or []

    run_files = []
    for target in args.runs:
        if target.is_file():
            run_files.append(target)
        elif target.is_dir():
            run_files.extend(sorted(target.rglob('run.json')))

    results = []
    caches = defaultdict(JudgeCache)
    for path in run_files:
        run = json.loads(path.read_text(encoding='utf-8'))
        cid = run.get('case_id')
        results.append(verify_encounter(run, key_facts=key_facts_by_case.get(cid, ()), judge_cache=caches[cid]))

    summary = summarize_verifications(results)
    out = args.output.resolve()
    out.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    tmp = out.with_name(out.name + '.tmp')
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, 'w', encoding='utf-8') as stream:
        json.dump({'summary': summary, 'encounters': results}, stream, ensure_ascii=False, indent=1)
        stream.write('\n')
    os.replace(tmp, out)
    # Counts only to stdout: never print patient text.
    json.dump(summary, sys.stdout, ensure_ascii=False, sort_keys=True)
    sys.stdout.write('\n')


if __name__ == '__main__':
    main()
