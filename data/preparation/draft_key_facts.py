"""Draft the gold key-fact lists of emergency-v2 and the sheet in which a clinician reviews them.

A key fact is a fact that MIMIC-Note-Extract records about the patient on arrival and that the encounter
releases before documentation starts (study/NOTE_VERIFIER.md, Gold key facts). `draft` reads each arrival
row of the trimmed extract (trim_note_extract.py) and looks for released items that state it: the facts the
patient can tell, and the chart that emergency-v2 imports into OpenHIS (soap_visit.physician_chart, which
leaves out the rows that repeat the patient's story and the closing reports) with the result sections that
it releases before the diagnosis (soap_visit.RESULT_SECTIONS). Fixed rules match the two; no model is
called. A row with a released counterpart is proposed as a key fact. A row without one is listed apart, so
that the reviewer can rescue a fact the rules missed.

The clinician marks each fact blank (should), must, not_key or wrong (plus not_released on the Key facts
sheet when the rules matched the wrong item), and marks a case reviewed when its list is done. `reviewed`
reads the sheet back and keeps the lists of the reviewed cases only.

Run from the repository root on Linux or macOS; soap_visit imports POSIX modules, so on Windows use WSL:

    PYTHONPATH=simulator python data/preparation/draft_key_facts.py draft \\
        --cohort data/ED-100 \\
        --extract private/note-extract/ed100_note_extract.private.json \\
        --output private/note-extract/ed100_key_facts.draft.private.json \\
        --sheet private/note-extract/ed100_key_fact_review.private.xlsx

    PYTHONPATH=simulator python data/preparation/draft_key_facts.py reviewed \\
        --draft private/note-extract/ed100_key_facts.draft.private.json \\
        --sheet private/note-extract/ed100_key_fact_review.private.xlsx \\
        --output private/note-extract/ed100_key_facts.private.json

Every output holds credentialed note and chart text. Keep it in the authorized environment, and give the
sheet only to a reviewer that the data use agreement covers. The commands print counts only.
"""

import argparse
from collections import Counter, defaultdict
import hashlib
import io
import json
import os
from pathlib import Path
import re
import statistics
import sys

import openpyxl
from openpyxl.cell.cell import ILLEGAL_CHARACTERS_RE
from openpyxl.styles import Alignment, Font
from openpyxl.utils import get_column_letter
from openpyxl.worksheet.datavalidation import DataValidation

from sandbox.experiments.linked import ed_allergy_review as allergies
from sandbox.experiments.linked import soap_visit
from sandbox.experiments.linked.chart import HistoryChart
from sandbox.experiments.linked.contracts import digest

VERSION = 'key_facts_draft_v1'
REVIEWED_VERSION = 'key_facts_reviewed_v1'
EXTRACT_VERSION = 'note_extract_arrival_v1'
COVERAGE = 0.6        # share of a fact's content words that one released item must state
TOP_MATCHES = 3       # released items kept per fact
TEXT_LIMIT = 400      # characters of a released item shown in the draft and the sheet, around the match

# The chart sections whose rows emergency-v2 releases, both waves, before the diagnosis and the note.
RELEASED = [section for sections in soap_visit.RESULT_SECTIONS.values() for section in sections]
RELEASED_WORKUP = tuple(section for section in RELEASED if section in soap_visit.WORKUP_SECTIONS)
RELEASED_REPORTS = tuple(section for section in RELEASED if section not in soap_visit.WORKUP_SECTIONS)

# Trimmed Note-Extract section: (key-fact type, note section, sheet label).
TABLES = {
    'chief_complaint': ('complaint', 'S', 'Complaint 主诉'),
    'past_medical_history': ('history', 'S', 'Past and family history 既往史和家族史'),
    'allergies': ('allergy', 'S', 'Allergy 过敏'),
    'medications_on_admission': ('home_medication', 'S', 'Home medication 家庭用药'),
    'prior_procedures': ('earlier_procedure', 'S', 'Earlier procedure 既往操作'),
    'admission_vitals': ('vital_sign', 'O', 'Vital sign 生命体征'),
    'admission_exam': ('examination_finding', 'O', 'Examination finding 体格检查'),
    'pertinent_result_types': ('result_type', 'O', 'Result type 结果类型'),
}

# Fixed labels that handoff/mimic_ed_note.py puts in front of index-note chart rows. Cohorts prepared
# before 2026-12-08, ED-100 among them, hold the Chinese labels of that time.
LABELS = {
    'prior_history': ('Prior history:', '既往资料'),
    'admission_exam': ('Admission exam:', '入院查体'),
    'oxygen_context': ('SpO2 measurement conditions:', '血氧测量条件'),
    'peak_flow': ('Peak flow:', '峰流量'),
    'ecg': ('ECG:', '心电图'),
}

WORD = re.compile(r'[a-z0-9]+')
STOPWORDS = frozenset('''a an and are as at be been by class disease disorder for from grade h had has have he her
    his history hx in into is it its known o of on or p per post pt patient s she stage status the their there
    this to type unspecified was were which who with without'''.split())
# Spellings of one condition become one word, so that an abbreviation matches the written-out name.
CANONICAL = tuple((re.compile(pattern), f' {word} ') for pattern, word in (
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
))
NO_KNOWN = re.compile(r'(?i)no known|\bnkda\b|\bnka\b|no (?:drug )?allergies|denies (?:any )?allergies')
NONE_KNOWN_STATUSES = frozenset({'none_known', 'no_known_allergies', 'no_known_drug_allergies'})
FAMILY = re.compile(r'(?i)famil|mother|father|\bmom\b|\bdad\b|sister|brother|sibling|parent|\bsons?\b|daughter|'
                    r'aunt|uncle|cousin|\bfh\b')
# First words that name a class rather than a drug; the second word then belongs to the ingredient.
GENERIC_FIRST_WORDS = frozenset({'vitamin', 'insulin', 'calcium', 'potassium', 'sodium', 'magnesium', 'iron',
                                 'ferrous', 'fish', 'omega'})

VITALS = {  # vital type: (sheet label, pattern for a released measurement name)
    'temperature': ('Temperature', re.compile(r'(?i)\btemp')),
    'heart_rate': ('Heart rate', re.compile(r'(?i)heart rate|\bpulse\b(?! ?ox)|\bhr\b')),
    'blood_pressure': ('Blood pressure', re.compile(r'(?i)blood pressure|\bbp\b|systolic|diastolic|\b[sd]bp\b')),
    'respiratory_rate': ('Respiratory rate', re.compile(r'(?i)resp\w* rate|\brr\b')),
    'oxygen_saturation': ('Oxygen saturation', re.compile(r'(?i)o2 ?sat|oxygen saturation|\bspo2\b|pulse ?ox')),
    'weight': ('Weight', re.compile(r'(?i)\bweight\b')),
}
SYSTEMS = {'GENERAL': 'General', 'HEENT': 'HEENT', 'RESP': 'Respiratory', 'CV': 'Cardiovascular', 'GI': 'Abdomen',
           'GU': 'Genitourinary', 'EXTREM': 'Extremities', 'NEURO': 'Neurologic', 'SKIN': 'Skin',
           'PSYCH': 'Psychiatric', 'ACCESS': 'Lines and access'}

RESULT_CONTENT = {'IMAGING_STUDY': 'Imaging', 'LABORATORY_RESULTS': 'Laboratory',
                  'MICROBIOLOGY_RESULTS': 'Microbiology', 'ELECTROPHYSIOLOGY_STUDY': 'Electrophysiology'}
# Not results of the ED stay; counted per case, not listed.
EXCLUDED_CONTENT = {'CLINICAL_NOTE': 'clinical_note_types', 'PATHOLOGY_REPORT': 'pathology_types'}
# Imaging codes are read from the exam name only: a report also names earlier studies and the indication.
MODALITIES = tuple((code, re.compile(pattern)) for code, pattern in (
    ('CT', r'\bct\b|\bcta\b|computed tomograph'),
    ('MRI', r'\bmri?\b|\bmra\b|magnetic resonance'),
    ('ULTRASOUND', r'\bus\b|\bu\.s\b|ultraso|sonogra|duplex|doppler'),
    ('NUCLEAR_MEDICINE', r'nuclear|\bnm\b|v/q|scintigra|\bpet\b'),
    ('FLUOROSCOPY', r'fluoro'),
    ('ANGIOGRAPHY_IR', r'angiogra|\bcta\b|\bmra\b|emboli[sz]ation'),
    ('ECHOCARDIOGRAM', r'echocardio|\becho\b|\btte\b|\btee\b'),
    ('CARDIAC_CATHETERIZATION', r'catheteri[sz]ation|\bcath\b'),
    ('XR', r'x-?ray|radiograph|\bxr\b|\bcxr\b|portable|\bpa\b|\bap\b|\bkub\b|\bfilms?\b'),
))
BODY_PARTS = {code: re.compile(pattern) for code, pattern in {
    'CHEST_THORAX': r'chest|thora|lung|pulmonary|\bcxr\b|\bribs?\b',
    'ABDOMEN_PELVIS': r'abd|pelvi|renal|kidney|liver|hepat|gallbladder|\bruq\b|bladder|\bkub\b',
    'BRAIN': r'\bhead\b|brain|cranial',
    'HEAD_NECK_EXCL_BRAIN': r'neck|sinus|facial|orbit',
    'SPINE_ISOLATED': r'spine|lumbar|cervical|sacr',
    'LOWER_EXTREMITY': r'lower ext|\blegs?\b|knee|ankle|\bfoot\b|\bhip\b|femur|tibia',
    'UPPER_EXTREMITY': r'upper ext|\barms?\b|shoulder|elbow|wrist|\bhand\b|humer',
    'VASCULAR_SYSTEM': r'vascular|vein|venous|arter|aort|duplex|doppler|\bdvt\b',
    'HEART': r'\bheart\b|cardiac|coronary',
}.items()}
LAB_SAMPLES = {'SERUM': 'blood', 'PLASMA': 'blood', 'WHOLE_BLOOD': 'blood', 'BLOOD': 'blood', 'URINE': 'urine'}
URINE = re.compile(r'(?i)urine|urinalysis|\bua\b')
MICROBIOLOGY = {code: re.compile(pattern) for code, pattern in {
    'BLOOD_CULTURE': r'blood', 'URINE_CULTURE': r'urine', 'SPUTUM_CULTURE': r'sputum|respiratory culture|bronch',
    'STOOL_CULTURE': r'stool|fec|c\.? ?diff', 'BODY_FLUID_CULTURE': r'fluid', 'FUNGAL_STUDIES': r'fung|yeast',
    'VIRAL_PANEL_MOLECULAR': r'viral|virus|influenza|sars|covid|\brsv\b|\bpcr\b',
    'SENSITIVITY_REPORT': r'sensitiv|suscept',
}.items()}
ELECTROPHYSIOLOGY = {'ECG': re.compile(r'(?i)\becg\b|\bekg\b|electrocardiogra'),
                     'STRESS_TEST': re.compile(r'(?i)\bstress test|exercise (?:tolerance )?test'),
                     'EEG': re.compile(r'(?i)\beeg\b|electroencephal')}

KIND_LABELS = {  # how a released item is named in the sheet
    'patient_reported': '病人陈述 patient', 'patient_denied': '病人否认 patient denies',
    'triage_reason': '分诊原因 triage reason', 'history_note': '病史记录 history note',
    'prior_history': '既往资料 prior history', 'admission_exam': '入院查体 admission exam',
    'oxygen_context': '血氧测量条件 SpO2 conditions', 'peak_flow': '峰流量 peak flow', 'ecg': '心电图 ECG',
    'finding': '检查发现 finding', 'home_medication': '家庭用药 home medication',
    'current_use': '用药记录 medication record', 'allergy_record': '过敏记录 allergy record',
    'earlier_diagnosis': '既往诊断 earlier diagnosis', 'problem_list': '问题列表 problem list',
    'vital': '生命体征 vital sign', 'laboratory': '化验 laboratory', 'imaging': '影像 imaging',
    'microbiology': '微生物 microbiology',
}

# Sheet layout. The reader finds columns by these headers, so their order may change.
GUIDE, FACTS, NOT_RELEASED, CASES = '说明 Instructions', '关键事实 Key facts', '未放出 Not released', '病例 Cases'
FACT_COLUMNS = (
    ('key_fact_id', 'key_fact_id 编号', 15), ('case_id', 'case_id 病例编号', 16), ('group', 'group 疾病分组', 14),
    ('section', 'section 段落', 9), ('type', 'type 类型', 22), ('extract', 'extract 出院小结抽取的事实', 48),
    ('released', 'released 已放出的对应信息', 70), ('match', 'match 匹配方式', 16),
    ('actually_released', 'actually released 其实已放出', 14), ('verdict', 'verdict 判定', 12),
    ('comment', 'comment 备注', 30))
CASE_COLUMNS = (
    ('case_id', 'case_id 病例编号', 16), ('group', 'group 疾病分组', 14), ('status', 'status 状态', 18),
    ('key_facts', 'key facts 关键事实行数', 12), ('not_released', 'not released 未放出行数', 12),
    ('exam_normal', 'normal exam rows 正常体检行', 12), ('exam_not_assessed', 'exam not assessed 未查体检行', 12),
    ('vital_values_redacted', 'redacted vital values 被遮盖的生命体征', 12),
    ('clinical_note_types', 'clinical note result types 临床记录类结果', 12),
    ('pathology_types', 'pathology result types 病理类结果', 12), ('reviewed', 'reviewed 已审完', 12))
EXCLUDED_COUNTS = ('exam_normal', 'exam_not_assessed', 'vital_values_redacted', 'clinical_note_types',
                   'pathology_types')
VERDICTS = ('must', 'not_key', 'wrong')
KEEP_VERDICTS = (*VERDICTS, 'not_released')
GUIDE_LINES = (
    ('Key facts of the ED note', 'ED 病历的关键事实'),
    ('Each row is one fact that the discharge summary records about the patient on arrival (MIMIC-Note-Extract). '
     'The "released" column shows where the same fact was available to the physician before the note was written.',
     '每行是出院小结记录的一条入院时事实（MIMIC-Note-Extract）。"已放出的对应信息"一列给出医生写病历之前在哪里能看到同一事实。'),
    ('verdict: leave blank to keep the fact as should; write must for a fact the ED note must contain; write not_key '
     'for a correct fact that is not a key fact of this ED note, such as a normal vital sign; write wrong for an '
     'extraction error; on the Key facts sheet, write not_released if the rules matched the wrong item and the fact '
     'was not actually released before documentation.',
     '判定：留空表示保留，记为 should；填 must 表示这份 ED 病历必须包含；填 not_key 表示抽取正确但不是这份 ED 病历的关键事实，'
     '例如正常的生命体征；填 wrong 表示抽取有误；在“关键事实”页，如果规则误匹配、该事实写病历前其实未放出，填 not_released。'),
    ('Not released: the rules found no released counterpart, so the fact is proposed for removal. Write yes under '
     '"actually released" if the physician could see it before writing the note; the verdict then applies as above. '
     'Write wrong for an extraction error here too.',
     '未放出：规则没找到已放出的对应信息，建议去掉。如果医生写病历之前其实能看到，在"其实已放出"填 yes，判定照上面的规则填。'
     '抽取有误同样填 wrong。'),
    ('Cases: when every row of a case is done, write yes under "reviewed". Only reviewed cases get a list.',
     '病例：一个病例的所有行都审完后，在"已审完"填 yes。只有已审完的病例才生成清单。'),
)


def clean(text):
    return ILLEGAL_CHARACTERS_RE.sub('', ' '.join(str(text).split()))


def words(text):
    """Content words of a statement: canonical condition names, no stopwords or numbers, simple suffixes removed."""
    text = ' ' + str(text).casefold() + ' '
    for pattern, replacement in CANONICAL:
        text = pattern.sub(replacement, text)
    return {stem(word) for word in WORD.findall(text) if word not in STOPWORDS and not word.isdigit()}


def stem(word):
    for suffix in ('ing', 'ed', 'es', 's', 'e'):
        if word.endswith(suffix) and len(word) - len(suffix) >= 4:
            return word[:-len(suffix)]
    return word


def same_word(a, b):
    return a == b or (min(len(a), len(b)) >= 5 and (a.startswith(b) or b.startswith(a)))


def coverage(fact_words, item_words):
    if not fact_words:
        return 0.0
    return sum(any(same_word(word, other) for other in item_words) for word in fact_words) / len(fact_words)


def ingredient(name):
    """The drug a medication name starts with: its first word, or two when the first names a class."""
    tokens = [word for word in WORD.findall(str(name).casefold()) if not word.isdigit()]
    if tokens and tokens[0] in GENERIC_FIRST_WORDS and len(tokens) > 1:
        return ' '.join(tokens[:2])
    return tokens[0] if tokens and len(tokens[0]) > 1 else None


def names_drug(text, drug):
    return f' {drug} ' in ' ' + ' '.join(WORD.findall(str(text).casefold())) + ' '


def label_of(display):
    """Split a fixed index-note label from a chart row: (label kind or None, text without the label)."""
    display = str(display or '').strip()
    for kind, spellings in LABELS.items():
        for label in spellings:
            if display.startswith(label):
                return kind, display[len(label):].lstrip(' :：')
    return None, display


def vital_type(name):
    for kind in ('oxygen_saturation', 'temperature', 'heart_rate', 'blood_pressure', 'respiratory_rate', 'weight'):
        if VITALS[kind][1].search(str(name or '')):
            return kind
    return None


def codes(value):
    """The codes of a list such as {XR,CT}."""
    text = str(value or '').strip()
    if text.startswith('{') and text.endswith('}'):
        text = text[1:-1]
    return [code for code in (part.strip().strip('"').strip() for part in text.split(',')) if code]


def lab_sample(item):
    """blood, urine or other: the specimen of a laboratory row, from its fluid or else its name."""
    fluid = item['fluid'].casefold()
    if URINE.search(fluid or item['exam']):
        return 'urine'
    return 'blood' if not fluid or re.search(r'blood|serum|plasma', fluid) else 'other'


# Released items

def _records(chart, *sections):
    """(record_ref, record) pairs of chart sections, with the references and in the order that query() uses."""
    for section in sections:
        for entry in chart._sections.get(section, ()):
            yield entry['record_ref'], entry['record']


def _item(source, anchor, kind, text, **extra):
    text = clean(text)
    return {'source': source, 'anchor': anchor, 'kind': kind, 'text': text, 'words': words(text), **extra}


def _add_vital(found, ref, name, value, unit):
    kind = vital_type(name)
    if kind and value not in (None, ''):
        found['vital:' + kind].append(_item('chart', ref, 'vital', f'{name} {value} {unit or ""}'))


def released(case):
    """What the case releases before documentation in emergency-v2, grouped by what each item can state."""
    view, withheld = soap_visit.physician_chart(case, case['his_initial'])
    chart = HistoryChart(view)
    found = defaultdict(list)
    for fact in case['patient_initial']['patient_facts']:
        status, text = fact.get('status', 'reported'), fact.get('value')
        if status not in ('reported', 'denied') or not isinstance(text, str) or not text.strip():
            continue  # the patient answers an unknown fact with a fixed sentence (intake.patient_answer)
        item = _item('patient', fact['fact_id'], f'patient_{status}', text)
        if fact.get('topic') == allergies.PATIENT_TOPIC:
            named = fact.get('allergens') or []
            item['words'] |= words(' '.join(f"{row.get('name') or ''} {row.get('reaction') or ''}" for row in named))
            negative = status == 'denied' or (not named and NO_KNOWN.search(text))
            found['allergy_none' if negative else 'allergy'].append(item)
        elif status == 'reported':  # a denial states the absence of what an extract row records
            found['medication' if 'medication' in str(fact.get('topic')) else 'story'].append(item)
    for ref, record in _records(chart, 'current_observations'):  # the triage vital signs come first
        _add_vital(found, ref, record.get('name') or record.get('display'),
                   record.get('value_raw') or record.get('value'), record.get('unit_raw') or record.get('unit'))
    for ref, record in _records(chart, *RELEASED_WORKUP):
        kind, (label, text) = record.get('kind'), label_of(record.get('display'))
        if kind == 'triage_reason':
            found['complaint'].append(_item('chart', ref, 'triage_reason', text))
        elif kind == 'ed_collateral_history':
            # A labelled row comes from the history of the admission note; an unlabelled one tells the story.
            found['history' if label else 'story'].append(_item('chart', ref, label or 'history_note', text))
        elif kind == 'ed_diagnostic_finding':
            found['finding'].append(_item('chart', ref, label or 'finding', text))
        elif kind == 'home_medication_history':
            found['medication'].append(_item('chart', ref, 'home_medication', text))
        elif kind == 'repeat_vitals':
            for measurement in record.get('measurements') or []:
                _add_vital(found, ref, measurement.get('name'), measurement.get('value'), measurement.get('unit'))
    for ref, record in _records(chart, *RELEASED_REPORTS):
        source = str(record.get('source_kind') or '').casefold()
        name = str(record.get('name') or record.get('display') or '')
        value, unit = record.get('value_raw') or record.get('value') or '', record.get('unit_raw') or ''
        fluid = str(record.get('fluid') or '')
        if 'vitalsign' in source or 'triage' in source:
            _add_vital(found, ref, name, value, unit)
        elif 'radiolog' in source or 'imaging' in source:
            found['imaging'].append(_item('chart', ref, 'imaging', f'{name}: {value}', exam=name))
        elif 'microbio' in source:
            found['microbiology'].append(_item('chart', ref, 'microbiology', f'{name}: {value}', fluid=fluid))
        else:
            item = _item('chart', ref, 'laboratory', f'{name}: {value} {unit}', fluid=fluid, exam=name)
            found['laboratory'].append(item)
            if MICROBIOLOGY['VIRAL_PANEL_MOLECULAR'].search(name.casefold()):
                found['microbiology'].append(item)  # a viral PCR is reported with the laboratory results
    for ref, record in _records(chart, 'allergy_items'):
        found['allergy'].append(_item('chart', ref, 'allergy_record',
                                      ' '.join(str(record.get(key) or '') for key in ('name', 'reaction'))))
    for ref, record in _records(chart, 'allergy_record'):
        if record.get('status') in NONE_KNOWN_STATUSES:
            found['allergy_none'].append(_item('chart', ref, 'allergy_record', 'No known allergies'))
    for ref, record in _records(chart, 'current_use_items'):
        text = ' '.join(str(record.get(key) or '')
                        for key in ('name', 'drug_name', 'strength', 'dose', 'dose_unit', 'route', 'frequency'))
        found['medication'].append(_item('chart', ref, 'current_use', text))
    for section, kind in (('diagnoses', 'earlier_diagnosis'), ('problem_items', 'problem_list')):
        for ref, record in _records(chart, section):
            if record.get('display'):
                found['history'].append(_item('chart', ref, kind, record['display']))
    return found, withheld


# Candidate facts from the extract

def _fact(text, match_texts=(), part='', polarity='positive', **detail):
    return {'text': clean(text), 'match_texts': [clean(t) for t in match_texts if t], 'part': part,
            'polarity': polarity, **detail}


def _vital_facts(row, excluded):
    def value(key):
        return row.get(key) if row.get(key) not in (None, '') else None

    temperature = (f"{row['temperature_f']} °F" if value('temperature_f')
                   else f"{row['temperature_c']} °C" if value('temperature_c') else None)
    systolic, diastolic = value('bp_systolic'), value('bp_diastolic')
    pressure = f'{systolic or "?"}/{diastolic or "?"}' if systolic or diastolic else None
    saturation = value('o2_saturation')
    if saturation:
        support = ' '.join(str(row[key]) for key in ('o2_support_method', 'o2_support_lpm') if value(key))
        saturation = f'{saturation}%' + (f' ({support})' if support else '')
    weight = ' '.join(str(row[key]) for key in ('weight_value', 'weight_unit') if value(key)) or None
    shown = {'temperature': (temperature, ('temperature_redacted',)),
             'heart_rate': (value('heart_rate'), ('heart_rate_redacted',)),
             'blood_pressure': (pressure, ('bp_systolic_redacted', 'bp_diastolic_redacted')),
             'respiratory_rate': (value('respiratory_rate'), ()),
             'oxygen_saturation': (saturation, ()), 'weight': (weight, ())}
    for kind, (text, flags) in shown.items():
        if text:
            yield _fact(f'{VITALS[kind][0]} {text}', part=kind)
        elif any(row.get(flag) == 'true' for flag in flags):
            excluded['vital_values_redacted'] += 1


def _facts_of(table, row, excluded):
    if table == 'chief_complaint':
        yield _fact(row.get('text') or '', [row.get('text')])
    elif table == 'past_medical_history':
        concept = row.get('concept_name') or ''
        subject = 'family' if row.get('subject') == 'FAMILY' else 'patient'
        qualifiers = [subject + (f": {row['family_relation']}" if row.get('family_relation') else '')]
        qualifiers += [str(row[key]).casefold() for key in ('temporal_status', 'category') if row.get(key)]
        yield _fact(f"{concept} ({', '.join(qualifiers)})", [concept], subject=subject)
    elif table == 'allergies':
        title, standard = row.get('title') or '', row.get('title_std') or ''
        text = title + (f' ({standard})' if standard and standard.casefold() != title.casefold() else '')
        negative = bool(NO_KNOWN.search(title) or NO_KNOWN.search(standard))
        yield _fact(text, [title, standard], polarity='negative' if negative else 'positive')
    elif table == 'medications_on_admission':
        dose = (' '.join(str(row[key]) for key in ('dose_value', 'dose_unit') if row.get(key))
                if row.get('dose_redacted') != 'true' else '')
        parts = [row.get('name'), row.get('strength'), dose, row.get('route'), row.get('frequency')]
        if row.get('prn') == 'true':
            parts.append('as needed' + (f" for {row['prn_condition']}" if row.get('prn_condition') else ''))
        if row.get('hold') == 'true':
            parts.append('held' + (f" ({row['hold_condition']})" if row.get('hold_condition') else ''))
        yield _fact(' '.join(str(part) for part in parts if part), drug=ingredient(row.get('name') or ''))
    elif table == 'prior_procedures':
        yield _fact(row.get('title') or '', [row.get('title')])
    elif table == 'admission_vitals':
        yield from _vital_facts(row, excluded)
    elif table == 'admission_exam':
        status = row.get('status')
        if status != 'ABNORMAL':
            excluded['exam_normal' if status == 'NORMAL' else 'exam_not_assessed'] += 1
            return
        system = row.get('system') or ''
        findings = row.get('abnormal_findings') or ''
        yield _fact(f'{SYSTEMS.get(system, system)}: {findings}', [findings], part=system)
    elif table == 'pertinent_result_types':
        content = row.get('content_type')
        if content in EXCLUDED_CONTENT:
            excluded[EXCLUDED_CONTENT[content]] += 1
            return
        found = {column: codes(row.get(column)) for column in ('imaging_modalities', 'body_parts', 'lab_sample_types',
                                                                'microbiology_types', 'electrophysiology_types')}
        listed = ', '.join(code for column in found.values() for code in column)
        yield _fact(f"{RESULT_CONTENT.get(content, content)}: {listed or 'type not stated'}", part=content or '',
                    result_codes={column: values for column, values in found.items() if values})


def candidate_facts(case_id, rows):
    """Every key-fact candidate of one case, and the rows it leaves out, counted."""
    facts, excluded = [], Counter()
    for table, (kind, section, _) in TABLES.items():
        for index, row in enumerate(rows.get(table) or []):
            for fact in _facts_of(table, row, excluded):
                fact.update(table=table, type=kind, section=section, row=index)
                fact['key_fact_id'] = 'K-' + digest([case_id, table, index, fact['part'], fact['text']])[:12]
                facts.append(fact)
    return facts, excluded


# Matching

def _result_items(fact, found):
    content, listed = fact['part'], fact['result_codes']
    if content == 'IMAGING_STUDY':
        wanted = set(listed.get('imaging_modalities', ())) & {code for code, _ in MODALITIES}
        parts = set(listed.get('body_parts', ())) & set(BODY_PARTS)
        for item in found['imaging']:
            exam = item['exam'].casefold()
            shown = {code for code, pattern in MODALITIES if pattern.search(exam)} or {'XR'}  # a plain film
            regions = {part for part, pattern in BODY_PARTS.items() if pattern.search(exam)}
            if (not wanted or wanted & shown) and (not parts or not regions or parts & regions):
                yield item
    elif content == 'LABORATORY_RESULTS':
        samples = {LAB_SAMPLES.get(code) for code in listed.get('lab_sample_types', ())} - {None}
        for item in found['laboratory']:
            if not samples or lab_sample(item) in samples:
                yield item
    elif content == 'MICROBIOLOGY_RESULTS':
        kinds = [MICROBIOLOGY[code] for code in listed.get('microbiology_types', ()) if code in MICROBIOLOGY]
        for item in found['microbiology']:
            text = (item['fluid'] + ' ' + item['text']).casefold()
            if not kinds or any(pattern.search(text) for pattern in kinds):
                yield item
    elif content == 'ELECTROPHYSIOLOGY_STUDY':
        # A study type the rules do not know may be any of them.
        studies = [code for code in listed.get('electrophysiology_types', ()) if code in ELECTROPHYSIOLOGY]
        for item in found['finding'] + found['laboratory']:
            if any((code == 'ECG' and item['kind'] == 'ecg') or ELECTROPHYSIOLOGY[code].search(item['text'])
                   for code in studies or ELECTROPHYSIOLOGY):
                yield item


POOLS = {'complaint': ('complaint', 'story'), 'history': ('history', 'story'),
         'earlier_procedure': ('history', 'story'), 'allergy': ('allergy',), 'examination_finding': ('finding',)}


def match(fact, found):
    """The released items that state a fact, best first, and the rule that matched them."""
    kind, terms = fact['type'], ()
    if kind == 'home_medication':
        drug, terms = fact['drug'], (fact['drug'],)

        def named(item):  # a chart row also matches when its own first word is in the extract row
            other = ingredient(item['text']) if item['source'] == 'chart' else None
            return names_drug(item['text'], drug) or (other and names_drug(fact['text'], other))

        scored, rule = [(1.0, item) for item in found['medication'] if drug and named(item)], 'ingredient'
    elif kind == 'vital_sign':
        scored, rule = [(1.0, item) for item in found['vital:' + fact['part']]], 'vital type'
    elif kind == 'result_type':
        scored, rule = [(1.0, item) for item in _result_items(fact, found)], 'result type'
    elif kind == 'allergy' and fact['polarity'] == 'negative':
        scored, rule = [(1.0, item) for item in found['allergy_none']], 'no known allergies'
    else:
        texts = [words(text) for text in fact['match_texts']]
        terms = sorted({word for text in texts for word in text}, key=len, reverse=True)
        pool = [item for name in POOLS[kind] for item in found[name]]
        if fact.get('subject') == 'family':  # a family history needs a statement about a relative
            pool = [item for item in pool if FAMILY.search(item['text'])]
        scored = [(max(coverage(text, item['words']) for text in texts), item) for item in pool] if texts else []
        rule = 'words'
    kept = [(score, item) for score, item in scored if score >= COVERAGE]
    kept.sort(key=lambda pair: -pair[0])  # stable: equal scores keep the order in which items were found
    matches = [{'source': item['source'], 'anchor': item['anchor'], 'kind': item['kind'],
                'text': snippet(item['text'], terms), 'score': round(score, 2)} for score, item in kept[:TOP_MATCHES]]
    return matches, (rule if matches else None)


def snippet(text, terms=()):
    """A long text cut to TEXT_LIMIT characters around the first term it contains, or from its start."""
    if len(text) <= TEXT_LIMIT:
        return text
    lowered = text.casefold()
    found = [lowered.find(term) for term in terms if term and lowered.find(term) >= 0]
    start = max(0, min(found) - TEXT_LIMIT // 3) if found else 0
    return ('…' if start else '') + text[start:start + TEXT_LIMIT] + ('…' if start + TEXT_LIMIT < len(text) else '')


# Draft

def sha256_file(path):
    return hashlib.sha256(Path(path).read_bytes()).hexdigest()


def load_cohort(root):
    manifest = json.loads((root / 'manifest.json').read_text(encoding='utf-8'))
    cases = {}
    for entry in manifest['cases']:
        case = json.loads((root / entry['path']).read_text(encoding='utf-8'))
        if case.get('case_id') != entry['case_id'] or entry['case_id'] in cases:
            raise ValueError('The manifest and its case files disagree')
        cases[entry['case_id']] = case
    return dict(sorted(cases.items())), sha256_file(root / 'manifest.json')


def load_extract(path, cohort_root, cases):
    extract = json.loads(Path(path).read_text(encoding='utf-8'))
    if extract.get('version') != EXTRACT_VERSION or extract.get('scope') != 'evaluator_only':
        raise ValueError(f'The extract is not a {EXTRACT_VERSION} evaluator-only file')
    recorded = (extract.get('cohort') or {}).get('reference_sha256')
    if recorded != sha256_file(cohort_root / 'reference.private.json'):
        raise ValueError('The extract was trimmed for another cohort reference')
    unknown = set(extract['cases']) - set(cases)
    if unknown:
        raise ValueError(f'The extract holds {len(unknown)} cases that the cohort lacks')
    return extract


def draft(cohort_root, extract_path):
    cohort_root = Path(cohort_root)
    cases, manifest_hash = load_cohort(cohort_root)
    extract = load_extract(extract_path, cohort_root, cases)
    lists = {}
    for case_id, case in cases.items():
        if case_id not in extract['cases']:
            continue
        found, withheld = released(case)
        facts, excluded = candidate_facts(case_id, extract['cases'][case_id])
        for fact in facts:
            fact['matches'], fact['rule'] = match(fact, found)
            fact['proposed'] = 'keep' if fact['matches'] else 'not_released'
            fact.pop('match_texts')
        lists[case_id] = {'group': case.get('group'), 'candidates': facts, 'excluded': dict(sorted(excluded.items())),
                          'withheld_record_refs': withheld['withheld_record_refs']}
    return {
        'version': VERSION, 'scope': 'evaluator_only',
        'source': {'cohort_manifest_sha256': manifest_hash, 'extract_sha256': sha256_file(extract_path),
                   'extract_version': extract['version'], 'release_policy': soap_visit.POLICY,
                   'released_sections': RELEASED,
                   'match_policy': {'word_coverage': COVERAGE, 'top_matches': TOP_MATCHES, 'text_limit': TEXT_LIMIT}},
        'groups': {case_id: case.get('group') for case_id, case in cases.items()},
        'no_extract_cases': [case_id for case_id in cases if case_id not in extract['cases']],
        'cases': lists,
    }


def _spread(values):
    values = sorted(values)
    if not values:
        return {}
    quartiles = statistics.quantiles(values, n=4, method='inclusive') if len(values) > 1 else [values[0]] * 3
    return {'min': values[0], 'q1': quartiles[0], 'median': quartiles[1], 'q3': quartiles[2], 'max': values[-1]}


def draft_counts(payload):
    """Counts of a draft, by table, by group and per case; no text."""
    by_table, by_group, excluded, per_case = defaultdict(Counter), defaultdict(Counter), Counter(), defaultdict(list)
    for case in payload['cases'].values():
        rows = Counter(fact['proposed'] for fact in case['candidates'])
        for fact in case['candidates']:
            by_table[fact['table']][fact['proposed']] += 1
        by_group[str(case['group'])].update({'cases': 1, 'key_facts': rows['keep'],
                                             'not_released': rows['not_released']})
        excluded.update(case['excluded'])
        per_case['candidates'].append(len(case['candidates']))
        per_case['key_facts'].append(rows['keep'])
        per_case['not_released'].append(rows['not_released'])
    total = sum(by_table.values(), Counter())
    return {'cohort_cases': len(payload['groups']), 'cases_with_extract': len(payload['cases']),
            'cases_without_extract': len(payload['no_extract_cases']),
            'candidates': sum(total.values()), 'key_facts': total['keep'], 'not_released': total['not_released'],
            'by_table': {table: {'key_facts': counts['keep'], 'not_released': counts['not_released']}
                         for table, counts in sorted(by_table.items())},
            'by_group': {group: dict(counts) for group, counts in sorted(by_group.items())},
            'excluded_rows': dict(sorted(excluded.items())),
            'per_case': {name: _spread(values) for name, values in per_case.items()}}


# Files

def write_private(path, data):
    """Write bytes that only the owner can read, replacing the file whole."""
    path = Path(path)
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    temporary = path.with_name(path.name + '.tmp')
    temporary.unlink(missing_ok=True)
    descriptor = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    with os.fdopen(descriptor, 'wb') as stream:
        stream.write(data)
    os.replace(temporary, path)


def json_bytes(payload):
    return (json.dumps(payload, ensure_ascii=False, indent=1) + '\n').encode('utf-8')


def _cell(sheet, row, column, value, wrap=False):
    cell = sheet.cell(row=row, column=column,
                      value=ILLEGAL_CHARACTERS_RE.sub('', value) if isinstance(value, str) else value)
    if isinstance(cell.value, str) and cell.value.startswith('='):
        cell.data_type = 's'  # text, never a formula
    if wrap:
        cell.alignment = Alignment(wrap_text=True, vertical='top')
    return cell


def _runs(numbers):
    """Consecutive runs of sorted row numbers, as (first, last) pairs."""
    runs = []
    for number in numbers:
        if runs and number == runs[-1][1] + 1:
            runs[-1][1] = number
        else:
            runs.append([number, number])
    return [tuple(run) for run in runs]


def _table(sheet, columns, rows, choices):
    for number, (_, header, width) in enumerate(columns, 1):
        _cell(sheet, 1, number, header).font = Font(bold=True)
        sheet.column_dimensions[get_column_letter(number)].width = width
    keys = [key for key, _, _ in columns]
    for row_number, row in enumerate(rows, 2):
        for number, key in enumerate(keys, 1):
            _cell(sheet, row_number, number, row.get(key), wrap=key in ('extract', 'released'))
    sheet.freeze_panes = 'A2'
    if rows:
        sheet.auto_filter.ref = f'A1:{get_column_letter(len(keys))}{len(rows) + 1}'
    for key, (values, rows_allowed) in choices.items():
        if not rows_allowed:
            continue
        letter = get_column_letter(keys.index(key) + 1)
        validation = DataValidation(type='list', formula1='"' + ','.join(values) + '"', allow_blank=True,
                                    showErrorMessage=True, errorTitle='TwinHospital',
                                    error='Choose a value from the list, or leave the cell blank.')
        sheet.add_data_validation(validation)
        for first, last in _runs(rows_allowed):
            validation.add(f'{letter}{first}:{letter}{last}')


def _fact_row(case_id, group, fact):
    released_text = '\n'.join(f"[{KIND_LABELS.get(m['kind'], m['kind'])}] {m['text']}" for m in fact['matches'])
    best = max((m['score'] for m in fact['matches']), default=None)
    return {'key_fact_id': fact['key_fact_id'], 'case_id': case_id, 'group': group, 'section': fact['section'],
            'type': TABLES[fact['table']][2], 'extract': fact['text'], 'released': released_text,
            'match': f"{fact['rule']} {best:.2f}" if fact['rule'] == 'words' else fact['rule'] or '无 none'}


def _fact_columns(proposed):
    return [column for column in FACT_COLUMNS if proposed == 'not_released' or column[0] != 'actually_released']


def write_sheet(payload, path):
    workbook = openpyxl.Workbook()
    guide = workbook.active
    guide.title = GUIDE
    guide.column_dimensions['A'].width = 90
    guide.column_dimensions['B'].width = 70
    for number, (english, chinese) in enumerate(GUIDE_LINES, 1):
        _cell(guide, number, 1, english, wrap=True).font = Font(bold=number == 1)
        _cell(guide, number, 2, chinese, wrap=True).font = Font(bold=number == 1)
    rows = defaultdict(list)
    for case_id, case in payload['cases'].items():
        for fact in case['candidates']:
            rows[fact['proposed']].append(_fact_row(case_id, case['group'], fact))
    for proposed, name in (('keep', FACTS), ('not_released', NOT_RELEASED)):
        listed = range(2, len(rows[proposed]) + 2)
        allowed = KEEP_VERDICTS if proposed == 'keep' else VERDICTS
        choices = {'verdict': (allowed, listed)}
        if proposed == 'not_released':
            choices['actually_released'] = (('yes',), listed)
        _table(workbook.create_sheet(name), _fact_columns(proposed), rows[proposed], choices)
    case_rows = []
    for case_id, group in payload['groups'].items():
        case = payload['cases'].get(case_id)
        row = {'case_id': case_id, 'group': group, 'status': '草稿 draft' if case else '无抽取 no extract'}
        if case:
            proposed = Counter(fact['proposed'] for fact in case['candidates'])
            row.update(key_facts=proposed['keep'], not_released=proposed['not_released'],
                       **{key: case['excluded'].get(key, 0) for key in EXCLUDED_COUNTS})
        case_rows.append(row)
    reviewable = [number for number, row in enumerate(case_rows, 2) if row['case_id'] in payload['cases']]
    _table(workbook.create_sheet(CASES), CASE_COLUMNS, case_rows, {'reviewed': (('yes',), reviewable)})
    buffer = io.BytesIO()
    workbook.save(buffer)
    write_private(path, buffer.getvalue())


# Review

def _sheet_rows(workbook, name, columns):
    if name not in workbook.sheetnames:
        raise ValueError(f'The sheet {name!r} is missing')
    rows = workbook[name].iter_rows(values_only=True)
    header = next(rows, ())
    position = {cell: index for index, cell in enumerate(header) if cell is not None}
    missing = [title for _, title, _ in columns if title not in position]
    if missing:
        raise ValueError(f'The sheet {name!r} lacks the columns {missing}')
    for number, values in enumerate(rows, 2):
        if all(value in (None, '') for value in values):
            continue
        yield number, {key: values[position[title]] if position[title] < len(values) else None
                       for key, title, _ in columns}


def _choice(value, allowed, where):
    text = '' if value is None else str(value).strip().casefold()
    if text not in ('', *allowed):
        raise ValueError(f'{where}: {value!r} is not one of {", ".join(allowed)} or blank')
    return text


def _verdicts(workbook, payload):
    """Each fact's (verdict, rescued), read from both fact sheets."""
    facts = {fact['key_fact_id']: fact for case in payload['cases'].values() for fact in case['candidates']}
    verdicts = {}
    for proposed, name in (('keep', FACTS), ('not_released', NOT_RELEASED)):
        for number, row in _sheet_rows(workbook, name, _fact_columns(proposed)):
            where = f'{name} row {number}'
            fact_id = row['key_fact_id']
            if fact_id not in facts or facts[fact_id]['proposed'] != proposed:
                raise ValueError(f'{where}: {fact_id!r} is not a fact of this sheet')
            if fact_id in verdicts:
                raise ValueError(f'{where}: {fact_id!r} appears twice')
            allowed = KEEP_VERDICTS if proposed == 'keep' else VERDICTS
            verdict = _choice(row['verdict'], allowed, where)
            rescued = proposed == 'not_released' and _choice(row['actually_released'], ('yes',), where) == 'yes'
            if proposed == 'not_released' and verdict == 'must' and not rescued:
                raise ValueError(f'{where}: a must fact needs yes under "actually released"')
            verdicts[fact_id] = (verdict, rescued)
    absent = sorted(set(facts) - set(verdicts))
    if absent:
        raise ValueError(f'{len(absent)} facts of the draft are missing from the sheet, first {absent[0]!r}')
    return verdicts


def _reviewed_cases(workbook, payload):
    reviewed = set()
    columns = [column for column in CASE_COLUMNS if column[0] in ('case_id', 'reviewed')]
    for number, row in _sheet_rows(workbook, CASES, columns):
        where = f'{CASES} row {number}'
        if _choice(row['reviewed'], ('yes',), where) == 'yes':
            if row['case_id'] not in payload['cases']:
                raise ValueError(f'{where}: {row["case_id"]!r} has no draft list')
            reviewed.add(row['case_id'])
    return reviewed


def read_review(payload, sheet_path):
    """The key-fact lists of the cases that the reviewer marked reviewed, and counts of every verdict."""
    workbook = openpyxl.load_workbook(sheet_path, read_only=True, data_only=True)
    try:
        verdicts, reviewed = _verdicts(workbook, payload), _reviewed_cases(workbook, payload)
    finally:
        workbook.close()
    counts, lists = Counter(), {}
    for case_id, case in payload['cases'].items():
        if case_id not in reviewed:
            counts['cases_not_reviewed'] += 1
            continue
        counts['cases_reviewed'] += 1
        kept = []
        for fact in case['candidates']:
            verdict, rescued = verdicts[fact['key_fact_id']]
            counts['rows_reviewed'] += 1
            if fact['proposed'] == 'not_released':
                counts['rescued' if rescued else 'not_released_confirmed'] += 1
            if verdict == 'not_released':
                counts['not_released_by_reviewer'] += 1
                continue
            if verdict in ('not_key', 'wrong'):
                counts[verdict] += 1  # wrong, over both sheets, measures the extraction error rate
                continue
            if fact['proposed'] == 'not_released' and not rescued:
                continue
            counts[verdict or 'should'] += 1
            kept.append({'key_fact_id': fact['key_fact_id'], 'table': fact['table'], 'type': fact['type'],
                         'section': fact['section'], 'text': fact['text'], 'importance': verdict or 'should',
                         'anchors': [{key: m[key] for key in ('source', 'anchor', 'kind')} for m in fact['matches']],
                         'rescued_by_reviewer': rescued})
        counts['key_facts'] += len(kept)
        lists[case_id] = {'group': case['group'], 'key_facts': kept}
    counts['cases_without_extract'] = len(payload['no_extract_cases'])
    return {'version': REVIEWED_VERSION, 'scope': 'evaluator_only',
            'source': {'draft_version': payload['version'], 'draft_sha256': digest(payload),
                       'sheet_sha256': sha256_file(sheet_path)},
            'not_reviewed_cases': sorted(set(payload['cases']) - reviewed),
            'no_extract_cases': payload['no_extract_cases'], 'cases': lists,
            'counts': {key: counts[key] for key in (
                'cases_reviewed', 'cases_not_reviewed', 'cases_without_extract', 'rows_reviewed', 'key_facts',
                'must', 'should', 'not_key', 'wrong', 'rescued', 'not_released_confirmed',
                'not_released_by_reviewer')}}


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    commands = parser.add_subparsers(dest='command', required=True)
    first = commands.add_parser('draft', help='Draft the lists and write the review sheet')
    first.add_argument('--cohort', type=Path, required=True, help='Cohort folder with manifest.json')
    first.add_argument('--extract', type=Path, required=True, help='Output of trim_note_extract.py')
    first.add_argument('--output', type=Path, required=True, help='Evaluator-only draft JSON to write')
    first.add_argument('--sheet', type=Path, required=True, help='Review workbook (.xlsx) to write')
    second = commands.add_parser('reviewed', help='Read the reviewed sheet back')
    second.add_argument('--draft', type=Path, required=True, help='Draft JSON written by draft')
    second.add_argument('--sheet', type=Path, required=True, help='The review workbook, filled in')
    second.add_argument('--output', type=Path, required=True, help='Evaluator-only key-fact lists to write')
    args = parser.parse_args(argv)
    os.umask(0o077)
    if args.command == 'draft':
        payload = draft(args.cohort.resolve(), args.extract.resolve())
        write_private(args.output.resolve(), json_bytes(payload))
        write_sheet(payload, args.sheet.resolve())
        counts = draft_counts(payload)
    else:
        payload = json.loads(args.draft.resolve().read_text(encoding='utf-8'))
        if payload.get('version') != VERSION:
            raise ValueError(f'The draft is not a {VERSION} file')
        result = read_review(payload, args.sheet.resolve())
        write_private(args.output.resolve(), json_bytes(result))
        counts = result['counts']
    # Counts only: the outputs hold credentialed note and chart text.
    json.dump(counts, sys.stdout, ensure_ascii=False, sort_keys=True)
    sys.stdout.write('\n')


if __name__ == '__main__':
    main()
