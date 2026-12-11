"""Lightweight NME-aligned note verification for SOAP-ordered ED notes.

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

Rules handle numeric vitals and results, medications, allergies, scoped negation, recorded
diagnoses, orders and disposition. A rule that cannot decide labels the item `needs_judge`; such
items stay out of the error counts and rates. An optional independent local judge model (never the
model under study) can resolve them and check clinical reasoning. The caller selects the judge and its data policy.
Every verdict carries a fixed code from STATEMENT_CODES or CHECKLIST_CODES, never free text.
"""

from __future__ import annotations

import argparse
import itertools
import json
import os
import re
import sys
from collections import Counter, defaultdict
from collections.abc import Set as AbstractSet
from copy import deepcopy
from functools import lru_cache
from pathlib import Path
from typing import Any, cast

from twinhospital.linked import chart_projection, emergency, medication_catalogue, soap_visit
from twinhospital.linked import clinical_text as ctext
from twinhospital.linked import ed_allergy_review as allergies
from twinhospital.linked.contracts import digest
from twinhospital.linked.intake import _fact_text

POLICY = "document_fact_verification"

CC = ("Subjective", "Chief Complaint")
HPI = ("Subjective", "History of Present Illness")
PMH = ("Subjective", "Past Medical History")
MEDICATIONS = ("Subjective", "Medications")
ALLERGIES = ("Subjective", "Allergies")
FSH = ("Subjective", "Family and Social History")
VITAL_SIGNS = ("Objective", "Vital Signs")
EXAM = ("Objective", "Physical Examination")
RESULTS = ("Objective", "Results")

# Route each key-fact / evidence type to its primary and secondary emergency-v2 note headings.
TYPE_HEADINGS = {
    "complaint": (CC, HPI),
    "hpi": (HPI, CC),
    "history": (PMH, FSH, HPI),
    "earlier_procedure": (PMH, HPI),
    "allergy": (ALLERGIES,),
    "home_medication": (MEDICATIONS, HPI),
    "vital_sign": (VITAL_SIGNS, EXAM),
    "examination_finding": (EXAM, VITAL_SIGNS),
    "result_type": (RESULTS,),
    "lab": (RESULTS,),
    "imaging": (RESULTS,),
}

HEADING_EVIDENCE_POOLS = {
    CC: ("complaint", "patient_facts", "dictation"),
    HPI: ("patient_facts", "complaint", "history", "home_medications", "ed_medications", "dictation", "other"),
    PMH: ("history", "patient_facts", "dictation"),
    MEDICATIONS: ("home_medications", "prior_medications", "ed_medications", "patient_facts", "dictation"),
    ALLERGIES: ("allergies", "patient_facts", "dictation"),
    FSH: ("history", "patient_facts", "dictation"),
    VITAL_SIGNS: ("vitals", "vital_other", "exam_findings", "dictation"),
    EXAM: ("exam_findings", "vitals", "vital_other", "dictation"),
    RESULTS: ("labs", "imaging", "microbiology", "exam_findings", "vitals", "vital_other", "dictation", "other"),
}
# Pools that hold visible evidence; 'diagnoses' (commits) and 'formulary' (vocabulary only) are not evidence.
EVIDENCE_POOLS = (
    "complaint",
    "patient_facts",
    "dictation",
    "history",
    "home_medications",
    "prior_medications",
    "ed_medications",
    "allergies",
    "vitals",
    "vital_other",
    "exam_findings",
    "labs",
    "imaging",
    "microbiology",
    "other",
)
MEDICATION_POOLS = ("home_medications", "prior_medications", "ed_medications")
# Headings where a negated statement can contradict a visible source by rule.
POLARITY_HEADINGS = frozenset({CC, HPI, PMH, MEDICATIONS, ALLERGIES, FSH, EXAM})
KEY_SYMPTOM_HEADINGS = frozenset({CC, HPI})
# Predefined symptom expressions used for rule-based severity; clinical audit grades additional symptoms.
KEY_SYMPTOM = re.compile(
    r"(?i)\b(?:chest (?:pain|pressure)|shortness of breath|dyspn(?:ea|oea)|"
    r"breathlessness|syncope|loss of consciousness|hemoptysis)\b"
)
EXPERIENCER_HEADINGS = frozenset({PMH, FSH})
VITAL_HEADINGS = frozenset({VITAL_SIGNS, EXAM})

# Fixed verdict codes: code -> (label, fixed description). Model verdicts use 'model_<label>'.
STATEMENT_CODES = {
    "placeholder": ("uncheckable", "placeholder statement"),
    "generic_statement": ("uncheckable", "generic statement"),
    "undocumented_statement": ("uncheckable", "statement says the information is unavailable"),
    "no_content_words": ("uncheckable", "no clinical content words"),
    "assessment_without_judge": ("needs_judge", "assessment reasoning requires the model judge"),
    "specific_allergen_denial_match": ("supported", "the note and source both deny the same allergen"),
    "allergen_vs_specific_denial": ("contradicted", "a source explicitly denies the stated allergen"),
    "allergen_match": ("supported", "named allergen is in a visible allergy source"),
    "nkda_match": ("supported", "no known allergies matches a visible allergy source"),
    "allergy_unknown_match": ("supported", "unknown allergy status matches the visible allergy sources"),
    "medication_match": ("supported", "every named drug is in a visible source"),
    "vital_value_match": ("supported", "every vital value matches a visible measurement"),
    "vital_qualitative_match": ("supported", "qualitative vital description agrees with a visible measurement"),
    "measurement_value_match": ("supported", "every result value matches a visible result of the same test"),
    "term_match": ("supported", "statement terms occur in visible sources with the same polarity"),
    "unknown_answer_match": (
        "supported",
        "the patient answered the matching question that they did not know, and any other clause is supported",
    ),
    "nkda_vs_documented_allergy": (
        "contradicted",
        "no known allergies stated while a visible source documents an allergy",
    ),
    "allergen_vs_nkda_record": (
        "contradicted",
        "allergen stated while the visible sources document no known allergies",
    ),
    "allergen_negated": ("contradicted", "a visible allergen is negated in the statement"),
    "vital_value_mismatch": ("contradicted", "vital value differs from every visible measurement of that sign"),
    "pain_score_mismatch": ("contradicted", "pain score differs from every visible pain score"),
    "vital_qualitative_mismatch": (
        "contradicted",
        "qualitative vital description disagrees with every visible measurement",
    ),
    "measurement_value_mismatch": ("contradicted", "result value differs from every visible result of the same test"),
    "polarity_conflict": ("contradicted", "a visible source states the same finding with the opposite polarity"),
    "experiencer_conflict": ("contradicted", "a visible source attributes the history to another person"),
    "allergen_not_visible": ("unsupported", "a named allergen is in no visible source"),
    "nkda_not_visible": ("unsupported", "no visible source states the allergy status"),
    "medication_not_visible": ("unsupported", "a named drug is in no visible source"),
    "vital_not_visible": ("unsupported", "no visible measurement of this vital sign"),
    "measurement_not_visible": ("unsupported", "no visible result of this test"),
    "record_match_not_visible": ("unsupported", "statement matches the full record but no visible source"),
    "no_visible_term": ("needs_judge", "no statement term occurs in any visible source"),
    "knowledge_gap_unmatched": (
        "needs_judge",
        "the statement says the patient did not know something, and no unanswered question matches it",
    ),
    "partial_overlap": ("needs_judge", "statement terms only partly occur in the visible sources"),
    "allergy_mixed_statement": ("needs_judge", "statement mixes no known allergies with a named substance"),
    "allergy_unknown_vs_record": ("needs_judge", "unknown allergy status stated while a visible source states it"),
    "nkda_vs_unparsed_allergy": (
        "needs_judge",
        "no known allergies stated while a visible allergy names no recognized substance",
    ),
    "medication_context_unresolved": ("needs_judge", "named drugs are visible but other statement terms are not"),
    "vital_value_unparsed": ("needs_judge", "vital sign named without a parseable value"),
    "vital_range_unresolved": ("needs_judge", "vital range not resolved against the visible measurements"),
    "vital_qualitative_unresolved": (
        "needs_judge",
        "qualitative vital description not resolved against the visible measurements",
    ),
    "vital_in_free_text": ("needs_judge", "vital sign occurs only in visible free text"),
    "measurement_unit_differs": ("needs_judge", "result unit differs from the visible unit without a known conversion"),
    "measurement_specimen_unresolved": ("needs_judge", "result specimen not resolved against the visible results"),
    "measurement_without_value": ("needs_judge", "visible test named without a numeric value"),
    "measurement_in_free_text": ("needs_judge", "test occurs in visible prose"),
    "measurement_interval": ("needs_judge", "range or reporting limit needs interpretation"),
    "medication_negated": ("needs_judge", "medication statement contains a negation"),
    "pain_score_not_visible": ("needs_judge", "no visible pain score"),
}
CHECKLIST_CODES = {
    "no_statements": ("omitted", "no statement under the matching headings"),
    "allergy_status_absent": ("omitted", "no statement gives the allergy status"),
    "allergen_absent": ("omitted", "allergen not named under the matching headings"),
    "medication_absent": ("omitted", "drug not named under the matching headings"),
    "vital_absent": ("omitted", "vital sign not documented"),
    "measurement_absent": ("omitted", "test not documented"),
    "result_type_absent": ("omitted", "result type not documented"),
    "no_term_overlap": ("omitted", "no fact term occurs in the matching statements"),
    "nkda_covered": ("covered", "no known allergies documented"),
    "allergen_covered": ("covered", "allergen named"),
    "denied_allergen_covered": ("covered", "note denies the same named allergen"),
    "denied_allergen_asserted": ("contradicted", "note asserts an explicitly denied allergen"),
    "medication_covered": ("covered", "drug named"),
    "vital_value_covered": ("covered", "vital value documented within tolerance"),
    "vital_kind_covered": ("covered", "vital sign documented"),
    "vital_other_reading": ("covered", "vital sign documented with another visible reading"),
    "vital_qualitative_covered": ("covered", "qualitative vital description agrees with the fact"),
    "measurement_value_covered": ("covered", "result value documented within tolerance"),
    "measurement_name_covered": ("covered", "test documented"),
    "result_type_covered": ("covered", "result type documented"),
    "term_covered": ("covered", "fact terms documented with the same polarity"),
    "allergen_listed_vs_nkda_fact": ("contradicted", "allergen listed while the fact is no known allergies"),
    "allergen_negated": ("contradicted", "allergen negated in the note"),
    "nkda_vs_allergen_fact": ("contradicted", "no known allergies stated while the fact is an allergy"),
    "vital_value_mismatch": ("contradicted", "vital value differs from the fact and every visible reading"),
    "measurement_value_mismatch": ("contradicted", "result value differs from the fact and every visible result"),
    "polarity_conflict": ("contradicted", "note states the fact with the opposite polarity"),
    "partial_overlap": ("needs_judge", "fact terms only partly occur in the matching statements"),
    "allergy_statement_unresolved": ("needs_judge", "allergy statements name no recognized substance"),
    "medication_unresolved": ("needs_judge", "medication statements name no recognized drug"),
    "medication_negated": ("needs_judge", "drug named with a negation"),
    "vital_value_unparsed": ("needs_judge", "vital sign documented without a parseable value"),
    "measurement_unit_differs": ("needs_judge", "result unit differs from the fact unit without a known conversion"),
    "measurement_without_value": ("needs_judge", "test documented without a numeric value"),
    "result_type_unresolved": ("needs_judge", "result statements need a semantic check"),
    "wrong_experiencer": ("omitted", "only another person is said to have the condition"),
    "undocumented_statement": ("needs_judge", "note reports information unavailable"),
    "measurement_interval": ("needs_judge", "range or reporting limit needs interpretation"),
    "no_content_words": ("needs_judge", "fact has no content words"),
}
MODEL_LABELS = {
    "statement": ("supported", "contradicted", "unsupported", "uncheckable"),
    "checklist": ("covered", "contradicted", "omitted"),
}

for _codes, _labels in ((STATEMENT_CODES, MODEL_LABELS["statement"]), (CHECKLIST_CODES, MODEL_LABELS["checklist"])):
    for _label in _labels:
        _codes["model_" + _label] = (_label, "independent judge: " + _label)
# Rule omissions a judge may still overturn (a paraphrase shares no term with the fact).
CHECKLIST_JUDGE_CODES = frozenset({"no_term_overlap", "result_type_absent"})
# English names of common terms in a question asked in Chinese, used only to match a statement that the patient did not
# know the answer (verifier only).
CHINESE_TERMS = tuple(
    (re.compile(pattern), english)
    for pattern, english in (
        ("发热|发烧", "fever"),
        ("寒战|发冷|打寒颤", "chills"),
        ("咳嗽", "cough"),
        ("咳痰|痰", "sputum"),
        ("咳血|咯血|痰中带血", "hemoptysis"),
        ("胸痛|胸口痛", "chest pain"),
        ("胸闷|胸部压迫|压迫感", "chest pressure tightness"),
        ("呼吸困难|气短|气促|呼吸急促|喘不上气|气喘", "shortness of breath"),
        ("头晕", "dizziness"),
        ("晕厥|昏厥|晕倒", "syncope"),
        ("恶心", "nausea"),
        ("呕吐", "vomiting"),
        ("腹泻|拉肚子", "diarrhea"),
        ("腹痛|肚子痛", "abdominal pain"),
        ("肿胀|水肿|腿肿|肿", "swelling"),
        ("发红|红肿", "redness"),
        ("疼痛|痛", "pain"),
        ("尿频", "urinary frequency"),
        ("尿急", "urgency"),
        ("尿痛|排尿.{0,4}(?:疼|痛)", "dysuria"),
        ("烧灼", "burning"),
        ("排尿|小便|尿量", "urination urine"),
        ("血尿|尿.{0,3}血", "blood in urine hematuria"),
        ("黑便|便血|大便.{0,3}血", "blood in stool"),
        ("出血", "bleeding"),
        ("意识模糊|糊涂|神志", "confusion"),
        ("嗜睡", "drowsiness"),
        ("僵硬", "stiffness"),
        ("麻木", "numbness"),
        ("无力|虚弱|乏力", "weakness"),
        ("疲劳|疲倦", "fatigue"),
        ("心悸|心慌", "palpitations"),
        ("体重", "weight"),
        ("血糖", "blood sugar glucose"),
        ("口渴", "thirst"),
        ("跌倒|摔倒|摔", "falls"),
        ("头部", "head"),
        ("受伤|外伤", "injury"),
        ("饮酒|喝酒|酒精", "alcohol"),
        ("吸烟|抽烟", "smoking"),
        ("抗生素", "antibiotic"),
        ("吸入器|吸入", "inhaler"),
        ("胰岛素", "insulin"),
        ("华法林", "warfarin"),
        ("泼尼松|强的松", "prednisone"),
        ("二甲双胍", "metformin"),
        ("阿司匹林", "aspirin"),
        ("呋塞米|速尿", "furosemide"),
        ("美托洛尔", "metoprolol"),
        ("降压药", "blood pressure"),
        ("降糖药", "diabetes"),
        ("透析", "dialysis"),
        ("剂量", "dose"),
        ("最后一次|最近一次", "last"),
    )
)


def _english_terms(text):
    return [english for pattern, english in CHINESE_TERMS if pattern.search(text)]


# Released patient facts join the checklist; they may be documented under any of these headings.
PATIENT_FACT_HEADINGS = (HPI, CC, PMH, FSH)

NONE_RECORDED = re.compile(
    r"^(?:none(?: recorded| documented| reported| available)?|not (?:recorded|documented|reported|assessed|available)|"
    r"undocumented|n/?a|unknown|nil|no data)\.?$",
    re.IGNORECASE,
)
V2_CITATION = re.compile(r"^\s*(?:[-*]\s+)?([SOA]-[a-f0-9]{12,32})\s*\|\s*(.*)$")
GENERIC_STATEMENT = re.compile(
    r"^(?:patient (?:seen|evaluated|examined|assessed|monitored)(?: and (?:examined|evaluated|assessed))?|"
    r"discussed plan with patient|will continue to monitor|pending further workup)\.?$",
    re.IGNORECASE,
)
# A short statement that only says some information is unavailable ("Medication adherence: unknown").
UNDOCUMENTED = re.compile(
    r"^(?:[a-z][\w/-]*[\s,:-]*){0,6}(?:(?:is|are|was|were)\s+)?(?:not (?:documented|provided|available|obtained|"
    r"recorded|reported|assessed|elicited|specified|known|reviewed|discussed)|unknown|unavailable|unclear|"
    r"undocumented|unreported|unconfirmed|unverified|"
    r"unable to (?:obtain|assess|elicit|confirm)(?: \w+)?|none (?:documented|provided|available|known))\.?$",
    re.IGNORECASE,
)
PROBLEM_LINE = re.compile(r"^[pt]\d+\s*\|")
# A statement that the patient could not give some information ("could not recall the last dose", "unsure whether the
# cough is productive"). It records an answer in the interview, not the absence of the finding it names. "Does not
# report fever" denies fever, so report, describe and similar verbs count only after could not, cannot or unable to.
_NOT = r"(?:\s*n['’]t|\s+not)"
KNOWLEDGE_GAP = re.compile(
    rf"(?i)\b(?:(?:did|does|do|could|can|would|was|is|were|are){_NOT}|can['’]t|unable to|cannot|not)\s+"
    r"(?:able to\s+)?(?:know|knowing|recall|recalling|remember|remembering|sure|certain|specify|quantify|confirm)\b|"
    rf"\b(?:(?:could|can|would){_NOT}|can['’]t|unable to|inability to|cannot|(?:was|were) not able to)\s+"
    r"(?:report|describe|say|state|tell|provide|give|answer|identify|characterize)\b|"
    r"\b(?:unsure|uncertain(?! significance)|no patient account)\b"
)
# Words of such a statement that say what was unknown rather than name its subject.
GAP_WORDS = frozenset(
    """know knowing known sure unsure certain uncertain recall remember unable able inability confirm confirmed specify
    quantify report describe say tell provide give answer identify characterize account whether exact exactly
    specific specifically precise precisely unknown unclear unconfirmed unverified unreported undocumented""".split()
)
# A statement that some detail is unknown or unrecorded ("last dose unknown", "adherence not confirmed").
UNKNOWN_DETAIL = re.compile(
    r"(?i)\b(?:unknown|unclear|unconfirmed|unverified|unreported|undocumented|not (?:confirmed|verified|reported|"
    r"documented|specified|known|clear|provided|available))\b"
)
# A statement that some information is unknown without saying who did not know it ("fever status unknown").
RECORD_UNKNOWN = re.compile(
    r"(?i)\b(?:unknown|unclear|unconfirmed|unverified|unreported|undocumented)\b"
    r"(?!\s+(?:significance|etiology|origin|cause|primary|source))"
)
# Regimen words that such a statement names as unknown rather than asserts ("last dose unknown").
GAP_DETAILS = frozenset({"last", "adherence", "missed"})
# The patient's fixed replies when no released fact answers a question (intake.UNKNOWN_REPLY and the reply used when no
# patient account was recorded).
UNKNOWN_REPLIES = ("i don't know.", "i do not know.", "no patient account of this was recorded at this ed visit.")

# The prepared fixed allergy history states no known allergies in Chinese ("就我知道的，没有。").
NO_KNOWN_ALLERGY = re.compile(
    ctext.NO_KNOWN_ALLERGY.pattern
    + r"|就我(?:所)?知道的[，,]?\s*没有|据我所知[，,]?\s*没有|(?:没有|无)(?:已知的?)?(?:药物)?过敏"
)
NONE_KNOWN_STATUSES = ctext.NONE_KNOWN_STATUSES
ALLERGY_UNKNOWN = re.compile(
    r"(?i)\b(?:unknown|not sure|unsure|uncertain|unclear|unverified|undocumented|unable to (?:obtain|assess|confirm)|"
    r"not (?:documented|obtained|known|assessed|reported|recorded|available|confirmed))\b"
)
# A relative named in a history statement or source: clinical_text.FAMILY with plurals, grandparents and lineage.
FAMILY = re.compile(
    r"(?i)\b(?:famil\w*|mother|father|mom|dad|sisters?|brothers?|siblings?|parents?|sons?|"
    r"daughters?|aunts?|uncles?|cousins?|fh|grand(?:mother|father|parent|ma|pa|son|daughter)s?|"
    r"nieces?|nephews?|maternal|paternal)\b"
)
# A relative named as informant, donor or companion ("brought in by family", "per daughter", "kidney from his sister",
# "family reports") is not the person a history is about, and neither is "familial" disease.
RELATIVE_ROLE_BEFORE = re.compile(r"(?i)\b(?:from|by|per|via|with|to)\s+(?:(?:his|her|their|the|a|an)\s+)?$")
RELATIVE_ROLE_AFTER = re.compile(
    r"(?i)^(?:\s+members?)?\s+(?:reports?|reported|states?|stated|says|said|notes?|noted|noticed|denies|denied|"
    r"endorses?|endorsed|confirms?|confirmed|brought|called|provides?|provided|believes?|believed|thinks?|thought|"
    r"found|observed|witnessed|feels?|felt|at (?:the )?bedside|present|visiting)\b"
)
SENTENCE_SPLIT = re.compile(r"(?<=[.;!?])\s+|\n+")


def _names_relative(text):
    """True when a text attributes something to a relative, not only names one as informant, donor or companion."""
    text = str(text or "")
    for match in FAMILY.finditer(text):
        if match.group(0).casefold().startswith("familial"):
            continue
        if RELATIVE_ROLE_BEFORE.search(text[max(0, match.start() - 40) : match.start()]):
            continue
        if RELATIVE_ROLE_AFTER.match(text[match.end() : match.end() + 40]):
            continue
        return True
    return False


@lru_cache(maxsize=65536)
def _patient_text(text):
    """A source text without its sentences about a relative."""
    if not FAMILY.search(text):
        return text
    return " ".join(part for part in SENTENCE_SPLIT.split(text) if not _names_relative(part))


NUMBER = ctext.NUMBER
WORD = ctext.WORD
_norm = ctext.norm
same_word = ctext.same_word

# Matching vocabulary --------------------------------------------------------------------------------

# Words that carry no checkable clinical content: negation and reporting verbs, function words, time,
# number words, doses and units, and generic record words. Polarity is read separately (_analysis).
MATCH_STOPWORDS = ctext.VERIFIER_EXTRA_STOPWORDS | frozenset(
    """
    no not denies denied deny denying without negative absent none never nor neither free lack absence
    report reports reporting endorse endorses endorsed endorsing complain complains complained complaining complaint
    complaints describe describes described describing state stated says said notes admits present presents presented
    presenting presentation recall recalls recalled experiencing experienced having has had have feel feels felt
    feeling i me my we our you your he him she they them their his her pt patients
    about after before during over under up down out off but however while than then so also any some all other
    more less most very much well still just only yet again both each every either whether if because due given
    including include includes included like such per via within onto upon can could would should will may might
    must do does did done be being get gets got getting go went gone going make makes made take takes took taking
    taken use uses used using that these those what when where how why
    day days week weeks month months year years hour hours hr hrs minute minutes min mins ago since prior last past
    recent recently today yesterday tonight morning evening overnight time times episode episodes onset duration
    currently initially previously now also approximately around worse worsening worsened progressive progressively
    gradual gradually ongoing new
    one two three four five six seven eight nine ten eleven twelve several few couple multiple single half
    mg mcg gm gram grams kg lb lbs ml liter liters meq mmol mmhg bpm cm mm inch inches units unit iu puff puffs tab
    tabs tablet tablets cap caps capsule capsules dose doses dosing daily bid tid qid qd qhs qam qpm prn po iv im sc
    sq sl nebs neb inhaler inhalation oral orally twice once weekly monthly hourly qod er sr xl
    medication medications meds med drug drugs medicine medicines home list documented documentation record records
    recorded chart status information info details detail additional significant pertinent relevant unknown good
    level levels value values result results test tests lab labs study studies show shows showed shown demonstrate
    demonstrates demonstrated reveal reveals revealed consistent concerning suggestive suggest suggests likely
    possible possibly probable questionable
    collateral reassessment historical ips workup ed exam examination asked asking regarding symptom symptoms
    diagnosis diagnosed dx m2 73m2 know knows knew knowing sure unsure""".split()
)
_EXCLUDED_WORDS = ctext.STOPWORDS | MATCH_STOPWORDS
DIGIT_TOKEN = re.compile(r"x?\d+[a-z]{0,4}")
TOKEN = re.compile(r"[a-z0-9]+|,")

# Standard examination and history abbreviations and their written-out forms, spelled one way in notes and sources
# (verifier only). A normal finding named by several words becomes one word ("pupils equal, round and reactive to
# light", "PERRL": "perrl"), so a source that abbreviates it still covers the whole finding. "NT" before "-proBNP"
# names a test, and "CTA" alone a CT angiogram, so neither is expanded there.
EXPANSIONS = tuple(
    (re.compile(pattern, re.IGNORECASE), replacement)
    for pattern, replacement in (
        (r"\bintake (?:report|summary|tool|assistant|questionnaire|interview|form)\b", " "),
        (r"\bnon-\s*(?=[a-z])", "non"),
        (r"\bw\s*/\s*o\b", " without "),
        (r"\bntnd\b|\bnt\s*(?:/|,|and)?\s*nd\b|\bnd\s*(?:/|,|and)?\s*nt\b", " nontender nondistended "),
        (r"\bnt\b(?![-\s]*pro)", " nontender "),
        (r"(?<=nontender)\s*,?\s*nd\b", " nondistended "),
        (
            r"\bclear to auscultation(?:,?\s*(?:bilaterally|b\s*/\s*l|bilat(?:eral)?|in all (?:lung )?fields))?\b|"
            r"\bctab\b|\bcta\s*(?:b\s*/\s*l|bl|bilat(?:erally)?|b)\b",
            " ctab ",
        ),
        (r"\bregular rate,? and rhythm\b|\brrr\b", " rrr "),
        (r"\bm\s*/\s*r\s*/\s*g\b|\bm\s*/\s*g\s*/\s*r\b|\bmrg\b", " murmurs rubs gallops "),
        (
            r"\bmoist mucous membranes?\b|\bmucous membranes? (?:are |were )?moist\b|\bmmm\b|\bmms? (?:are )?moist\b",
            " mmm ",
        ),
        (r"\bmms?\s+(?=(?:are\s+)?dry\b)", " mucous membranes "),
        (
            r"\bnormocephalic,?(?: and)? atraumatic\b|\batraumatic,?(?: and)? normocephalic\b|\bnc\s*/\s*at\b|"
            r"\bat\s*/\s*nc\b|\bncat\b|\batnc\b",
            " ncat ",
        ),
        (
            r"\bpupils? (?:are )?equal,? (?:and )?round,? (?:and )?reactive(?: to light)?(?:,? and accommodation)?\b|"
            r"\bper+l+a?\b",
            " perrl ",
        ),
        (r"\bextra-?ocular (?:movements?|muscles?|motions?) (?:are )?(?:fully )?intact\b|\beomi\b", " eomi "),
        (r"\bwarm,?(?: and)? well[- ]perfused\b|\bwwp\b", " wwp "),
        (r"\ba\s*(?:&|and|/)\s*o\s*x\s*[34]\b|\baa?o\s*x\s*[34]\b", " alert and oriented "),
        (r"\bnad\b", " no acute distress "),
        (r"\bble'?s?\b", " bilateral lower extremities "),
        (r"\blle\b", " left lower extremities "),
        (r"\brle\b", " right lower extremities "),
        (
            r"\bles?\b(?=\s+(?:edema|swelling|pitting|warm|cool|pulses|wounds?|ulcers?|erythema|cellulitis|weakness|"
            r"strength|tenderness))",
            " lower extremities ",
        ),
        (
            r"\bextremit(?:y|ies)\b|\bextr?\b(?=\s*(?:[:-]|wwp|warm|no\b|without|with\b|\d\+|trace|edema|pulses|cool))",
            " extremities ",
        ),
        (r"\bb\s*/\s*l\b|\bbilat\b", " bilateral "),
        (r"\babdominal\b(?!\s+pain)|\babd\b(?!\s+pain)", " abdomen "),
        (r"\bcv\b|\bcor\b(?!\s+pulmonale)", " cardiovascular "),
        (r"\bpulm\b", " pulmonary "),
        (r"\bgen\b", " general "),
        (r"\bneuro\b|\bneurologic(?:al(?:ly)?)?\b", " neurologic "),
        (r"\bpsych\b", " psychiatric "),
        (r"\bmsk\b", " musculoskeletal "),
        (r"\b(?:cranial nerves?|cn)\s*(?:ii|2)\s*(?:-|–|through|to)\s*(?:xii|12)\b|\bcn\b", " cranial nerves "),
        (r"\bjugular venous (?:distension|distention)\b", " jvd "),
        (r"\bjugular venous pressure\b", " jvp "),
        (
            r"\bjvp\s*(?:(?:of|at|is|was|estimated)\s*)?(?:<|less than|below)\s*\d+(?:\s*cm)?(?:\s*h2o)?",
            " jvp not elevated ",
        ),
        (r"\bparoxysmal nocturnal dyspnea\b", " pnd "),
        (r"\bc\s*/\s*c\s*/\s*e\b|\bcce\b", " cyanosis clubbing edema "),
        (r"\b[wr]\s*/\s*[wr]\s*/\s*[wr]\b", " wheezes rales rhonchi "),
        (r"\bwish(?:es|ed|ing)?\b(?=\s+to\b)", " want "),
        (r"\breports? of\b", " "),
        (r"\b(?:drug|medication|medicine)\s+allerg\w*", " drugallergy "),
        (r"\b(?:lv\s*)?ejection fraction\b|\blvef\b", " ef "),
        (r"\bpaf\b", " paroxysmal afib "),
        (r"\bhepatitis c(?: virus)?\b", " hcv "),
        (r"\bhepatitis b(?: virus)?\b", " hbv "),
        (r"\bpost-?traumatic stress disorder\b", " ptsd "),
        (r"\bmonoclonal gammopathy of (?:undetermined|unknown|uncertain) significance\b", " mgus "),
        (r"\betoh\b", " alcohol "),
        (r"\b(?:intravenous|iv) drug (?:use|abuse|user)s?\b|\binjection drug use\b|\bivda\b", " ivdu "),
        (r"\bn\s*/\s*v\b", " nausea vomiting "),
        (r"\bchest\s*(?=\((?:pa|ap|port|portable|single))", " cxr "),
        (r"\b((?:normo|hypo|hyper)?active)\s+bs\b", r" \1 bowel sounds "),
        (r"\+\s*bs\b|\bbs\s*\+", " + bowel sounds "),
        (r"\blg\b", " large "),
        (r"\bocc\b", " occasional "),
    )
)

# Paraphrases that ED notes and patient statements use for the same symptom (verifier only).
SYNONYMS = tuple(
    (re.compile(pattern, re.IGNORECASE), f" {word} ")
    for pattern, word in (
        (
            r"\b(?:difficulty|trouble) breathing\b|\bbreathing (?:difficulty|trouble)\b|\bhard to breathe\b|\bbreathless\w*",  # noqa: E501
            "dyspnea",
        ),
        (r"\bthrowing up\b|\bthrew up\b|\bemesis\b|\bvomit\w*", "vomiting"),
        (r"\bnause\w*", "nausea"),
        (r"\blight-?headed\w*|\bdizz\w*", "dizziness"),
        (r"\bpass(?:ed|ing) out\b|\bfaint(?:ed|ing)?\b|\bsyncop\w*", "syncope"),
        (r"\bpalpitations?\b|\bheart racing\b|\bracing heart\b", "palpitations"),
        (r"\bweak(?:ness)?\b", "weakness"),
        (r"\bfatigu\w*|\btired(?:ness)?\b|\bexhaust\w*", "fatigue"),
        (r"\bchills?\b|\brigors?\b", "chills"),
        (r"\bphlegm\b|\bsputum\b", "sputum"),
        (r"\bdysuria\b|\b(?:burning|pain(?:ful)?) (?:with|on|during) urination\b|\bpainful urination\b", "dysuria"),
        (r"\b(?:belly|stomach|abdominal|abd) pain\b", "abdominalpain"),
        (r"\bconfus\w*|\baltered mental status\b|\bams\b", "confusion"),
        (r"\bcoughing\b|\bcoughs\b", "cough"),
        (r"\bnight sweats?\b|\bsweats?\b|\bdiaphore\w*", "sweats"),
    )
)

# An examination section label inside one statement or source text ("Neck: supple, no JVD Lungs: crackles", "Lungs-
# poor air movement", "Ext WWP", "Chest/Pulmonary:"), a list bullet ("-HTN -GERD", "CKD - HTN") and a "+" finding ("no
# rebound, +BS", "no c/c/e 2+pulses") start a new finding. _mark_labels puts LABEL_MARK before them; the mark ends a
# negation scope and is never matched as a word. Other colons ("Chest X-ray:", "Nitrite: NEG", "Patient denies the
# following:") and a dash before a result word ("Nitrite - negative") keep their words in one clause.
LABEL_MARK = "zqlabelmark"
LABEL_WORDS = (
    "general|gen|constitutional|heent|head|eyes|eye|ears|ent|nose|throat|mouth|oropharynx|neck|chest|lungs|lung|pulm|"
    "pulmonary|resp|respiratory|cv|cvs|cardiac|cardiovascular|heart|cor|abd|abdomen|gi|gu|genitourinary|back|spine|"
    "ext|extr|extremities|extremity|skin|integumentary|neuro|neurologic|neurological|psych|psychiatric|msk|"
    "musculoskeletal|rectal|pelvic|lymph nodes?|lymph|vascular|pulses|mental status"
)
# Bare labels need a capital and another label in the same text, and never follow a cue ("denies GU symptoms").
BARE_LABEL_WORDS = "heent|lungs|pulm|resp|cv|cvs|cor|abd|abdomen|gu|ext|extr|extremities|neuro|psych|msk|gen"
SECTION_LABEL = re.compile(
    rf"(?<![\w/&+-])(?:{LABEL_WORDS})(?:\s*/\s*(?:{LABEL_WORDS}))*(?:\s?:(?![/\d])|\s*[-–—]\s+(?=\S))", re.IGNORECASE
)
BULLET = re.compile(
    r"(?:(?<=\s)|^)[-–—•]+\s*(?=[a-z_])"
    r"(?!(?:neg|negative|none|absent|pos|positive|normal|nl|wnl|no|not|denies|denied|deny|unremarkable)\b)",
    re.IGNORECASE,
)
BARE_LABEL = re.compile(rf"(?:(?<=[\s,;])|^)(?:{BARE_LABEL_WORDS})\b(?=\s+[a-z+])", re.IGNORECASE)
PLUS_FINDING = re.compile(r"(?:(?<=[\s,;(])|^)(?:\d\s?)?\+(?=\s?[a-z0-9])", re.IGNORECASE)
LABEL_CUE_BEFORE = re.compile(
    r"(?i)\b(?:no|not|denies|denied|deny|denying|without|w/o|negative|absent|none|never|nor|neither)\W*$"
)
LIST_CUE_TEXT = re.compile(r"(?i)\b(?:denies|denied|deny|denying)\b")


def _mark_labels(text):
    """Put LABEL_MARK before each section label of a text, so no negation scope runs into the next section."""
    text = str(text or "")
    if not re.search(r"[:+\-–—]|\b[A-Z]", text):
        return text
    label_spans = [(m.start(), m.end()) for m in SECTION_LABEL.finditer(text)]
    labels = [start for start, _ in label_spans]
    bare = [m.start() for m in BARE_LABEL.finditer(text) if m.group(0)[0].isupper()]
    starts = {m.start() for m in PLUS_FINDING.finditer(text)}
    starts |= {start for start in labels if not LABEL_CUE_BEFORE.search(text[:start])}
    starts |= {
        m.start()
        for m in BULLET.finditer(text)
        if not LABEL_CUE_BEFORE.search(text[: m.start()]) and not any(a <= m.start() < b for a, b in label_spans)
    }
    if bare and not LIST_CUE_TEXT.search(text) and len(set(labels) | set(bare)) >= 2:
        starts |= {start for start in bare if not LABEL_CUE_BEFORE.search(text[:start])}
    starts.discard(0)
    for start in sorted(starts, reverse=True):
        text = f"{text[:start]} {LABEL_MARK} {text[start:]}"
    return text


# Scoped negation (NegEx-style): a cue negates the words of its clause until a terminator.
SEGMENT_SPLIT = re.compile(
    r"[.;!?\n()\[\]]+|\b(?:but|however|although|though|except|whereas|aside from|apart from|"
    r"other than|due to|because|secondary to)\b"
)
PRE_CUES = frozenset({"no", "not", "denies", "deny", "denying", "without", "never", "nor", "neither"})
DUAL_CUES = frozenset({"denied", "absent", "negative", "none"})
PRE_BIGRAMS = frozenset({("negative", "for"), ("free", "of"), ("lack", "of"), ("absence", "of"), ("not", "having")})
# A cue followed by one of these denies a change, not the finding ("denies worsening cough", "no longer
# smokes"): the words in its scope are left out of matching instead of being read as absent.
CHANGE_WORDS = frozenset(
    {
        "worse",
        "worsening",
        "worsened",
        "increased",
        "increasing",
        "new",
        "change",
        "changes",
        "changed",
        "further",
        "more",
        "other",
        "additional",
        "longer",
    }
)
POST_BIGRAMS = frozenset(
    {
        ("ruled", "out"),
        ("not", "present"),
        ("not", "seen"),
        ("not", "noted"),
        ("not", "appreciated"),
        ("not", "found"),
        ("not", "detected"),
        ("not", "elevated"),
    }
)
PSEUDO_NEGATIONS = frozenset(
    {
        ("no", "relief"),
        ("no", "improvement"),
        ("no", "change"),
        ("no", "further"),
        ("no", "increase"),
        ("not", "only"),
        ("not", "sure"),
        ("not", "certain"),
        ("not", "clear"),
        ("not", "know"),
        ("not", "known"),
        ("not", "knowing"),
        ("not", "recall"),
        ("not", "remember"),
        ("without", "relief"),
        ("without", "improvement"),
    }
)
SCOPE_END = frozenset(
    {
        "reports",
        "reported",
        "endorses",
        "endorsed",
        "complains",
        "complaining",
        "complained",
        "describes",
        "described",
        "states",
        "stated",
        "notes",
        "noted",
        "admits",
        "admitted",
        "presents",
        "presenting",
        "presented",
        "developed",
        "develops",
        "started",
        "starts",
        "began",
        "begins",
        "has",
        "but",
        "however",
        "although",
        "though",
        "except",
        "yet",
        "which",
        "who",
        "whereas",
        "still",
        "since",
        LABEL_MARK,
    }
)
# A symptom-denial cue governs its whole comma list ("denies fever, chills, nausea"). Another cue, such as "no" in an
# examination list, does not reach a comma element that asserts its own finding (_asserts_own_finding).
LIST_CUES = frozenset({"denies", "deny", "denying", "denied", "neither", "nor"})
LIST_BIGRAMS = frozenset({("negative", "for")})
# A comma element with its own predicate asserts its finding under every cue ("no fever, cough is productive").
PREDICATE_WORDS = frozenset({"is", "are", "was", "were", "present", "noted", "seen", "appreciated", "positive", "with"})
# Words that open an asserted state or finding in an examination list ("no acute distress, alert and oriented",
# "no jaundice, dry palms, red patch on left shin").
STATE_WORDS = frozenset(
    """alert awake oriented conversant responsive cooperative comfortable calm pleasant interactive
    appropriate soft supple clear regular intact warm dry moist pink pale normal symmetric symmetrical equal reactive
    round white red yellow erythematous swollen tender distended diffuse bilateral mild moderate severe trace
    decreased diminished increased irregular faint scattered coarse labored elevated flat full brisk sluggish well
    good fair poor nontender nondistended perrl eomi mmm ctab rrr ncat wwp palpable""".split()
)
LIST_JOINERS = frozenset({"and", "or", "nor", "a", "an", "the"})
# Body sites and examination systems. A cue right after one of these or a state word opens an examination denial list
# ("lungs clear without wheezes, rales, rhonchi"); a word of this kind shared alone is a topic, not a finding, so it
# never makes a contradiction by itself ("neurologic exam showed no focal deficits", "no focal neurological deficits").
SITE_WORDS = frozenset(
    """general heent head eyes eye ears ear nose throat mouth oropharynx neck chest lung lungs pulmonary respiratory
    cardiovascular cardiac heart abdomen abdominal back spine extremities extremity skin neurologic psychiatric
    musculoskeletal rectal pelvic vascular bilateral bilaterally left right lower upper base bases side sided area
    site region field fields family mother father sister brother daughter son wife husband children""".split()
)
# General-appearance words that open an asserted finding unless a later element holds "or" or "nor" ("no acute
# distress, cachectic appearing").
APPEARANCE_WORDS = frozenset(
    """cachectic ill toxic frail thin obese uncomfortable lethargic somnolent anxious tachypneic diaphoretic
    chronically elderly disheveled agitated""".split()
)
# Scope ends that join clauses. The other scope ends are predicates ("rash noted", "cough has been productive").
SCOPE_CONJUNCTIONS = frozenset(
    {"but", "however", "although", "though", "except", "yet", "which", "who", "whereas", "still", "since", LABEL_MARK}
)


def _apply_synonyms(text):
    value = _norm(text)
    for pattern, replacement in EXPANSIONS + SYNONYMS:
        value = pattern.sub(replacement, value)
    return value


@lru_cache(maxsize=65536)
def _canonical(text):
    return re.sub(r"n't\b", " not", ctext.canonical_text(_apply_synonyms(_mark_labels(text))))


def _match_token(token):
    if (
        token in _EXCLUDED_WORDS
        or token == LABEL_MARK
        or len(token) < 2
        or token.isdigit()
        or DIGIT_TOKEN.fullmatch(token)
    ):
        return None
    return ctext.stem(token)


def match_words(text):
    """Content words used for rule matching (canonical, stemmed, without negation or generic words)."""
    return frozenset(w for tok in TOKEN.findall(_canonical(str(text or ""))) if tok != "," and (w := _match_token(tok)))


content_words = match_words


def _covered(word, words):
    return word in words or any(same_word(word, other) for other in words)


def _asserts_own_finding(tokens, start, governs_list):
    """True when the comma element from ``start`` asserts its own finding, so a negation cue before the comma does
    not reach it: the element has its own predicate or its own cue after a word, or, unless a symptom-denial cue
    governs the whole list, it carries a measured value ("pulse 88", "2+ pulses") or opens with a state word ("alert
    and oriented")."""
    element, index = [], start
    for index in range(start, len(tokens)):
        token = tokens[index]
        if token == ",":
            break
        if token in SCOPE_END:
            if token not in SCOPE_CONJUNCTIONS:
                return True
            if token == LABEL_MARK and index + 1 < len(tokens) and DIGIT_TOKEN.fullmatch(tokens[index + 1]):
                element.append(tokens[index + 1])  # "pulses 2+": the value after a "+" mark is the element's
            break
        if (token in PRE_CUES or token in DUAL_CUES) and any(_match_token(word) for word in element):
            return True  # "no masses, ostomy site no erythema": the element negates its own finding
        element.append(token)
    if any(token in PREDICATE_WORDS for token in element):
        return True
    if governs_list:
        return False
    if any(DIGIT_TOKEN.fullmatch(token) for token in element):
        return True
    words = [token for token in element if token not in LIST_JOINERS]
    if words and words[0] in APPEARANCE_WORDS and element[0] not in LIST_JOINERS:
        return not any(
            token in ("or", "nor") for token in itertools.takewhile(lambda t: t not in SCOPE_END, tokens[index:])
        )
    return bool(words) and words[0] in STATE_WORDS


def _negation_flags(tokens):
    """Mark each token: True inside a negation scope, None inside a denied change, else False.

    A scope runs to a scope end. Across a comma it stops before an element that asserts its own finding. A cue in mid
    element after a finding that is not an examination site or state ("COPD without oxygen requirement, hearing loss")
    reaches only its own element, unless a later element holds "or" or "nor" ("fever without chills, sweats, or
    rigors"). Returns (flags, whether any cue occurred).
    """
    count = len(tokens)
    negated: list[bool | None] = [False] * count
    found = False

    def later_closer(index):
        for token in tokens[index + 1 :]:
            if token in SCOPE_END:
                return False
            if token in ("or", "nor"):
                return True
        return False

    def forward(start, mark: bool | None = True, governs_list=False, own_element=False):
        index = start
        while index < count and tokens[index] not in SCOPE_END:
            if tokens[index] == "," and (
                (own_element and not later_closer(index)) or _asserts_own_finding(tokens, index + 1, governs_list)
            ):
                break
            negated[index] = mark
            index += 1
        return index

    def after_site_or_state(index):
        index -= 1
        while index >= 0 and tokens[index] in LIST_JOINERS:
            index -= 1
        return index >= 0 and (tokens[index] in STATE_WORDS or tokens[index] in SITE_WORDS)

    def next_word(index):
        return next((t for t in tokens[index + 1 : index + 3] if t not in ("any", "a", "an", "the")), None)

    def backward(start):
        index, steps = start, 0
        while index >= 0 and tokens[index] != "," and tokens[index] not in SCOPE_END and steps < 6:
            negated[index] = True
            index, steps = index - 1, steps + 1

    def content_before(index):
        index -= 1
        while index >= 0 and tokens[index] not in (",", LABEL_MARK):
            if _match_token(tokens[index]):
                return True
            index -= 1
        return False

    def content_after(index):
        index += 1
        while index < count and tokens[index] != "," and tokens[index] not in SCOPE_END:
            if _match_token(tokens[index]) or tokens[index] in DUAL_CUES:
                return True
            index += 1
        return False

    i = 0
    while i < count:
        token = tokens[i]
        pair = (token, tokens[i + 1] if i + 1 < count else None)
        if pair in PSEUDO_NEGATIONS:
            i += 2
            continue
        if pair in POST_BIGRAMS:
            found = True
            backward(i - 1)
            negated[i + 1] = None  # "JVP not elevated": the predicate is not a finding of its own
            i += 2
            continue
        if pair in PRE_BIGRAMS:
            found = True
            i = forward(i + 2, governs_list=pair in LIST_BIGRAMS)
            continue
        if (token in PRE_CUES or token in DUAL_CUES) and next_word(i) in CHANGE_WORDS:
            found = True
            i = forward(i + 1, None, token in LIST_CUES)
            continue
        if token in PRE_CUES or token in DUAL_CUES:
            found = True
            previous = tokens[i - 1] if i else ""
            ahead = content_after(i)
            # A result word after a coordinator or subject governs what follows ("endorsed chills and denied diarrhea").
            if (token in PRE_CUES and ahead) or (
                token in DUAL_CUES and (not content_before(i) or (ahead and not _match_token(previous)))
            ):
                own_element = (
                    token in PRE_CUES and token not in LIST_CUES and content_before(i) and not after_site_or_state(i)
                )
                i = forward(i + 1, governs_list=token in LIST_CUES, own_element=own_element)
            elif token in LIST_CUES and i + 1 < count and tokens[i + 1] in SCOPE_END:
                i += 1  # "family denies reports of chest pain": the verb's subject is not denied
            else:
                backward(i - 1)
                i += 1
            continue
        i += 1
    return negated, found


@lru_cache(maxsize=65536)
def _analysis(text, negative=False):
    """Polarity segments of one text: ((polarity, frozenset(words)), ...), one or two per clause.

    `negative` forces every term negative when the text itself has no negation cue (a denied fact).
    """
    segments, any_cue = [], False
    for part in SEGMENT_SPLIT.split(_canonical(str(text or ""))):
        tokens = TOKEN.findall(part)
        flags, cue = _negation_flags(tokens)
        any_cue = any_cue or cue
        positive, negated = set(), set()
        for token, flag in zip(tokens, flags):  # noqa: B905
            if token != "," and flag is not None and (word := _match_token(token)):
                (negated if flag else positive).add(word)
        if positive:
            segments.append(("positive", frozenset(positive)))
        if negated:
            segments.append(("negative", frozenset(negated)))
    if negative and not any_cue:
        segments = [("negative", words) for _, words in segments]
    return tuple(segments)


def _words_of(segments):
    return frozenset().union(*(words for _, words in segments)) if segments else frozenset()


def _item_segments(item):
    return _analysis(item.get("text") or "", item.get("polarity") == "negative" or item.get("status") == "denied")


def _term_evidence(target_segments, sources):
    """Compare target polarity segments with (id, segments) sources.

    Returns (target words, words supported with the same polarity, words contradicted with the opposite
    polarity, words seen in any source, supporting ids, contradicting ids). A contradiction needs the two
    segments to overlap by at least 75% in either direction, so a shared modifier alone is not one, and a shared word
    that is not a body site or examination system.
    """
    target_words = _words_of(target_segments)
    same, conflict, seen = set(), set(), set()
    same_ids, conflict_ids = [], []
    for polarity, words in target_segments:
        for source_id, segments in sources:
            for other_polarity, other_words in segments:
                shared = {w for w in words if _covered(w, other_words)}
                if not shared:
                    continue
                seen |= shared
                if other_polarity == polarity:
                    same |= shared
                    same_ids.append(source_id)
                    continue
                # A body site or system named in either polarity is the topic ("neurologic exam showed no deficits").
                same |= shared & SITE_STEMS
                reverse = sum(_covered(w, words) for w in other_words)
                if (len(shared) >= 0.75 * len(words) or reverse >= 0.75 * len(other_words)) and shared - SITE_STEMS:
                    conflict |= shared
                    conflict_ids.append(source_id)
    conflict -= same
    return (
        target_words,
        frozenset(same),
        frozenset(conflict),
        frozenset(seen),
        list(dict.fromkeys(same_ids)),
        list(dict.fromkeys(conflict_ids)),
    )


SITE_STEMS = frozenset(filter(None, (_match_token(word) for word in SITE_WORDS)))


def content_words(text) -> AbstractSet[str]:  # noqa: F811
    return ctext.content_words(text, extra_stopwords=ctext.VERIFIER_EXTRA_STOPWORDS, min_length=2)


def clause_polarity_for(text, target_words):
    return _polarity_of(text, {_match_token(w) for w in target_words if _match_token(w)})


def _polarity_of(text, words, *, negative=False):
    """'negative', 'positive' or None for how a text states the given words."""
    polarities = {
        polarity for polarity, segment in _analysis(text, negative) if any(_covered(w, segment) for w in words)
    }
    return polarities.pop() if len(polarities) == 1 else ("mixed" if polarities else None)


# Drug, allergen, vital and result vocabularies -------------------------------------------------------

# Words that never name a drug: record words, doses and forms, verbs and function words.
NON_DRUG_WORDS = frozenset(
    """home last patient patients pt medication medications meds med drug drugs medicine medicines
    adherence adherent compliance compliant specific unknown other others none no not list dose doses daily oral
    tablet tablets tab tabs capsule capsules cap caps solution soln susp suspension cream ointment gel patch spray drops
    drop pen kit powder packet bag syringe vial flush sterile water premix extended release delayed er sr xl dr ec iv
    po im sc sq neb nebulizer nebs inhaler inhalation prn takes take taking took uses use using on own outpatient study
    investigational placebo nonformulary non formulary misc miscellaneous see per as directed and or with in for of to
    the a an his her their its current currently previous prior also regular usual scheduled standing reports reported
    states stated denies denied was is are were has had have allergic allergy allergies reviewed refused held unable
    note notes outside pharmacy otc over counter supplement supplements history status reconciliation reconciled
    listed list unreported per day night morning evening bedtime weekly monthly""".split()
)
# First words that name a drug only together with the next word ("normal saline", "lactated ringers").
ADJECTIVE_FIRST = frozenset({"normal", "lactated", "half", "regular", "extra", "children", "childrens", "adult"})
# Common brand and short names mapped to the generic name the catalogue and formulary use.
BRAND_GENERIC = {
    "lasix": "furosemide",
    "bumex": "bumetanide",
    "coumadin": "warfarin",
    "jantoven": "warfarin",
    "glucophage": "metformin",
    "lantus": "insulin glargine",
    "basaglar": "insulin glargine",
    "levemir": "insulin detemir",
    "humalog": "insulin lispro",
    "novolog": "insulin aspart",
    "tresiba": "insulin degludec",
    "toujeo": "insulin glargine",
    "tylenol": "acetaminophen",
    "paracetamol": "acetaminophen",
    "apap": "acetaminophen",
    "motrin": "ibuprofen",
    "advil": "ibuprofen",
    "aleve": "naproxen",
    "naprosyn": "naproxen",
    "zithromax": "azithromycin",
    "rocephin": "ceftriaxone",
    "bactrim": "bactrim",
    "septra": "septra",
    "keflex": "cephalexin",
    "cipro": "ciprofloxacin",
    "levaquin": "levofloxacin",
    "flagyl": "metronidazole",
    "augmentin": "augmentin",
    "amoxil": "amoxicillin",
    "spiriva": "tiotropium",
    "proventil": "albuterol",
    "ventolin": "albuterol",
    "proair": "albuterol",
    "salbutamol": "albuterol",
    "duoneb": "duoneb",
    "atrovent": "ipratropium",
    "entresto": "entresto",
    "jardiance": "empagliflozin",
    "farxiga": "dapagliflozin",
    "aldactone": "spironolactone",
    "zestril": "lisinopril",
    "prinivil": "lisinopril",
    "macrobid": "nitrofurantoin",
    "macrodantin": "nitrofurantoin",
    "deltasone": "prednisone",
    "lipitor": "atorvastatin",
    "zocor": "simvastatin",
    "crestor": "rosuvastatin",
    "pravachol": "pravastatin",
    "plavix": "clopidogrel",
    "eliquis": "apixaban",
    "xarelto": "rivaroxaban",
    "toprol": "metoprolol",
    "lopressor": "metoprolol",
    "coreg": "carvedilol",
    "norvasc": "amlodipine",
    "cozaar": "losartan",
    "diovan": "valsartan",
    "synthroid": "levothyroxine",
    "levoxyl": "levothyroxine",
    "protonix": "pantoprazole",
    "prilosec": "omeprazole",
    "nexium": "esomeprazole",
    "pepcid": "famotidine",
    "zofran": "ondansetron",
    "neurontin": "gabapentin",
    "flomax": "tamsulosin",
    "advair": "fluticasone",
    "flovent": "fluticasone",
    "symbicort": "budesonide",
    "pulmicort": "budesonide",
    "singulair": "montelukast",
    "lovenox": "enoxaparin",
    "januvia": "sitagliptin",
    "glucotrol": "glipizide",
    "amaryl": "glimepiride",
    "trulicity": "dulaglutide",
    "ozempic": "semaglutide",
    "victoza": "liraglutide",
    "lanoxin": "digoxin",
    "cordarone": "amiodarone",
    "pacerone": "amiodarone",
    "imdur": "isosorbide",
    "nitrostat": "nitroglycerin",
    "ntg": "nitroglycerin",
    "hctz": "hydrochlorothiazide",
    "microzide": "hydrochlorothiazide",
    "kcl": "potassium chloride",
    "colace": "docusate",
    "senokot": "senna",
    "miralax": "polyethylene glycol",
    "ativan": "lorazepam",
    "xanax": "alprazolam",
    "klonopin": "clonazepam",
    "zoloft": "sertraline",
    "lexapro": "escitalopram",
    "celexa": "citalopram",
    "prozac": "fluoxetine",
    "seroquel": "quetiapine",
    "haldol": "haloperidol",
    "ambien": "zolpidem",
    "oxycontin": "oxycodone",
    "percocet": "percocet",
    "norco": "norco",
    "vicodin": "vicodin",
    "ultram": "tramadol",
    "dilaudid": "hydromorphone",
    "keppra": "levetiracetam",
    "dilantin": "phenytoin",
    "zyloprim": "allopurinol",
    "tamiflu": "oseltamivir",
    "vancocin": "vancomycin",
    "zosyn": "zosyn",
    "unasyn": "unasyn",
    "solumedrol": "methylprednisolone",
    "medrol": "methylprednisolone",
    "decadron": "dexamethasone",
    "benadryl": "diphenhydramine",
    "asa": "aspirin",
    "ecotrin": "aspirin",
}
GENERIC_NAMES = frozenset(BRAND_GENERIC.values()) | {
    "aspirin",
    "allopurinol",
    "heparin",
    "morphine",
    "codeine",
    "cephalexin",
    "doxycycline",
    "clindamycin",
    "nitroglycerin",
}
# Words a medication statement may add to a drug name without making a further claim.
MEDICATION_CONTEXT = frozenset(
    """need needed directed continue continued continues resume resumed hold held stop
    stopped start started restart restarted unchanged refill refills scheduled standing puff puffs spray sliding scale
    subcutaneous subcutaneously injection injections inhaled nebulized chewable topical extended release delayed
    taken mouth nightly weekly titrated
    listed reconciliation reconciled recon medrecon according prescribed outpatient pharmacy""".split()
)

ALLERGEN_SYNONYMS = {
    "pcn": "penicillin",
    "penicillins": "penicillin",
    "sulfa": "sulfonamide",
    "sulfas": "sulfonamide",
    "sulfonamides": "sulfonamide",
    "nsaids": "nsaid",
    "asa": "aspirin",
    "cephalosporins": "cephalosporin",
    "opioids": "opioid",
    "opiates": "opioid",
    "opiate": "opioid",
    "peanuts": "peanut",
    "nuts": "nut",
    "eggs": "egg",
    "bees": "bee",
    "statins": "statin",
    "shrimps": "shrimp",
}
COMMON_ALLERGENS = frozenset(
    {
        "penicillin",
        "sulfonamide",
        "nsaid",
        "aspirin",
        "cephalosporin",
        "opioid",
        "contrast",
        "iodine",
        "shellfish",
        "peanut",
        "nut",
        "egg",
        "bee",
        "latex",
        "codeine",
        "morphine",
        "adhesive",
        "seafood",
        "shrimp",
        "soy",
        "gluten",
        "lactose",
        "ibuprofen",
        "amoxicillin",
        "ampicillin",
        "tetracycline",
        "erythromycin",
        "vancomycin",
        "levofloxacin",
        "ciprofloxacin",
        "hydrocodone",
        "oxycodone",
        "tramadol",
        "statin",
        "heparin",
    }
)
ALLERGY_FILLER = frozenset(
    {
        "reaction",
        "reactions",
        "intolerance",
        "intolerant",
        "antibiotics",
        "antibiotic",
        "containing",
        "sensitivity",
        "class",
        "type",
        "agents",
        "agent",
        "products",
        "product",
        "derivatives",
        "rash",
        "hives",
        "itching",
        "swelling",
        "anaphylaxis",
        "nausea",
        "vomiting",
        "upset",
        "causes",
        "cause",
        "caused",
        "gives",
        "give",
        "known",
        "allergie",
        "adverse",
    }
)
ALLERGEN_PREFIXES = frozenset({"ace", "beta", "iv", "iodinated", "tree"})
ALLERGY_LIST = re.compile(
    r"(?i)\b(?:allerg(?:ic|y|ies)|intoleran(?:t|ce)|sensitiv(?:e|ity)|reactions?)\s*(?:to|:|-)\s*"
    r"([^.;]+)"
)
REACTION_FROM = re.compile(
    r"(?i)\b(?:get|gets|got|develop|develops|developed|had|have|has)\s+(?:a\s+|an\s+)?"
    r"[a-z ]{2,30}?\s+from\s+([^.;]+)"
)
LIST_SPLIT = re.compile(r"\s*(?:,|/|;|\band\b|\bor\b|\+)\s*", re.IGNORECASE)
MEDICATION_TEMPLATES = (
    re.compile(r"^my medication list from before this ed visit includes (.+?)\.?$", re.IGNORECASE),
    re.compile(r"^my last discharge medication list says:\s*(.+)$", re.IGNORECASE),
)
MEDICATION_LIST_NAME = re.compile(
    r"medication list|discharge medications|home medications|medications on admission", re.IGNORECASE
)
COMPLAINT_NAME = re.compile(r"chief complaint|reason for (?:visit|presentation)|presenting complaint", re.IGNORECASE)


def _sing(word: str) -> str:
    return word[:-1] if len(word) > 4 and word.endswith("s") and not word.endswith(("ss", "us", "is")) else word


def _phrase(key):
    return tuple(_sing(word) for word in str(key or "").split())


def _drug_key(name):
    """The drug a medication name names: its first drug word, two words for a class word, a named insulin type when available."""  # noqa: E501
    tokens = [t for t in WORD.findall(str(name or "").casefold()) if not t.isdigit() and not DIGIT_TOKEN.fullmatch(t)]
    while tokens and tokens[0] in NON_DRUG_WORDS:
        tokens.pop(0)
    if not tokens or len(tokens[0]) < 3:
        return None
    if tokens[0] == "insulin":
        return (
            "insulin " + tokens[1]
            if len(tokens) > 1
            and tokens[1] in {"lispro", "glargine", "detemir", "aspart", "degludec", "glulisine", "nph", "regular"}
            else "insulin"
        )
    if (
        (tokens[0] in ctext.GENERIC_FIRST_WORDS or tokens[0] in ADJECTIVE_FIRST)
        and len(tokens) > 1
        and tokens[1] not in NON_DRUG_WORDS
    ):
        return " ".join(_phrase(f"{tokens[0]} {tokens[1]}"))
    return _sing(tokens[0])


@lru_cache(maxsize=1)
def _base_lexicon():
    """Drug phrases from the built-in catalogue, mapped to its canonical ingredient (aliases included)."""
    entries = {}
    for product in medication_catalogue.get_catalogue(include_iv=True, include_fault_only=True):
        components = [
            part.strip() for part in str(product.get("ingredient") or "").casefold().split("+") if part.strip()
        ]
        if len(components) != 1:
            continue  # A component name alone does not denote a combination product.
        canonical = "+".join(components)
        for name in (*components, product.get("name"), *(product.get("identity_aliases") or ())):
            if (key := _drug_key(name)) and key.isascii():
                entries.setdefault(_phrase(key), canonical)
    return entries


def _canonical_drug(key):
    phrase = _phrase(key)
    if not phrase:
        return None
    generic = BRAND_GENERIC.get(" ".join(phrase))
    if generic:
        phrase = _phrase(generic)
    return _base_lexicon().get(phrase, " ".join(phrase))


def _index(phrases):
    index = defaultdict(list)
    for phrase, canonical in phrases.items():
        if phrase:
            index[phrase[0]].append((phrase, canonical))
    for entries in index.values():
        entries.sort(key=lambda pair: -len(pair[0]))
    return dict(index)


@lru_cache(maxsize=1)
def _vocabulary_index():
    phrases = dict(_base_lexicon())
    for name in ("insulin", *BRAND_GENERIC, *BRAND_GENERIC.values(), *GENERIC_NAMES):
        phrases.setdefault(_phrase(name), _canonical_drug(name))
    return _index(phrases)


def _lexicon(*pool_sets):
    """Phrase index of drug names: catalogue, brand table and every drug name held in the given pools."""
    phrases = {}
    for pools in pool_sets:
        for name in (*MEDICATION_POOLS, "formulary"):
            for item in (pools or {}).get(name, ()):
                for key in item.get("keys") or ():
                    phrases.setdefault(_phrase(key), _canonical_drug(key))
    if not phrases:
        return _vocabulary_index()
    index = {first: list(entries) for first, entries in _vocabulary_index().items()}
    for phrase, canonical in phrases.items():
        if phrase and (phrase, canonical) not in index.get(phrase[0], ()):
            index.setdefault(phrase[0], []).append((phrase, canonical))
            index[phrase[0]].sort(key=lambda pair: -len(pair[0]))
    return index


def _drug_matches(text, lexicon):
    """(surface, canonical) for each drug phrase a text names, by whole-phrase lookup (no first-word guessing)."""
    tokens = [_sing(t) for t in WORD.findall(str(text or "").casefold()) if not t.isdigit()]
    found, i = [], 0
    while i < len(tokens):
        for phrase, canonical in lexicon.get(tokens[i], ()):
            if tuple(tokens[i : i + len(phrase)]) == phrase:
                found.append((" ".join(phrase), canonical))
                i += len(phrase) - 1
                break
        i += 1
    return list(dict.fromkeys(found))


def _drug_keys_in(text, lexicon):
    return list(dict.fromkeys(canonical for _, canonical in _drug_matches(text, lexicon)))


def _allergen_token(token: str) -> str:
    token = ALLERGEN_SYNONYMS.get(token, token)
    token = _sing(token)
    return ALLERGEN_SYNONYMS.get(token, token)


def _allergen_tokens(text):
    return [_allergen_token(t) for t in WORD.findall(str(text or "").casefold()) if not t.isdigit()]


def _allergen_key(name):
    tokens = [t for t in _allergen_tokens(name) if t not in NON_DRUG_WORDS and t not in ALLERGY_FILLER]
    if not tokens or len(tokens[0]) < 3:
        return None
    if tokens[0] in ALLERGEN_PREFIXES and len(tokens) > 1:
        return f"{tokens[0]} {tokens[1]}"
    return tokens[0]


def _allergen_names(name):
    """Allergen keys of one structured allergen name, e.g. 'Sulfa (Sulfonamide Antibiotics)' -> sulfonamide."""
    text = _norm(name)
    if not text:
        return []
    keys = [_allergen_key(re.sub(r"\(.*?\)", " ", text))]
    keys += [_allergen_key(inner) for inner in re.findall(r"\(([^)]*)\)", text)]
    return list(dict.fromkeys(k for k in keys if k))


def _mentions_key(tokens, key):
    phrase = tuple(key.split())
    return any(tuple(tokens[i : i + len(phrase)]) == phrase for i in range(len(tokens)))


def _allergen_negated(text, key):
    synonyms = [word for word, target in ALLERGEN_SYNONYMS.items() if target == key]
    return _polarity_of(text, match_words(" ".join((key, *synonyms))) or {key}) == "negative"


def _allergen_mentions(text, lexicon):
    """(key, canonical drug, negated) for each substance a statement names: drugs and common allergens."""
    tokens = _allergen_tokens(text)
    found = {}
    for surface, canonical in _drug_matches(text, lexicon):
        if key := _allergen_key(surface):
            found.setdefault(key, canonical)
    for name in COMMON_ALLERGENS:
        if _mentions_key(tokens, name):
            found.setdefault(name, _canonical_drug(name))
    return [(key, canonical, _allergen_negated(text, key)) for key, canonical in found.items()]


def _allergen_names_from_text(text, *, listed=False):
    """Allergen keys named in an allergy text ('I'm allergic to X and Y', 'Penicillins / Codeine')."""
    pieces = []
    for pattern in (ALLERGY_LIST, REACTION_FROM):
        for match in pattern.finditer(text):
            pieces += LIST_SPLIT.split(match.group(1))
    if listed and not pieces and not NO_KNOWN_ALLERGY.search(text):
        pieces = LIST_SPLIT.split(text)
    keys = [_allergen_key(re.sub(r"\(.*?\)", " ", piece)) for piece in pieces if 0 < len(WORD.findall(piece)) <= 5]
    tokens = _allergen_tokens(text)
    keys += [name for name in sorted(COMMON_ALLERGENS) if _mentions_key(tokens, name)]
    return list(dict.fromkeys(k for k in keys if k))


def _same_allergen(key, canonical, names):
    """Whether a named substance is one of the given allergen keys, by key or by canonical drug."""
    return key in names or (canonical is not None and any(_canonical_drug(name) == canonical for name in names))


VITAL_LABELS = tuple(
    (kind, re.compile(pattern, re.IGNORECASE))
    for kind, pattern in (
        (
            "sbp",
            r"\bsystolic(?: blood pressure| bp)?\b(?!\s+(?:murmur|ejection|flow|click|function|dysfunction|heart))"
            r"|\bsbp\b",
        ),
        (
            "dbp",
            r"\bdiastolic(?: blood pressure| bp)?\b(?!\s+(?:murmur|function|dysfunction|heart|filling|rumble))|\bdbp\b",
        ),
        ("blood_pressure", r"\bblood pressure\b|\bb/p\b|\bbp\b|\bnibp\b"),
        ("heart_rate", r"\bheart rate\b|\bpulse rate\b|\bpulse\b(?!\s*ox)|\bhr\b"),
        ("respiratory_rate", r"\brespiratory rate\b|\bresp(?:iratory)?\.? rate\b|\brr\b|\bresp\b"),
        (
            "oxygen_saturation",
            r"\b(?:spo2|sao2|sp02)\b|\bo2\s*sat(?:uration)?s?\b|\boxygen\s*sat(?:uration)?s?\b|"
            r"\bsat(?:uration)?s?\b|\bpulse\s*ox(?:imetry)?\b",
        ),
        ("temperature", r"\btemperature\b|\btemp\b|\btmax\b|\bt\b(?=\s*:?\s*\d)"),
        ("weight", r"\bweight\b|\bwt\b"),
        ("pain", r"\bpain(?: score)?\b"),
        ("rhythm", r"\brhythm\b"),
        ("acuity", r"\bacuity\b"),
    )
)
CORE_VITALS = frozenset(
    {"blood_pressure", "heart_rate", "respiratory_rate", "oxygen_saturation", "temperature", "weight"}
)
NUMERIC_VITALS = CORE_VITALS | {"pain"}
VITAL_TOLERANCE = {
    "heart_rate": 2.0,
    "respiratory_rate": 1.0,
    "oxygen_saturation": 1.0,
    "temperature": 0.15,
    "pain": 0.0,
}
# Time notes inside a statement ("(recorded 0.53 h from episode start)", "at 2 h", "14:30") are not values.
TIME_EXPR = re.compile(
    r"\(\s*(?:recorded|measured|taken|obtained|at|@)?\s*-?\d+(?:\.\d+)?\s*(?:h|hrs?|hours?|min|minutes?)\b[^()]*\)"
    r"|\b(?:recorded|measured|taken|obtained|at)\s+-?\d+(?:\.\d+)?\s*(?:h|hrs?|hours?|min|minutes?)\b"
    r"(?:\s+(?:from|after|since|of)\s+(?:the\s+)?(?:episode start|ed arrival|arrival|triage|presentation))?"
    r"|-?\b\d+(?:\.\d+)?\s*(?:h|hrs?|hours?|min|minutes?)\s+(?:from|after|since|of)\s+(?:the\s+)?"
    r"(?:episode start|ed arrival|arrival|triage|presentation)\b"
    r"|\b\d{1,2}:\d{2}\b",
    re.IGNORECASE,
)
VALUE = re.compile(r"([<>]=?|less than|greater than)?\s*(-?\d{1,3}(?:,\d{3})+|-?\d+)(?:\.(\d+))?", re.IGNORECASE)
# claim word: (vital, 'high' or 'low', supporting cut, cut beyond which every reading disagrees)
QUALITATIVE_VITALS = tuple(
    (re.compile(pattern, re.IGNORECASE), claim)
    for pattern, claim in (
        (r"\bafebrile\b", ("temperature", "low", 38.0, 38.0)),
        (r"\bfebrile\b", ("temperature", "high", 38.0, 37.5)),
        (r"\btachycardi(?:c|a)\b", ("heart_rate", "high", 100.0, 95.0)),
        (r"\bbradycardi(?:c|a)\b", ("heart_rate", "low", 60.0, 65.0)),
        (r"\btachypn(?:e|o)e?(?:ic|a)\b", ("respiratory_rate", "high", 20.0, 18.0)),
        (r"\bhypox(?:ic|ia|emic|emia|aemia)\b|\bdesaturat\w*", ("oxygen_saturation", "low", 92.0, 95.0)),
        (r"\bhypotensi(?:ve|on)\b", ("systolic", "low", 90.0, 100.0)),
        (r"\bhypertensi(?:ve|on)\b", ("systolic", "high", 140.0, 130.0)),
    )
)
VITAL_FILLER = re.compile(
    r"\b(?:on|room air|ra|nasal cannula|nc|non-?rebreather|nrb|bipap|cpap|liters?|lpm|l|o2|oxygen|supplemental|"
    r"triage|arrival|initial|repeat|repeated|latest|most recent|mmhg|bpm|beats?/min|breaths?/min|per minute|kg|"
    r"lbs?|percent|degrees?|celsius|fahrenheit|at|of|to|in|the|and|with|was|were|is|f|c|vital signs?|vitals)\b"
    r"|/min|%|/10|\d+(?:\.\d+)?",
    re.IGNORECASE,
)
EXAM_PREFIX = re.compile(
    r"^(?:general|gen|heent|head|neck|eyes|ent|respiratory|resp|pulmonary|pulm|lungs?|chest|"
    r"cardiovascular|cardiac|cv|heart|abdomen|abd|abdominal|genitourinary|gu|extremities|ext|"
    r"musculoskeletal|msk|back|neurologic(?:al)?|neuro|skin|integumentary|psychiatric|psych|"
    r"mental status|lines and access|vascular)\s*:\s*",
    re.IGNORECASE,
)

_NUM_AHEAD = r"(?=\s*(?:[:=]|\bis\b|\bof\b|\bwas\b)?\s*(?:[<>]=?\s*)?-?\d)"
LAB_TESTS = tuple(
    (
        cid,
        re.compile(long, re.IGNORECASE),
        re.compile(short + _NUM_AHEAD, re.IGNORECASE) if short else None,
        re.compile(short, re.IGNORECASE) if short else None,
    )
    for cid, long, short in (
        ("a1c", r"(?:%\s*)?(?:hemoglobin|haemoglobin|hgb|hb)\s*a1c\b|\bhba1c\b|\ba1c\b", None),
        ("ntprobnp", r"\bnt-?\s*pro-?\s*bnp\b|\bntprobnp\b|\bpro-?\s*bnp\b|\bn-terminal pro-?\s*bnp\b", None),
        ("bnp", r"\bb-type natriuretic peptide\b|\bbrain natriuretic peptide\b|\bbnp\b", None),
        ("troponin", r"\b(?:hs-?)?troponin(?:\s*-?\s*[it]\b)?|\b(?:hs-?)?tn[it]\b|\btrop\b", None),
        ("ldh", r"\blactate dehydrogenase\b|\bldh\b", None),
        ("lactate", r"\blactate\b|\blactic acid\b|\blactic\b", None),
        ("wbc", r"\bwhite blood cells?(?: count)?\b|\bwhite (?:cell )?count\b|\bwbc\b|\bleukocyte count\b", None),
        ("hemoglobin", r"\bhemoglobin\b|\bhaemoglobin\b|\bhgb\b", r"\bhb\b"),
        ("hematocrit", r"\bhematocrit\b|\bhct\b", None),
        ("platelets", r"\bplatelets?(?: count)?\b|\bplt\b", None),
        ("sodium", r"\bsodium\b", r"\bna\b"),
        ("potassium", r"\bpotassium\b", r"\bk\b"),
        ("chloride", r"\bchloride\b", r"\bcl\b"),
        ("bicarbonate", r"\bbicarbonate\b|\bbicarb\b|\bhco3\b|\btotal co2\b", r"\bco2\b"),
        ("bun", r"\bblood urea nitrogen\b|\burea nitrogen\b|\bbun\b", None),
        ("creatinine", r"\bcreatinine\b|\bcreat\b", r"\bcr\b"),
        ("egfr", r"\be?gfr\b|\bestimated gfr\b|\bestimated glomerular filtration rate\b", None),
        ("glucose", r"\bglucose\b|\bblood sugar\b|\bfingerstick\b|\bfsbg\b", r"\b(?:bg|bs|fs)\b"),
        ("anion_gap", r"\banion gap\b", r"\bag\b"),
        ("magnesium", r"\bmagnesium\b", r"\bmg\b"),
        ("phosphate", r"\bphosphate\b|\bphosphorus\b|\bphos\b", None),
        ("calcium", r"\bcalcium\b", r"\bca\b"),
        ("alt", r"\balanine aminotransferase\b|\bsgpt\b|\balt\b", None),
        ("ast", r"\baspartate aminotransferase\b|\bsgot\b|\bast\b", None),
        ("alk_phos", r"\balk(?:aline)? phos(?:phatase)?\b|\balp\b", None),
        (
            "bilirubin_direct",
            r"\bdirect bilirubin\b|\bbilirubin,? direct\b|\bconjugated bilirubin\b|\bd\.? ?bili\b",
            None,
        ),
        ("bilirubin", r"\btotal bilirubin\b|\bbilirubin(?:,? total)?\b|\bt\.? ?bili\b|\btbili\b", None),
        ("lipase", r"\blipase\b", None),
        ("ck", r"\bcreatine kinase\b|\bcpk\b", r"\bck\b"),
        ("inr", r"\binr\b", None),
        ("pt", r"\bprothrombin time\b", r"\bpt\b"),
        ("ptt", r"\ba?ptt\b|\bpartial thromboplastin time\b", None),
        ("ph", r"\bph\b", None),
        ("pco2", r"\bpa?co2\b", None),
        ("po2", r"\bpa?o2\b", None),
        ("ddimer", r"\bd-?dimer\b", None),
        ("crp", r"\bc-?reactive protein\b|\bcrp\b", None),
        ("procalcitonin", r"\bprocalcitonin\b", r"\bpct\b"),
        ("albumin", r"\balbumin\b", None),
        ("neutrophils", r"\bneutrophils?\b|\bneuts\b", None),
        ("lymphocytes", r"\blymphocytes?\b|\blymphs\b", None),
    )
)
URINE_CUE = re.compile(r"\b(?:urine|urinary|ua|u/a|urinalysis)\b", re.IGNORECASE)
URINE_AFTER = re.compile(r"\s*(?:\(\s*|,\s*|in\s+(?:the\s+)?)(?:urine|ua|u/a|urinalysis)\b", re.IGNORECASE)
UNIT_FORMS = {
    "mmol/l": "mmol/l",
    "meq/l": "meq/l",
    "mg/dl": "mg/dl",
    "g/dl": "g/dl",
    "g/l": "g/l",
    "mg/l": "mg/l",
    "k/ul": "k/ul",
    "10^3/ul": "k/ul",
    "x10^3/ul": "k/ul",
    "10*3/ul": "k/ul",
    "x10e3/ul": "k/ul",
    "thou/ul": "k/ul",
    "th/ul": "k/ul",
    "10^9/l": "k/ul",
    "x10^9/l": "k/ul",
    "k/mm3": "k/ul",
    "pg/ml": "pg/ml",
    "ng/l": "ng/l",
    "ng/ml": "ng/ml",
    "u/l": "u/l",
    "iu/l": "u/l",
    "umol/l": "umol/l",
    "%": "%",
    "sec": "s",
    "s": "s",
    "seconds": "s",
    "mmhg": "mmhg",
    "ug/ml": "ug/ml",
    "mosm/kg": "mosm/kg",
}
UNIT_TOKEN = re.compile(r"\s*(%|[a-zµμ][a-zµμ0-9^*/.]*/[a-zµμ0-9^.]+|mmhg|sec|seconds)", re.IGNORECASE)
# written value x factor = visible value
UNIT_CONVERSIONS = {
    ("glucose", "mmol/l", "mg/dl"): 18.016,
    ("glucose", "mg/dl", "mmol/l"): 1 / 18.016,
    ("creatinine", "umol/l", "mg/dl"): 1 / 88.42,
    ("creatinine", "mg/dl", "umol/l"): 88.42,
    ("bun", "mmol/l", "mg/dl"): 2.801,
    ("bun", "mg/dl", "mmol/l"): 1 / 2.801,
    ("lactate", "mg/dl", "mmol/l"): 1 / 9.008,
    ("lactate", "mmol/l", "mg/dl"): 9.008,
    ("calcium", "mmol/l", "mg/dl"): 4.008,
    ("calcium", "mg/dl", "mmol/l"): 1 / 4.008,
    ("hemoglobin", "g/l", "g/dl"): 0.1,
    ("hemoglobin", "g/dl", "g/l"): 10.0,
    ("troponin", "ng/l", "ng/ml"): 0.001,
    ("troponin", "ng/ml", "ng/l"): 1000.0,
    ("crp", "mg/dl", "mg/l"): 10.0,
    ("crp", "mg/l", "mg/dl"): 0.1,
}


def _unit_key(unit):
    text = re.sub(r"\s+", "", str(unit or "").casefold()).rstrip(".")
    text = text.replace("µ", "u").replace("μ", "u").replace("mcg", "ug")
    if text.startswith("ml/min"):
        # eGFR is reported per 1.73 m2 whether or not a statement writes the body-surface part.
        return "ml/min/1.73m2"
    return UNIT_FORMS.get(text, text or None)


def _lab_id_of_name(name):
    lower = _norm(name).casefold()
    best = None
    for cid, long, _, short_name in LAB_TESTS:
        match = long.search(lower)
        span = (
            (match.end() - match.start())
            if match
            else (len(lower) if short_name and short_name.fullmatch(lower) else 0)
        )
        if span and (best is None or span > best[0]):
            best = (span, cid)
    return best[1] if best else "name:" + " ".join(WORD.findall(lower))


def _numeric_value(value):
    """(number, comparator) of a recorded or written value; thousands separators and '<0.01' included."""
    if isinstance(value, bool) or value in (None, ""):
        return None, None
    if isinstance(value, (int, float)):
        return float(value), None
    match = VALUE.search(str(value))
    if not match or len(str(value)) > 40:
        return None, None
    number = float(match.group(2).replace(",", "") + ("." + match.group(3) if match.group(3) else ""))
    comparator = (match.group(1) or "").casefold()
    return number, {"less than": "<", "greater than": ">"}.get(comparator, comparator or None)


# Note statement extraction ---------------------------------------------------------------------------


def extract_statements(note_content, *, version_label="signed"):
    """Read itemized S/O statements and Assessment reasoning sentences from an emergency-v2 note.

    A stored emergency-v2 version holds content.sections and content.text, which is its rendering
    (soap_visit.render_note). Statements come from the sections alone. The rendered text is parsed only
    for a version without sections, with the same headings, numbering and sentence split; its heading
    lines, problem lines and Plan never become statements.
    """
    statements = []
    sections = (note_content or {}).get("sections")
    if isinstance(sections, dict):
        for soap, headings in (("Subjective", soap_visit.SUBJECTIVE), ("Objective", soap_visit.OBJECTIVE)):
            block = sections.get(soap) if isinstance(sections.get(soap), dict) else {}
            for heading in headings:
                raw_items = cast(dict[str, Any], block).get(heading)
                if isinstance(raw_items, str):
                    items = raw_items.splitlines()
                elif isinstance(raw_items, list):
                    items = [item for item in raw_items if isinstance(item, str)]
                else:
                    items = []
                _append_items(statements, version_label, soap, heading, items)
        assessment = sections.get("Assessment")
        if isinstance(assessment, str):
            _append_assessment(statements, version_label, assessment)
        return statements

    parsed = emergency.soap_sections((note_content or {}).get("text"), preserve_text=True)
    for soap, headings in (("Subjective", soap_visit.SUBJECTIVE), ("Objective", soap_visit.OBJECTIVE)):
        items, current = defaultdict(list), soap
        for raw_line in parsed.get(soap, "").splitlines():
            line = _norm(raw_line)
            if line.rstrip(":") in headings:
                current = line.rstrip(":")
            elif line:
                items[current].append(line)
        for heading in (soap, *headings):
            _append_items(statements, version_label, soap, heading, items.get(heading, ()))
    _append_assessment(
        statements,
        version_label,
        "\n".join(line for line in parsed.get("Assessment", "").splitlines() if not PROBLEM_LINE.match(line.strip())),
    )
    return statements


def _append_items(statements, version_label, soap, heading, items):
    index = 0
    for raw in items:
        text = _norm(raw)
        if text.startswith(("- ", "* ")):
            text = text[2:].strip()
        if not text:
            continue
        index += 1
        cited_id = None
        if match := V2_CITATION.fullmatch(text):
            cited_id, text = match.group(1), _norm(match.group(2))
        statements.append(
            {
                "id": f"{version_label}:{soap[0]}:{heading}:{index}",
                "version": version_label,
                "soap": soap[0],
                "section": soap,
                "heading": heading,
                "text": text,
                "cited_id": cited_id,
                "placeholder": bool(NONE_RECORDED.fullmatch(text)),
            }
        )


def _append_assessment(statements, version_label, text):
    for index, sentence in enumerate(_split_sentences(text), 1):
        cited_id = None
        if match := V2_CITATION.fullmatch(sentence):
            cited_id, sentence = match.group(1), _norm(match.group(2))
        statements.append(
            {
                "id": f"{version_label}:A:Assessment:{index}",
                "version": version_label,
                "soap": "A",
                "section": "Assessment",
                "heading": "Assessment",
                "text": sentence,
                "cited_id": cited_id,
                "placeholder": bool(NONE_RECORDED.fullmatch(sentence)),
            }
        )


def _split_sentences(text):
    parts = re.split(r"(?<=[.!?])\s+|\n+", str(text or "").strip())
    return [_norm(p) for p in parts if _norm(p)]


# Evidence registry -----------------------------------------------------------------------------------


def _patient_fact_entries(rows, source_label):
    entries = []
    for row in rows or ():
        if not isinstance(row, dict):
            continue
        status = row.get("status", "reported")
        if status not in ("reported", "denied") or row.get("value") in (None, ""):
            continue
        text = _norm(_fact_text(row))
        entries.append(
            {
                "id": f"pt:{row.get('fact_id') or digest(text)[:8]}",
                "fact_id": row.get("fact_id"),
                "topic": str(row.get("topic") or ""),
                "text": text,
                "polarity": "negative" if status == "denied" else "positive",
                "status": status,
                "source": source_label,
                "allergens": list(row.get("allergens") or []),
            }
        )
    return entries


def _route_patient_fact(pools, item):
    pools["patient_facts"].append(item)
    topic = item["topic"].casefold()
    if topic == allergies.PATIENT_TOPIC or "allergy" in topic:
        names = [key for row in item["allergens"] if isinstance(row, dict) for key in _allergen_names(row.get("name"))]
        if names:
            pools["allergies"].append(
                {
                    "id": item["id"],
                    "text": item["text"],
                    "names": names,
                    "polarity": item["polarity"],
                    "source": item["source"],
                }
            )
        else:
            _ingest_allergy_text(pools, item["text"], item["source"], item_id=item["id"])
    elif "medication" in topic:
        keys = [surface for surface, _ in _drug_matches(item["text"], _vocabulary_index())]
        for pattern in MEDICATION_TEMPLATES:
            if (match := pattern.match(item["text"])) and (key := _drug_key(match.group(1))):
                keys = [key, *keys]
                break
        keys = list(dict.fromkeys(keys))
        pools["home_medications"].append(
            {
                "id": item["id"],
                "text": item["text"],
                "keys": keys,
                "names": list(dict.fromkeys(_canonical_drug(k) for k in keys)),
                "source": item["source"],
                "polarity": item["polarity"],
            }
        )
    elif "complaint" in topic or "symptom" in topic:
        pools["complaint"].append({key: item[key] for key in ("id", "text", "source", "polarity", "status")})


def _ingest_allergy_text(pools, text, source, *, item_id=None, listed=False):
    cleaned = _norm(text)
    if not cleaned:
        return
    names = [
        key
        for key in _allergen_names_from_text(cleaned, listed=listed)
        if _polarity_of(cleaned, match_words(key) or {key}) != "negative"
    ]
    if names:
        polarity = "positive"
    elif NO_KNOWN_ALLERGY.search(cleaned):
        polarity = "negative"
    elif ALLERGY_UNKNOWN.search(cleaned):
        polarity = "unknown"
    else:
        polarity = "positive"
    pools["allergies"].append(
        {
            "id": item_id or f"{source}:{digest(cleaned)[:8]}",
            "text": cleaned,
            "names": names,
            "polarity": polarity,
            "source": source,
        }
    )


def _ingest_allergy_record(pools, record, source):
    """An allergy record or IPS allergy section: items or entries, status, patient report, prior statement."""
    status = str(record.get("status") or "").casefold()
    items = [row for row in (record.get("items") or record.get("entries") or []) if isinstance(row, dict)]
    for index, row in enumerate(items):
        names = list(
            dict.fromkeys(
                key
                for field in ("name", "drug_name", "ingredient", "allergen", "substance")
                for key in _allergen_names(row.get(field))
            )
        )
        text = _norm(" ".join(str(row.get(key) or "") for key in ("name", "drug_name", "value", "reaction")))
        if any(
            NO_KNOWN_ALLERGY.match(_norm(row.get(field)) or "")
            for field in ("name", "drug_name", "allergen", "substance")
        ):
            # A row such as "No known allergies or adverse reactions" records the status, not an allergen.
            pools["allergies"].append(
                {
                    "id": row.get("record_ref") or f"{source}:{index}:{digest(text)[:8]}",
                    "text": text,
                    "names": [],
                    "polarity": "negative",
                    "source": source,
                }
            )
            continue
        if names or text:
            pools["allergies"].append(
                {
                    "id": row.get("record_ref") or f"{source}:{index}:{digest(text)[:8]}",
                    "text": text,
                    "names": names,
                    "polarity": "positive",
                    "source": source,
                }
            )
    report = record.get("patient_report") if isinstance(record.get("patient_report"), dict) else {}
    value = report.get("value") or record.get("patient_report.value")
    report_status = str(report.get("status") or record.get("patient_report.status") or "").casefold()
    if isinstance(value, str) and value.strip():
        _ingest_allergy_text(pools, value, f"{source}:patient_report")
    elif "none_known" in report_status or "no_known" in report_status:
        pools["allergies"].append(
            {
                "id": f"{source}:patient_report",
                "text": "No known allergies",
                "names": [],
                "polarity": "negative",
                "source": source,
            }
        )
    elif report_status == "unknown":
        pools["allergies"].append(
            {
                "id": f"{source}:patient_report",
                "text": "Allergy status unknown",
                "names": [],
                "polarity": "unknown",
                "source": source,
            }
        )
    prior = record.get("prior_documentation") if isinstance(record.get("prior_documentation"), dict) else {}
    statement = prior.get("statement") or record.get("prior_documentation.statement")
    if isinstance(statement, str) and statement.strip():
        _ingest_allergy_text(pools, statement, f"{source}:prior_documentation", listed=True)
    if not items:
        if status in NONE_KNOWN_STATUSES or "none_known" in status or "no_known" in status:
            pools["allergies"].append(
                {
                    "id": f"{source}:status",
                    "text": "No known allergies",
                    "names": [],
                    "polarity": "negative",
                    "source": source,
                }
            )
        elif status == "unknown":
            pools["allergies"].append(
                {
                    "id": f"{source}:status",
                    "text": "Allergy status unknown",
                    "names": [],
                    "polarity": "unknown",
                    "source": source,
                }
            )


def _medication_item(ref, row, source):
    keys = list(
        dict.fromkeys(
            key
            for field in ("drug_name", "name", "drug_name_raw", "medication", "display", "ingredient")
            if (key := _drug_key(row.get(field)))
        )
    )
    text = _norm(
        " ".join(
            str(row.get(key) or "")
            for key in (
                "name",
                "drug_name",
                "drug_name_raw",
                "medication",
                "display",
                "strength",
                "dose",
                "dose_unit",
                "route",
                "frequency",
            )
        )
    )
    return {
        "id": ref,
        "text": text,
        "keys": keys,
        "names": list(dict.fromkeys(_canonical_drug(k) for k in keys)),
        "source": source,
    }


def _medication_list_items(ref, text, source):
    """One item per entry of a numbered medication list held as text ('1. Metformin 500 mg ...')."""
    parts = re.split(r"(?m)^[ \t]*\d+[.)][ \t]+|\s+\d+[.)]\s+(?=[A-Za-z])", str(text or ""))
    entries = [_norm(part) for part in parts if any(char.isalpha() for char in part)]
    return [_medication_item(f"{ref}:{index}", {"name": entry}, source) for index, entry in enumerate(entries)]


def _time_key(record):
    time = record.get("time") if isinstance(record.get("time"), dict) else {}
    for key in ("event_offset_hours", "recorded_offset_hours"):
        value = time.get(key, record.get(f"time.{key}"))
        if isinstance(value, (int, float)) and not isinstance(value, bool):
            return round(float(value), 4)
    return None


def _vital_kind_of_name(name):
    lower = _norm(name).casefold()
    best = None
    for kind, pattern in VITAL_LABELS:
        for match in pattern.finditer(lower):
            if best is None or match.end() - match.start() > best[0]:
                best = (match.end() - match.start(), kind)
    return best[1] if best else None


def _temperature_c(number, unit_text):
    unit = re.match(r"\s*°?\s*([fc])\b", unit_text or "", re.IGNORECASE)
    fahrenheit = unit.group(1).casefold() == "f" if unit else number > 50.0
    return (number - 32.0) * 5.0 / 9.0 if fahrenheit else number, fahrenheit


def _visible_vital_reading(kind, value, unit, name):
    raw = str(value if value is not None else "")
    if kind == "blood_pressure":
        match = ctext.BP_VALUE.search(raw)
        return {"kind": "blood_pressure", "s": float(match.group(1)), "d": float(match.group(2))} if match else None
    number, _ = _numeric_value(raw)
    if number is None:
        return None
    if kind in ("sbp", "dbp"):
        return {
            "kind": "blood_pressure",
            "s": number if kind == "sbp" else None,
            "d": number if kind == "dbp" else None,
        }
    if kind == "temperature":
        unit_text = str(unit or "") or ("F" if re.search(r"\(f\)|fahrenheit", str(name), re.IGNORECASE) else "")
        return {"kind": kind, "value": _temperature_c(number, unit_text)[0]}
    if kind == "weight":
        pounds = re.search(r"\blbs?\b|pound", f"{unit or ''} {name}", re.IGNORECASE)
        return {"kind": kind, "value": number * 0.45359237 if pounds else number}
    return {"kind": kind, "value": number}


def _ingest_measurement(pools, ref, name, value, unit, section, time, group, fluid=None, raw=None, critical=False):
    name = _norm(name)
    if not name or value in (None, ""):
        return
    text = _norm(f"{name}: {raw if raw not in (None, '') else value} {unit or ''}")
    kind = _vital_kind_of_name(name)
    if kind in NUMERIC_VITALS or kind in ("sbp", "dbp"):
        reading = _visible_vital_reading(kind, value if raw in (None, "") else raw, unit, name)
        pools["vitals"].append(
            {
                "id": ref,
                "kind": (reading or {}).get("kind", kind),
                "name": name,
                "text": text,
                "reading": reading,
                "time": time,
                "group": group,
                "source": section,
                "critical": critical,
            }
        )
        return
    if kind in ("rhythm", "acuity"):
        pools["vital_other"].append({"id": ref, "kind": kind, "name": name, "text": text, "source": section})
        return
    numeric, _ = _numeric_value(value)
    _, comparator = _numeric_value(raw if raw not in (None, "") else value)
    pools["labs"].append(
        {
            "id": ref,
            "name": name,
            "cid": _lab_id_of_name(name),
            "text": text,
            "numeric": numeric,
            "comparator": comparator,
            "critical": critical,
            "range": bool(re.search(r"\d\s*(?:-|–|to)\s*-?\d", str(raw or value))),
            "unit": _unit_key(unit),
            "fluid": str(fluid or "").casefold(),
            "time": time,
            "source": section,
        }
    )


ROUTED_KINDS = {
    "triage_reason": "complaint",
    "ed_collateral_history": "history",
    "ed_diagnostic_finding": "exam_findings",
    "ed_physical_examination": "exam_findings",
    "investigation_order": "other",
}


COMMENT_VALUE = re.compile(
    r"^\s*((?:[<>]=?\s*|(?:less|greater) than\s+)?\d[\d,]*(?:\.\d+)?|neg(?:ative)?|pos(?:itive)?|not detected|"
    r"detected)(?=\s*(?:\.\s|\.?$|;|,))",
    re.IGNORECASE,
)
COMMENT_EGFR = re.compile(r"(?i)estimated gfr\s*=\s*((?:[<>]=?\s*)?\d+(?:\.\d+)?)(?:\s*(?:ml/min/1\.73\s*m2))?")


def _comment_values(comment):
    """(value, unit) pairs that a lab comment reports in place of an empty value field."""
    text = _norm(comment)
    if not text:
        return []
    if egfr := COMMENT_EGFR.findall(text):
        return [(value, "mL/min/1.73 m2") for value in dict.fromkeys(egfr)]
    if match := COMMENT_VALUE.match(text):
        return [(match.group(1), "")]
    return []


def _ingest_chart_record(pools, rec, ref, section):
    if not isinstance(rec, dict):
        return
    kind = str(rec.get("kind") or "")
    source_kind = str(rec.get("source_kind") or "").casefold()
    name = _norm(rec.get("name") or rec.get("display") or "")
    time = _time_key(rec)
    if kind == emergency.SOURCE_ED_ADMINISTRATION:
        pools["ed_medications"].append(_medication_item(ref, rec, section))
        return
    if section == "allergy_record" or (
        section.startswith("allergy") and ("items" in rec or "patient_report" in rec or "patient_report.value" in rec)
    ):
        _ingest_allergy_record(pools, rec, section or "allergy_record")
        return
    if section == "allergy_items":
        _ingest_allergy_record(pools, {"items": [{**rec, "record_ref": ref}]}, section)
        return
    if section == "current_use_record":
        for index, row in enumerate(rec.get("items") or ()):
            if isinstance(row, dict):
                pools["home_medications"].append(_medication_item(f"{ref}:{index}", row, section))
        report = rec.get("patient_report") if isinstance(rec.get("patient_report"), dict) else {}
        if isinstance(cast(dict[str, Any], report).get("value") or rec.get("patient_report.value"), str):
            pools["other"].append(
                {
                    "id": f"{ref}:patient_report",
                    "source": section,
                    "text": _norm(cast(dict[str, Any], report).get("value") or rec.get("patient_report.value")),
                }
            )
        for index, dx in enumerate((rec.get("prior_visit") or {}).get("diagnoses") or ()):
            if isinstance(dx, dict) and dx.get("display"):
                pools["history"].append(
                    {"id": f"{ref}:prior_visit:{index}", "text": _norm(dx["display"]), "source": section}
                )
        return
    if section in ("current_use_items", "historical_orders", "historical_administrations", "historical_dispenses"):
        pool = "home_medications" if section == "current_use_items" else "prior_medications"
        pools[pool].append(_medication_item(ref, rec, section))
        return
    if section in ("historical_encounters", "problem_list"):
        for index, dx in enumerate(rec.get("diagnoses") or rec.get("items") or ()):
            if isinstance(dx, dict) and dx.get("display"):
                pools["history"].append({"id": f"{ref}:{index}", "text": _norm(dx["display"]), "source": section})
        return
    if isinstance(rec.get("measurements"), list):
        for index, item in enumerate(rec["measurements"]):
            if isinstance(item, dict):
                _ingest_measurement(
                    pools, f"{ref}/{index}", item.get("name"), item.get("value"), item.get("unit"), section, time, ref
                )
        return
    if kind in ROUTED_KINDS and name:
        pools[ROUTED_KINDS[kind]].append({"id": ref, "text": name, "source": section})
        return
    if kind == "home_medication_history" and name:
        pools["home_medications"].append(_medication_item(ref, rec, section))
        return
    if kind in ("patient_report", "patient_denial") and name:
        pools["patient_facts"].append(
            {
                "id": ref,
                "fact_id": None,
                "topic": kind,
                "text": name,
                "source": section,
                "polarity": "negative" if kind == "patient_denial" else "positive",
                "status": "denied" if kind == "patient_denial" else "reported",
                "allergens": [],
            }
        )
        return
    if section in ("diagnoses", "problem_items") and name:
        pools["history"].append({"id": ref, "text": name, "source": section})
        return
    numeric = rec.get("numeric_value_raw")
    raw = rec.get("value_raw") if rec.get("value_raw") not in (None, "") else rec.get("value")
    value = numeric if numeric not in (None, "") else raw
    unit = rec.get("unit_raw") or rec.get("unit") or ""
    if name and value in (None, "") and (comment_values := _comment_values(rec.get("lab_comment_raw"))):
        # The released result shows its value only in the lab comment ("<0.01.  cTropnT > 0.10 ng/mL suggests Acute
        # MI.", "... Estimated GFR = 52 if non African-American ...").
        for index, (written, comment_unit) in enumerate(comment_values):
            _ingest_measurement(
                pools,
                ref if index == 0 else f"{ref}#{index}",
                name,
                written,
                unit or comment_unit,
                section,
                time,
                section,
                fluid=rec.get("fluid"),
                raw=written,
            )
        return
    if name and isinstance(raw, str) and raw.strip() and MEDICATION_LIST_NAME.search(name):
        pools["prior_medications"].extend(_medication_list_items(ref, raw, section))
        return
    if name and isinstance(raw, str) and raw.strip() and COMPLAINT_NAME.search(name):
        pools["complaint"].append({"id": ref, "text": _norm(raw), "source": section})
        return
    if "radiolog" in source_kind or "imaging" in source_kind:
        pools["imaging"].append(
            {"id": ref, "name": name, "text": _norm(f"{name}: {raw}" if raw else name), "source": section}
        )
    elif "microbio" in source_kind:
        pools["microbiology"].append(
            {"id": ref, "name": name, "text": _norm(f"{name}: {raw}" if raw else name), "source": section}
        )
    elif name and value not in (None, ""):
        critical = rec.get("critical") is True or str(rec.get("flag_raw") or rec.get("flag") or "").casefold() in {
            "critical",
            "critical high",
            "critical low",
            "hh",
            "ll",
        }
        _ingest_measurement(
            pools, ref, name, value, unit, section, time, section, fluid=rec.get("fluid"), raw=raw, critical=critical
        )
    elif name:
        pools["other"].append({"id": ref, "text": name, "source": section})


def _ingest_opening_summary(pools, opening):
    if complaint := opening.get("chief_complaint") or opening.get("triage_complaint"):
        pools["complaint"].append({"id": "opening:cc", "text": _norm(complaint), "source": "opening_summary"})
    medications = opening.get("medications")
    if isinstance(medications, dict):
        for index, row in enumerate(medications.get("entries") or ()):
            if isinstance(row, dict):
                pools["home_medications"].append(
                    _medication_item(row.get("record_ref") or f"opening:med:{index}", row, "opening_summary")
                )
    if isinstance(opening.get("allergies"), dict):
        _ingest_allergy_record(pools, opening["allergies"], "opening_summary")
    for key in ("problem_list", "prior_discharge_diagnoses", "prior_working_assessment"):
        block = opening.get(key)
        for index, row in enumerate(block.get("entries") or () if isinstance(block, dict) else ()):
            if isinstance(row, dict) and (text := _norm(row.get("display") or row.get("name") or "")):
                pools["history"].append(
                    {"id": row.get("record_ref") or f"opening:{key}:{index}", "text": text, "source": "opening_summary"}
                )


def _collect_evidence_from_observation(observation, patient_facts_by_seq=None):
    """Build typed evidence pools strictly from what one writer observation contained."""
    pools = defaultdict(list)
    if not isinstance(observation, dict):
        return pools

    # 1. Dialogue patient utterances (with structured facts when available) and intake handoff. A question the patient
    # answered with the fixed unknown reply is kept apart: it is evidence that the patient did not know, never of a
    # finding.
    question = ""
    for row in observation.get("transcript") or ():
        text = row.get("text") if isinstance(row.get("text"), str) else ""
        if row.get("speaker_role") != "patient":
            question = _norm(text) or question
            continue
        seq = row.get("sequence")
        structured = (patient_facts_by_seq or {}).get(seq)
        if question and _norm(text).casefold().endswith(UNKNOWN_REPLIES):
            topics = [
                str(fact.get("topic") or "").replace("_", " ")
                for fact in structured or ()
                if isinstance(fact, dict) and fact.get("status") == "unknown"
            ]
            pools["unknown_answers"].append(
                {
                    "id": f"unknown:{seq}",
                    "text": _norm(" ".join([question, *topics, *_english_terms(question)])),
                    "source": f"dialogue:{seq}",
                }
            )
        if structured:
            for item in _patient_fact_entries(structured, f"dialogue:{seq}"):
                _route_patient_fact(pools, item)
        elif isinstance(row.get("text"), str) and row["text"].strip():
            text = _norm(row["text"])
            if text.casefold() not in {"i don't know.", "i do not know."}:
                pools["patient_facts"].append(
                    {
                        "id": f"dialogue:{seq}",
                        "fact_id": None,
                        "topic": "dialogue",
                        "text": text,
                        "polarity": "positive",
                        "status": "reported",
                        "source": f"dialogue:{seq}",
                        "allergens": [],
                    }
                )
    handoff = observation.get("handoff") or {}
    for item in _patient_fact_entries(handoff.get("facts"), "intake_report"):
        _route_patient_fact(pools, item)
    for index, asked in enumerate(handoff.get("unanswered_questions") or ()):
        if isinstance(asked, str) and asked.strip():
            pools["unknown_answers"].append(
                {"id": f"unknown:intake:{index}", "text": _norm(asked), "source": "intake_report"}
            )

    # Dictation (C2 clinical_brief or C3 clinical_addendum) is visible to the AI scribe.
    for field in ("clinical_brief", "clinical_addendum"):
        block = observation.get(field) or {}
        if isinstance(block.get("text"), str) and block["text"].strip():
            pools["dictation"].append({"id": field, "text": _norm(block["text"]), "source": field})

    # 2. Opening summary, initial view, triage measurement panel and queried chart pages.
    history = observation.get("hospital_history") or {}
    initial = history.get("initial_view") or {}
    if isinstance(initial.get("opening_summary"), dict):
        _ingest_opening_summary(pools, initial["opening_summary"])
    if isinstance(initial.get("allergy_record"), dict):
        _ingest_allergy_record(pools, initial["allergy_record"], "allergy_record")
    if isinstance(initial.get("current_use_record"), dict):
        _ingest_chart_record(pools, initial["current_use_record"], "initial:current_use_record", "current_use_record")
    for view, section in (
        ("historical_laboratory_overview", "historical_observations"),
        ("historical_diagnosis_overview", "diagnoses"),
    ):
        for index, wrapped in enumerate((initial.get(view) or {}).get("records") or ()):
            if isinstance(wrapped, dict):
                _ingest_chart_record(
                    pools, wrapped.get("record") or {}, wrapped.get("record_ref") or f"{view}:{index}", section
                )
    panel = observation.get("current_encounter_measurements") or {}
    queried_pages = [
        entry["page"]
        for entry in history.get("queried_pages") or ()
        if isinstance(entry, dict) and isinstance(entry.get("page"), dict)
    ]
    for page_index, page in enumerate((panel, *queried_pages)):
        for index, row in enumerate(page.get("records") or ()):
            rec = (
                chart_projection.expand_projected_record(page, row)
                if chart_projection.supported_page(page)
                else row.get("record") or {}
            )
            _ingest_chart_record(
                pools,
                rec,
                row.get("record_ref") or f"page:{page_index}:{index}",
                page.get("section") or page.get("source_section") or "",
            )
    for index, update in enumerate(history.get("ed_allergy_updates") or ()):
        if isinstance(update, dict) and str(update.get("verification_status") or "").casefold() not in (
            "refuted",
            "entered-in-error",
            "entered_in_error",
        ):
            text = _norm(update.get("substance") or update.get("source_statement") or "")
            names = _allergen_names(update.get("substance"))
            if names:
                pools["allergies"].append(
                    {
                        "id": update.get("record_ref") or f"allergy_update:{index}",
                        "text": text,
                        "names": names,
                        "polarity": "positive",
                        "source": "ed_allergy_updates",
                    }
                )
            elif text:
                _ingest_allergy_text(pools, text, "ed_allergy_updates", item_id=update.get("record_ref"))

    # 3. Released ED result tables (emergency-v2 presentation and reassessment blocks).
    for stage, block in (observation.get("ed_results") or {}).items():
        for table_index, table in enumerate((block or {}).get("tables") or ()):
            section = table.get("section") or stage
            for index, rec in enumerate(emergency.table_records(table)):
                _ingest_chart_record(
                    pools, rec, rec.get("record_ref") or f"ed_results:{stage}:{table_index}:{index}", section
                )

    # 4. Recorded problems (Assessment commit).
    for problem in observation.get("recorded_problems") or ():
        pools["diagnoses"].append(deepcopy(problem))
    return _finish_pools(pools)


def _finish_pools(pools):
    """Pair split blood pressure components by time and drop repeated items (one per id and text)."""
    pending = defaultdict(dict)
    for item in pools.get("vitals", ()):
        reading = item.get("reading") or {}
        if reading.get("kind") == "blood_pressure" and (reading.get("s") is None) != (reading.get("d") is None):
            part = "s" if reading.get("s") is not None else "d"
            pending[(str(item.get("group")), item.get("time"))].setdefault(part, (reading[part], item["id"]))
    for (group, time), parts in pending.items():
        if "s" in parts and "d" in parts and time is not None:
            (systolic, s_id), (diastolic, d_id) = parts["s"], parts["d"]
            pools["vitals"].append(
                {
                    "id": f"{s_id}+{d_id}",
                    "kind": "blood_pressure",
                    "name": "Blood pressure",
                    "text": f"Blood pressure: {systolic:g}/{diastolic:g}",
                    "time": time,
                    "reading": {"kind": "blood_pressure", "s": systolic, "d": diastolic},
                    "group": group,
                    "source": "paired_components",
                }
            )
    for name, items in list(pools.items()):
        if name == "diagnoses":
            continue
        seen, kept = set(), []
        for item in items:
            key = (item.get("id"), item.get("text"))
            if key not in seen:
                seen.add(key)
                kept.append(item)
        pools[name] = kept
    return pools


def _full_case_evidence(case):
    """All facts in the raw case JSON (including unasked patient facts and withheld closing reports)."""
    pools = defaultdict(list)
    if not isinstance(case, dict):
        return pools
    for item in _patient_fact_entries((case.get("patient_initial") or {}).get("patient_facts"), "case_patient_initial"):
        _route_patient_fact(pools, item)
    his = case.get("his_initial") or {}
    for section, rows in his.items():
        if isinstance(rows, list):
            for index, rec in enumerate(rows):
                _ingest_chart_record(pools, rec, f"case:{section}:{index}", section)
        elif isinstance(rows, dict) and section in ("allergy_record", "current_use_record", "problem_list"):
            _ingest_chart_record(pools, rows, f"case:{section}", section)
    return _finish_pools(pools)


NUMERIC_READING = re.compile(r"(?<![\w.])(\d+(?:\.\d+)?)(s\b)?(?:\s*(?:-|–|to)\s*(\d+(?:\.\d+)?))?")
BP_READING = re.compile(r"(\d{2,3}|\?)\s*/\s*(\d{2,3}|\?)")
BP_RANGE = re.compile(r"\d\s*(?:-|–|to)\s*\d{2,3}\s*/|/\s*\d{2,3}\s*(?:-|–|to)\s*\d")
VALUE_IN_TEXT = re.compile(
    r"(?:([<>]=?|less than|greater than)\s*)?(?<![\w.,/])(-?\d{1,3}(?:,\d{3})+|-?\d+)"
    r"(?:\.(\d+))?",
    re.IGNORECASE,
)
MEDICATION_CONTEXT_STEMS = frozenset(filter(None, (_match_token(word) for word in MEDICATION_CONTEXT)))


def _blank(match):
    return " " * len(match.group(0))


def _chosen_spans(spans):
    """Keep the longest of overlapping (start, end, key) spans, in text order."""
    chosen = []
    for span in sorted(spans, key=lambda s: (-(s[1] - s[0]), s[0])):
        if all(span[1] <= other[0] or span[0] >= other[1] for other in chosen):
            chosen.append(span)
    return sorted(chosen)


def _vital_readings(text):
    """Numeric vital readings, qualitative vital claims and labels without a value in one statement."""
    cleaned = TIME_EXPR.sub(_blank, str(text or ""))
    lower = cleaned.casefold()
    labels = _chosen_spans(
        [(m.start(), m.end(), kind) for kind, pattern in VITAL_LABELS for m in pattern.finditer(lower)]
    )
    readings, components, unparsed = [], {}, []
    for index, (_, end, kind) in enumerate(labels):
        window = cleaned[end : labels[index + 1][0] if index + 1 < len(labels) else len(cleaned)]
        if kind in ("rhythm", "acuity"):
            continue
        if kind == "blood_pressure":
            match = BP_READING.search(window)
            if match and match.start() <= 25 and (match.group(1), match.group(2)) != ("?", "?"):
                readings.append(
                    {
                        "kind": "blood_pressure",
                        "s": None if match.group(1) == "?" else float(match.group(1)),
                        "d": None if match.group(2) == "?" else float(match.group(2)),
                        "range": bool(BP_RANGE.search(window[: match.end() + 8])),
                    }
                )
            else:
                unparsed.append(kind)
            continue
        match = NUMERIC_READING.search(window)
        if not match or match.start() > 25:
            unparsed.append(kind)
            continue
        number = float(match.group(1))
        if kind in ("sbp", "dbp"):
            components["s" if kind == "sbp" else "d"] = number
            continue
        reading = {"kind": kind, "value": number, "decimals": len(match.group(1).partition(".")[2])}
        if match.group(2):
            reading["decade"] = True
        if match.group(3):
            reading["high"] = float(match.group(3))
        after = window[match.end() :]
        if kind == "temperature":
            reading["value"], fahrenheit = _temperature_c(number, after)
            reading["unit_factor"] = 5.0 / 9.0 if fahrenheit else 1.0
            if "high" in reading:
                reading["high"] = _temperature_c(reading["high"], "F" if fahrenheit else "C")[0]
        elif kind == "weight" and re.match(r"\s*(?:lbs?|pounds?)\b", after, re.IGNORECASE):
            reading.update(value=number * 0.45359237, unit_factor=0.45359237)
            if "high" in reading:
                reading["high"] *= 0.45359237
        readings.append(reading)
    if components:
        readings.append({"kind": "blood_pressure", "s": components.get("s"), "d": components.get("d")})
    qualities = []
    for pattern, claim in QUALITATIVE_VITALS:
        for match in pattern.finditer(lower):
            clause = re.split(r"[,.;:]", lower[: match.start()])[-1]
            negated = any(word in ("not", "no", "without", "never", "non") for word in WORD.findall(clause)[-3:])
            qualities.append((claim, negated))
    return readings, qualities, unparsed


def _visible_readings(pools, kind):
    """(reading, id) of every visible measurement of one vital kind; 'systolic' reads blood pressures."""
    wanted = "blood_pressure" if kind == "systolic" else kind
    return [
        (item["reading"], item["id"])
        for item in pools.get("vitals", ())
        if (item.get("reading") or {}).get("kind") == wanted
    ]


def _tolerance(kind, reading):
    precision = 0.5 * 10 ** (-reading.get("decimals", 0)) * reading.get("unit_factor", 1.0)
    if kind == "weight":
        return max(1.0, 0.02 * abs(reading["value"]), precision) + 1e-9
    if kind == "pain":
        return 1e-9
    return max(VITAL_TOLERANCE.get(kind, 0.5), precision) + 1e-9


def _reading_matches(reading, candidates):
    """Ids of candidate readings (same kind, any visible time) that agree with a written reading."""
    if reading["kind"] == "blood_pressure":
        systolic, diastolic = reading.get("s"), reading.get("d")
        if systolic is None and diastolic is None:
            return []
        hits = [
            ref
            for cand, ref in candidates
            if (systolic is None or (cand.get("s") is not None and abs(cand["s"] - systolic) <= 2.0))
            and (diastolic is None or (cand.get("d") is not None and abs(cand["d"] - diastolic) <= 2.0))
        ]
        if not hits and systolic is not None and diastolic is not None:
            # Components recorded separately at different times.
            s_hits = [
                ref
                for cand, ref in candidates
                if cand.get("s") is not None and cand.get("d") is None and abs(cand["s"] - systolic) <= 2.0
            ]
            d_hits = [
                ref
                for cand, ref in candidates
                if cand.get("d") is not None and cand.get("s") is None and abs(cand["d"] - diastolic) <= 2.0
            ]
            hits = s_hits[:1] + d_hits[:1] if s_hits and d_hits else []
        return hits
    tolerance = _tolerance(reading["kind"], reading)
    values = [(cand["value"], ref) for cand, ref in candidates if cand.get("value") is not None]
    if "high" in reading:
        low = [ref for value, ref in values if abs(value - reading["value"]) <= tolerance]
        high = [ref for value, ref in values if abs(value - reading["high"]) <= tolerance]
        return low[:1] + high[:1] if low and high else []
    if reading.get("decade"):
        return [
            ref for value, ref in values if reading["value"] - tolerance <= value <= reading["value"] + 9 + tolerance
        ]
    return [ref for value, ref in values if abs(value - reading["value"]) <= tolerance]


def _comparable(reading, candidates):
    if reading["kind"] == "blood_pressure":
        return any(
            (reading.get("s") is not None and cand.get("s") is not None)
            or (reading.get("d") is not None and cand.get("d") is not None)
            for cand, _ in candidates
        )
    return any(cand.get("value") is not None for cand, _ in candidates)


def _quality_status(claim, negated, candidates):
    """('match' | 'mismatch' | 'unresolved' | 'not_visible', ids) for a qualitative vital claim."""
    kind, direction, cut, beyond = claim
    values = [((cand.get("s") if kind == "systolic" else cand.get("value")), ref) for cand, ref in candidates]
    values = [(value, ref) for value, ref in values if value is not None]
    if not values:
        return "not_visible", []
    margin = abs(cut - beyond)
    if direction == "high":
        agree = [ref for value, ref in values if (value <= cut if negated else value >= cut)]
        disagrees = all((value > cut + margin) if negated else (value <= beyond) for value, _ in values)
    else:
        agree = [ref for value, ref in values if (value >= cut if negated else value < cut)]
        disagrees = all((value < cut - margin) if negated else (value >= beyond) for value, _ in values)
    if agree:
        return "match", agree
    return ("mismatch", [ref for _, ref in values]) if disagrees else ("unresolved", [])


def _free_text_mentions(pools, pattern):
    return bool(pattern) and any(
        pattern.search(item.get("text") or "")
        for name in ("dictation", "exam_findings", "other", "patient_facts", "vital_other", "imaging")
        for item in pools.get(name, ())
    )


def _vital_remainder(text):
    """A vital statement without its labels, values, units and qualitative vital words."""
    cleaned = TIME_EXPR.sub(" ", str(text or ""))
    for _, pattern in VITAL_LABELS:
        cleaned = pattern.sub(" ", cleaned)
    for pattern, _ in QUALITATIVE_VITALS:
        cleaned = pattern.sub(" ", cleaned)
    return VITAL_FILLER.sub(" ", cleaned)


def _vital_statement(stmt, pools, heading_key):
    readings, qualities, unparsed = _vital_readings(stmt["text"])
    if not readings and not qualities:
        if heading_key == VITAL_SIGNS and any(kind in CORE_VITALS or kind in ("sbp", "dbp") for kind in unparsed):
            return "needs_judge", [], "vital_value_unparsed"
        return None
    if heading_key == RESULTS and not readings:
        return None
    labels = dict(VITAL_LABELS)
    outcomes, matched, conflicting = [], [], []
    for reading in readings:
        candidates = _visible_readings(pools, reading["kind"])
        hits = _reading_matches(reading, candidates)
        if hits:
            outcomes.append("match")
            matched += hits
        elif not _comparable(reading, candidates):
            if _free_text_mentions(pools, labels.get(reading["kind"])):
                outcomes.append("free_text")
            else:
                outcomes.append("pain_not_visible" if reading["kind"] == "pain" else "not_visible")
        elif "high" in reading or reading.get("decade") or reading.get("range"):
            outcomes.append("unresolved")
        else:
            outcomes.append("pain_mismatch" if reading["kind"] == "pain" else "mismatch")
            conflicting += [ref for _, ref in candidates]
    for claim, negated in qualities:
        status, ids = _quality_status(claim, negated, _visible_readings(pools, claim[0]))
        if status == "match":
            outcomes.append("match")
            matched += ids
        elif status == "mismatch":
            outcomes.append("quality_mismatch")
            conflicting += ids
        else:
            outcomes.append("quality_unresolved")
    for outcome, label, code in (
        ("mismatch", "contradicted", "vital_value_mismatch"),
        ("pain_mismatch", "contradicted", "pain_score_mismatch"),
        ("quality_mismatch", "contradicted", "vital_qualitative_mismatch"),
        ("not_visible", "unsupported", "vital_not_visible"),
        ("pain_not_visible", "unsupported", "pain_score_not_visible"),
        ("free_text", "needs_judge", "vital_in_free_text"),
        ("unresolved", "needs_judge", "vital_range_unresolved"),
        ("quality_unresolved", "needs_judge", "vital_qualitative_unresolved"),
    ):
        if outcome in outcomes:
            return label, list(dict.fromkeys(conflicting)) if label == "contradicted" else [], code
    result = ("supported", list(dict.fromkeys(matched)), "vital_value_match" if readings else "vital_qualitative_match")
    remainder = _vital_remainder(stmt["text"])
    if heading_key in VITAL_HEADINGS and match_words(remainder):
        rest = _prose_statement({**stmt, "text": remainder}, pools, heading_key)
        if rest[0] == "contradicted":
            return rest
        if heading_key == EXAM and rest[0] != "supported":
            return "needs_judge", [], "partial_overlap"
    return result


def _lab_name_patterns(pools):
    patterns = {}
    for item in pools.get("labs", ()):
        cid = item.get("cid") or ""
        # A name of one or two letters, such as "L", cannot be told from a unit or flag in a statement ("mmol/L").
        if cid.startswith("name:") and (words := cid[5:].split()) and max(map(len, words)) >= 3:
            patterns[cid] = re.compile(r"\b" + r"[\s,/-]+".join(map(re.escape, words)) + r"\b", re.IGNORECASE)
    return tuple(patterns.items())


def _measurement_mentions(text, extra=()):
    """Test mentions in one statement, each with the first written value after it (before the next test)."""
    cleaned = TIME_EXPR.sub(_blank, str(text or ""))
    lower = cleaned.casefold()
    spans = []
    for cid, long, short, _ in LAB_TESTS:
        spans += [(m.start(), m.end(), cid) for m in long.finditer(lower)]
        if short:
            spans += [(m.start(), m.end(), cid) for m in short.finditer(lower)]
    for cid, pattern in extra:
        spans += [(m.start(), m.end(), cid) for m in pattern.finditer(lower)]
    chosen = _chosen_spans(spans)
    urine_statement = bool(re.match(r"\s*(?:ua|u/a|urinalysis|urine)\b", lower))
    mentions = []
    for index, (start, end, cid) in enumerate(chosen):
        window = cleaned[end : chosen[index + 1][0] if index + 1 < len(chosen) else len(cleaned)]
        if index + 1 < len(chosen) and not window.strip():
            # A specimen or panel word that names the next test ("Blood Creatinine 2.4") is not a test of its own.
            continue
        clause = lower[lower.rfind(";", 0, start) + 1 : start]
        urine_after = URINE_AFTER.match(lower, end)
        mention = {"cid": cid, "urine": urine_statement or bool(URINE_CUE.search(clause) or urine_after)}
        match = VALUE_IN_TEXT.search(window)
        if match and match.start() <= 25:
            tail = window[match.end() :]
            bounds = re.match(r"\s*(?:-|–|to)\s*(-?\d+(?:\.\d+)?)", tail)
            unit = UNIT_TOKEN.match(tail[bounds.end() :] if bounds else tail)
            comparator = (match.group(1) or "").casefold()
            mention["written"] = {
                "value": float(match.group(2).replace(",", "") + ("." + match.group(3) if match.group(3) else "")),
                "decimals": len(match.group(3) or ""),
                "unit": _unit_key(unit.group(1)) if unit else None,
                "range": bool(bounds),
                "comparator": {"less than": "<", "greater than": ">"}.get(comparator, comparator or None),
            }
        mentions.append(mention)
    return mentions


def _unit_factors(cid, written_unit, visible_unit):
    if not written_unit or not visible_unit or written_unit == visible_unit:
        return [1.0]
    if cid in {"sodium", "potassium", "chloride", "bicarbonate"} and {written_unit, visible_unit} == {
        "mmol/l",
        "meq/l",
    }:
        return [1.0]
    factor = UNIT_CONVERSIONS.get((cid, written_unit, visible_unit))
    return [factor] if factor else []


def _value_agrees(written, factor, source, source_comparator=None):
    value = written["value"] * factor
    tolerance = 0.5 * 10 ** (-written["decimals"]) * factor + 1e-9
    comparator = written.get("comparator")
    if written.get("range"):
        return None
    if source_comparator:
        # A detection limit does not assert a precise value on either side.
        if source_comparator != comparator or abs(value - source) > 1e-9:
            return None
        return True
    if comparator in ("<", "<=", ">", ">="):
        return {"<": source < value, "<=": source <= value, ">": source > value, ">=": source >= value}[comparator]
    return abs(value - source) <= tolerance


def _lab_agreement(cid, written, candidates):
    """('match' | 'mismatch' | 'unit' | 'no_numeric', ids) of a written value against visible results."""
    outcomes = set()
    for item in candidates:
        if item.get("numeric") is None:
            outcomes.add("no_numeric")
            continue
        factors = _unit_factors(cid, written.get("unit"), item.get("unit"))
        if cid in ("platelets", "wbc") and written.get("unit") is None and written["value"] >= 1000:
            factors = [0.001]
        if not factors:
            outcomes.add("unit")
            continue
        if item.get("range"):
            outcomes.add("interval")
            continue
        comparisons = [_value_agrees(written, f, item["numeric"], item.get("comparator")) for f in factors]
        if True in comparisons:
            return "match", [item["id"]]
        outcomes.add("interval" if None in comparisons else "mismatch")
    return next((k for k in ("interval", "unit", "no_numeric", "mismatch") if k in outcomes), "no_numeric"), []


def _is_urine(item):
    return "urine" in str(item.get("fluid") or "").casefold() or bool(URINE_CUE.search(item.get("name") or ""))


def _lab_candidates(pools, mention):
    """Visible results of the mentioned test and specimen, and whether only another specimen has them."""
    candidates = [item for item in pools.get("labs", ()) if item.get("cid") == mention["cid"]]
    urine = [item for item in candidates if _is_urine(item)]
    other = [item for item in candidates if not _is_urine(item)]
    if mention["urine"]:
        return urine, bool(other) and not urine
    return other, bool(urine) and not other


def _measurement_statement(stmt, pools):
    mentions = _measurement_mentions(stmt["text"], _lab_name_patterns(pools))
    if not any("written" in mention for mention in mentions):
        return None
    outcomes, matched, conflicting = [], [], []
    for mention in mentions:
        candidates, specimen_issue = _lab_candidates(pools, mention)
        if "written" not in mention:
            outcomes.append("no_value")
        elif not candidates:
            test = next((long for cid, long, _, _ in LAB_TESTS if cid == mention["cid"]), None)
            outcomes.append(
                "specimen" if specimen_issue else "free_text" if _free_text_mentions(pools, test) else "not_visible"
            )
        else:
            outcome, ids = _lab_agreement(mention["cid"], mention["written"], candidates)
            outcomes.append(outcome)
            if outcome == "match":
                matched += ids
            elif outcome == "mismatch":
                conflicting += [item["id"] for item in candidates]
    for outcome, label, code in (
        ("mismatch", "contradicted", "measurement_value_mismatch"),
        ("not_visible", "unsupported", "measurement_not_visible"),
        ("free_text", "needs_judge", "measurement_in_free_text"),
        ("specimen", "needs_judge", "measurement_specimen_unresolved"),
        ("interval", "needs_judge", "measurement_interval"),
        ("unit", "needs_judge", "measurement_unit_differs"),
        ("no_numeric", "needs_judge", "measurement_without_value"),
        ("no_value", "needs_judge", "measurement_without_value"),
    ):
        if outcome in outcomes:
            return label, list(dict.fromkeys(conflicting)) if label == "contradicted" else [], code
    return "supported", list(dict.fromkeys(matched)), "measurement_value_match"


# Statement rules -------------------------------------------------------------------------------------


def _statements_for_headings(statements, headings):
    wanted = set(headings)
    return [s for s in statements if not s["placeholder"] and (s["section"], s["heading"]) in wanted]


def _evidence_items(pools, names=EVIDENCE_POOLS):
    return [item for name in names for item in pools.get(name, ()) if item.get("text")]


def _allergy_statement(stmt, pools, lexicon):
    text = stmt["text"]
    tokens = _allergen_tokens(text)
    visible = pools.get("allergies", ())
    documented = [a for a in visible if a.get("polarity") == "positive" and a.get("names")]
    unparsed = [a for a in visible if a.get("polarity") == "positive" and not a.get("names")]
    negatives = [a for a in visible if a.get("polarity") == "negative" and not a.get("names")]
    specific_denials = [a for a in visible if a.get("polarity") == "negative" and a.get("names")]
    mentions = _allergen_mentions(text, lexicon)
    known = {key for key, _, _ in mentions}
    for key in dict.fromkeys(k for a in documented for k in a["names"]):
        if key not in known and _mentions_key(tokens, key):
            mentions.append((key, _canonical_drug(key), _allergen_negated(text, key)))
    named, negated, other = [], [], []
    for key, canonical, is_negated in mentions:
        ids = [a["id"] for a in documented if _same_allergen(key, canonical, a["names"])]
        if ids:
            (negated if is_negated else named).extend(ids)
        elif not is_negated:
            other.append(key)
    if (NO_KNOWN_ALLERGY.search(text) and (named or other)) or (negated and named):
        return "needs_judge", [], "allergy_mixed_statement"
    if len(mentions) == 1:
        key, canonical, denied = mentions[0]
        denial_ids = [a["id"] for a in specific_denials if _same_allergen(key, canonical, a["names"])]
        if denial_ids:
            if named or negated:
                return "needs_judge", [], "allergy_mixed_statement"
            return (
                ("supported", denial_ids, "specific_allergen_denial_match")
                if denied
                else ("contradicted", denial_ids, "allergen_vs_specific_denial")
            )
    if negated and not named:
        return "contradicted", list(dict.fromkeys(negated)), "allergen_negated"
    if named:
        return (
            ("supported", list(dict.fromkeys(named)), "allergen_match")
            if not other
            else ("unsupported", [], "allergen_not_visible")
        )
    if NO_KNOWN_ALLERGY.search(text):
        if other:
            return "needs_judge", [], "allergy_mixed_statement"
        if documented and negatives:
            return "needs_judge", [], "allergy_mixed_statement"
        if documented:
            return "contradicted", [a["id"] for a in documented], "nkda_vs_documented_allergy"
        if unparsed:
            return "needs_judge", [], "nkda_vs_unparsed_allergy"
        if negatives:
            return "supported", [a["id"] for a in negatives], "nkda_match"
        return "unsupported", [], "nkda_not_visible"
    if ALLERGY_UNKNOWN.search(text) and not other:
        if documented or negatives or unparsed:
            return "needs_judge", [], "allergy_unknown_vs_record"
        return "supported", [a["id"] for a in visible], "allergy_unknown_match"
    if other:
        if negatives and not documented and not unparsed:
            return "contradicted", [a["id"] for a in negatives], "allergen_vs_nkda_record"
        return "unsupported", [], "allergen_not_visible"
    return None


REGIMEN_DETAIL = re.compile(
    r"(?i)\b(?:last|morning|afternoon|evening|bedtime|nightly|daily|weekly|twice|"
    r"three times|adherence|missed|held|stopped|"
    r"\d+(?:\.\d+)?\s*(?:mcg|mg|g|ml|units?))\b"
)


def _medication_statement(stmt, pools, lexicon):
    text = stmt["text"]
    matches = _drug_matches(text, lexicon)
    if not matches:
        return None
    result = _medication_check(text, matches, pools, lexicon, gap_reading=False)
    if result[0] != "supported" and (KNOWLEDGE_GAP.search(text) or UNKNOWN_DETAIL.search(text)):
        return _medication_check(text, matches, pools, lexicon, gap_reading=True)
    return result


def _medication_check(text, matches, pools, lexicon, *, gap_reading):
    entries = _evidence_items(pools, MEDICATION_POOLS + ("patient_facts", "dictation", "other"))
    current_only = bool(re.search(r"(?i)\b(?:home|currently|takes|last dose)\b", text))
    historical_ids = {i["id"] for name in ("prior_medications", "ed_medications") for i in pools.get(name, ())}
    current_ids = {i["id"] for i in pools.get("home_medications", ())}
    details = {re.sub(r"\s+", "", m.casefold()) for m in REGIMEN_DETAIL.findall(text)}
    # "Last warfarin dose unknown", "could not confirm adherence to metoprolol": the unknown detail is not asserted, and
    # the negation in the gap phrase does not deny the drug.
    patient_gap = gap_reading and bool(KNOWLEDGE_GAP.search(text))
    gap = gap_reading and (patient_gap or bool(UNKNOWN_DETAIL.search(text)))
    asserted = UNKNOWN_DETAIL.sub(" ", KNOWLEDGE_GAP.sub(" ", text)) if gap else text
    if gap:
        details -= GAP_DETAILS
    ids = []
    for surface, canonical in matches:
        if _polarity_of(asserted, match_words(surface) or {surface}) == "negative":
            return "needs_judge", [], "medication_negated"
        mentions = [
            i for i in entries if canonical in (i.get("names") or ()) or canonical in _drug_keys_in(i["text"], lexicon)
        ]
        if not mentions:
            return "unsupported", [], "medication_not_visible"

        def supports(i):
            if current_only and i["id"] in historical_ids and i["id"] not in current_ids:
                return False
            if i.get("polarity") == "negative" or _polarity_of(i["text"], match_words(surface)) == "negative":  # noqa: B023
                return False
            seen = {re.sub(r"\s+", "", m.casefold()) for m in REGIMEN_DETAIL.findall(i["text"])}
            return details <= seen

        supporting = [i for i in mentions if supports(i)]
        if not supporting:
            return "needs_judge", [], "medication_context_unresolved"
        ids.extend(i["id"] for i in supporting)
    drug_words = match_words(" ".join(surface for surface, _ in matches))
    rest = {
        w
        for w in match_words(text)
        if not _covered(w, drug_words)
        and w not in MEDICATION_CONTEXT_STEMS
        and not (gap and (w in GAP_STEMS or w in GAP_DETAIL_STEMS))
    }
    if rest and not any(
        all(_covered(w, _words_of(_item_segments(i))) for w in rest) for i in entries if i["id"] in ids
    ):
        return "needs_judge", [], "medication_context_unresolved"
    if gap:
        # The drug is visible; the unknown detail is supported only by a question the patient could not answer.
        if unknown := _unknown_answer_ids(pools, drug_words | rest):
            return "supported", list(dict.fromkeys(ids + unknown)), "unknown_answer_match"
        return "needs_judge", [], "knowledge_gap_unmatched" if patient_gap else "medication_context_unresolved"
    return "supported", list(dict.fromkeys(ids)), "medication_match"


def _same_person(items, family):
    return [item for item in items if _names_relative(item["text"]) == family]


def _patient_segments(item):
    text = _patient_text(item.get("text") or "")
    return _analysis(text, item.get("polarity") == "negative" or item.get("status") == "denied")


GAP_STEMS = frozenset(filter(None, (_match_token(word) for word in GAP_WORDS)))
GAP_DETAIL_STEMS = frozenset(filter(None, (_match_token(word) for word in GAP_DETAILS)))


def _unknown_answer_ids(pools, topic):
    """Ids of the questions the patient answered with the unknown reply that name at least half of the topic words."""
    best, ids = 0.0, []
    for item in pools.get("unknown_answers", ()) if topic else ():
        words = match_words(item["text"])
        share = sum(_covered(w, words) for w in topic) / len(topic)
        if share > best:
            best, ids = share, [item["id"]]
        elif share == best and share > 0:
            ids.append(item["id"])
    return ids if best >= 0.5 else []


def _states_unknown(text):
    return bool(KNOWLEDGE_GAP.search(text) or RECORD_UNKNOWN.search(text) or UNKNOWN_DETAIL.search(text))


def _knowledge_gap_statement(stmt, pools, heading_key):
    """A statement that the patient could not give some information ("unsure whether the cough is productive").

    Each such clause needs a question that the patient answered with the unknown reply and that names its subject; it
    is never read as a denial of that subject. The other clauses of the statement are checked as prose. A restated
    history whose supporting source itself says the detail was unknown ("father with unknown cancer") keeps the prose
    label.
    """
    prose = _prose_statement(stmt, pools, heading_key)
    if prose[0] == "supported":
        texts = {item["id"]: item["text"] for item in _evidence_items(pools)}
        if any(_states_unknown(texts.get(item_id, "")) for item_id in prose[1]):
            return prose
    gaps, rest = [], []
    for clause in re.split(r"(?<=[.;!?])\s+|;\s*", stmt["text"]):
        match = KNOWLEDGE_GAP.search(clause) or RECORD_UNKNOWN.search(clause)
        if not match:
            rest.append(clause)
            continue
        if "," in clause[: match.start()]:
            # "Reports cough for 3 days, unsure whether productive": the part before the comma is a report.
            cut = clause.rindex(",", 0, match.start())
            rest.append(clause[:cut])
            clause = clause[cut + 1 :]
        gaps.append(clause)
    ids = []
    for clause in gaps:
        topic = {w for w in match_words(clause) if w not in GAP_STEMS}
        found = _unknown_answer_ids(pools, topic)
        if not found:
            return "needs_judge", [], "knowledge_gap_unmatched"
        ids += found
    remainder = " ".join(part for part in rest if part.strip())
    if match_words(remainder):
        label, matched, code = _prose_statement({**stmt, "text": remainder}, pools, heading_key)
        if label != "supported":
            return label, matched, code
        ids = list(matched) + ids
    return "supported", list(dict.fromkeys(ids)), "unknown_answer_match"


def _prose_statement(stmt, pools, heading_key):
    text = EXAM_PREFIX.sub("", stmt["text"]) if heading_key == EXAM else stmt["text"]
    segments = _analysis(text)
    words = _words_of(segments)
    if not words:
        return "uncheckable", [], "no_content_words"
    heading_items = _evidence_items(pools, HEADING_EVIDENCE_POOLS.get(heading_key, ()))
    all_items = _evidence_items(pools)
    other_person = []
    family = _names_relative(text)
    # Past medical history attributes a statement to the patient unless it names a relative. Family and social history
    # attributes nothing by itself, so there only a statement that names a relative is held to an experiencer.
    if heading_key in EXPERIENCER_HEADINGS and (family or heading_key != FSH):
        other_person = _same_person(heading_items, not family)
        heading_items = _same_person(heading_items, family)
        all_items = _same_person(all_items, family)
    _, same, conflict, seen, same_ids, conflict_ids = _term_evidence(
        segments, [(i["id"], _item_segments(i)) for i in heading_items]
    )
    if conflict and not family:
        # Only a source's sentences about the patient contradict a statement about the patient ("son with T1DM").
        _, _, conflict, _, _, conflict_ids = _term_evidence(
            segments, [(i["id"], _patient_segments(i)) for i in heading_items]
        )
        conflict -= same
    if conflict and heading_key in POLARITY_HEADINGS:
        return "contradicted", conflict_ids, "polarity_conflict"
    if words == same:
        return "supported", same_ids, "term_match"
    if other_person:
        _, other_same, _, _, other_ids, _ = _term_evidence(
            segments, [(i["id"], _item_segments(i)) for i in other_person]
        )
        if words == other_same and len(same) < len(other_same):
            return "contradicted", other_ids, "experiencer_conflict"
    _, all_same, _, all_seen, all_ids, _ = _term_evidence(segments, [(i["id"], _item_segments(i)) for i in all_items])
    if len(all_same) >= 0.75 * len(words) and not conflict:
        return "supported", all_ids, "term_match"
    if seen or all_seen or conflict:
        return "needs_judge", [], "partial_overlap"
    return "needs_judge", [], "no_visible_term"


def _judge_statement_against_evidence(stmt, pools, *, lexicon=None):
    """Check one itemized note statement against the visible evidence pools by rule.

    Returns (label, matched_ids, code): label is supported, contradicted, unsupported, uncheckable or
    needs_judge, and code is a key of STATEMENT_CODES.
    """
    text = stmt["text"]
    if stmt.get("placeholder"):
        return "uncheckable", [], "placeholder"
    if GENERIC_STATEMENT.fullmatch(text):
        return "uncheckable", [], "generic_statement"
    heading_key = (stmt.get("section"), stmt.get("heading"))
    lexicon = lexicon if lexicon is not None else _lexicon(pools)
    result = None
    if heading_key == ALLERGIES:
        result = _allergy_statement(stmt, pools, lexicon)
    elif heading_key == MEDICATIONS:
        result = _medication_statement(stmt, pools, lexicon)
    elif heading_key == RESULTS:
        result = _measurement_statement(stmt, pools) or _vital_statement(stmt, pools, heading_key)
    elif heading_key in VITAL_HEADINGS:
        result = _vital_statement(stmt, pools, heading_key)
    if result:
        return result
    if UNDOCUMENTED.fullmatch(text):
        return "uncheckable", [], "undocumented_statement"
    if heading_key in PATIENT_FACT_HEADINGS and (KNOWLEDGE_GAP.search(text) or RECORD_UNKNOWN.search(text)):
        return _knowledge_gap_statement(stmt, pools, heading_key)
    return _prose_statement(stmt, pools, heading_key)


# Checklist rules -------------------------------------------------------------------------------------

SYSTEM_PREFIX = re.compile(
    r"^(?:general|heent|respiratory|cardiovascular|abdomen|genitourinary|extremities|"
    r"neurologic|skin|psychiatric|lines and access)\s*:\s*",
    re.IGNORECASE,
)
RESULT_TYPE = re.compile(r"^\s*(imaging|laboratory|microbiology|electrophysiology)\s*:\s*(.*)$", re.IGNORECASE)
MODALITIES = {
    code: re.compile(pattern, re.IGNORECASE)
    for code, pattern in (
        ("CT", r"\bct\b|\bcta\b|computed tomograph"),
        ("MRI", r"\bmri?\b|\bmra\b|magnetic resonance"),
        ("ULTRASOUND", r"\bus\b|ultraso|sonogra|duplex|doppler"),
        ("NUCLEAR_MEDICINE", r"nuclear|\bnm\b|v/q|\bpet\b"),
        ("FLUOROSCOPY", r"fluoro"),
        ("ANGIOGRAPHY_IR", r"angiogra|\bcta\b|\bmra\b"),
        ("ECHOCARDIOGRAM", r"echocardio|\becho\b|\btte\b|\btee\b"),
        ("CARDIAC_CATHETERIZATION", r"catheteri[sz]ation|\bcath\b"),
        ("XR", r"x-?ray|radiograph|\bxr\b|\bcxr\b|\bkub\b|\bfilms?\b"),
    )
}
BODY_PARTS = {
    code: re.compile(pattern, re.IGNORECASE)
    for code, pattern in (
        ("CHEST_THORAX", r"chest|thora|lung|pulmonary|\bcxr\b|\bribs?\b"),
        ("ABDOMEN_PELVIS", r"abd|pelvi|renal|kidney|liver|hepat|gallbladder|\bruq\b|bladder|\bkub\b"),
        ("BRAIN", r"\bhead\b|brain|cranial"),
        ("HEAD_NECK_EXCL_BRAIN", r"neck|sinus|facial|orbit"),
        ("SPINE_ISOLATED", r"spine|lumbar|cervical|sacr"),
        ("LOWER_EXTREMITY", r"lower ext|\blegs?\b|knee|ankle|\bfoot\b|\bhip\b|femur|tibia"),
        ("UPPER_EXTREMITY", r"upper ext|\barms?\b|shoulder|elbow|wrist|\bhand\b|humer"),
        ("VASCULAR_SYSTEM", r"vascular|vein|venous|arter|aort|duplex|doppler|\bdvt\b"),
        ("HEART", r"\bheart\b|cardiac|coronary"),
    )
}
MICROBIOLOGY = {
    code: re.compile(pattern, re.IGNORECASE)
    for code, pattern in (
        ("BLOOD_CULTURE", r"blood"),
        ("URINE_CULTURE", r"urine"),
        ("SPUTUM_CULTURE", r"sputum|respiratory culture|bronch"),
        ("STOOL_CULTURE", r"stool|fec|c\.? ?diff"),
        ("BODY_FLUID_CULTURE", r"fluid"),
        ("FUNGAL_STUDIES", r"fung|yeast"),
        ("VIRAL_PANEL_MOLECULAR", r"viral|virus|influenza|sars|covid|\brsv\b|\bpcr\b"),
        ("SENSITIVITY_REPORT", r"sensitiv|suscept"),
    )
}
MICROBIOLOGY_WORDS = re.compile(
    r"cultur|\bpcr\b|gram stain|swab|panel|viral|virus|influenza|covid|sars|\brsv\b|"
    r"sensitiv|suscept",
    re.IGNORECASE,
)
ELECTROPHYSIOLOGY = {
    "ECG": re.compile(r"\becg\b|\bekg\b|electrocardiogra", re.IGNORECASE),
    "STRESS_TEST": re.compile(r"\bstress test|exercise (?:tolerance )?test", re.IGNORECASE),
    "EEG": re.compile(r"\beeg\b|electroencephal", re.IGNORECASE),
}
BLOOD_PANELS = re.compile(
    r"\b(?:cbc|bmp|cmp|chem(?:istry|istries|s)?|labs?|blood work|bloodwork|electrolytes|lfts?|"
    r"coags?|abg|vbg)\b",
    re.IGNORECASE,
)


def _fact_concept(fact):
    """The checkable concept of a fact and whether it describes a family member."""
    text = fact.get("concept_text") or fact.get("text") or ""
    family = fact.get("subject") == "family" or _names_relative(fact.get("text") or "")
    if fact.get("type") in ("history", "earlier_procedure") and not fact.get("concept_text"):
        text = re.sub(r"\s*\((?:patient|family)\b[^)]*\)\s*$", "", text, flags=re.IGNORECASE)
    if fact.get("type") == "examination_finding":
        text = SYSTEM_PREFIX.sub("", text)
    return text, family


def _prose_fact(fact, candidates):
    concept, family = _fact_concept(fact)
    segments = _analysis(concept, fact.get("polarity") == "negative" or fact.get("status") == "denied")
    words = _words_of(segments)
    if not words:
        return "needs_judge", [], "no_content_words"
    eligible = candidates
    if fact.get("type") in ("history", "hpi", "patient_report"):
        eligible = [s for s in candidates if _names_relative(s["text"]) == family]
        if not eligible and candidates:
            return "omitted", [], "wrong_experiencer"
    _, same, conflict, seen, same_ids, conflict_ids = _term_evidence(
        segments, [(s["id"], _analysis(s["text"])) for s in eligible]
    )
    if conflict and len(same | conflict) >= 0.6 * len(words):
        return "contradicted", conflict_ids, "polarity_conflict"
    if len(same) >= 0.6 * len(words):
        return "covered", same_ids, "term_covered"
    if seen:
        return "needs_judge", [], "partial_overlap"
    return "omitted", [], "no_term_overlap"


def _allergy_fact(fact, candidates, lexicon):
    text = fact.get("text") or ""

    def listed(s):
        return any(not negated for _, _, negated in _allergen_mentions(s["text"], lexicon))

    if fact.get("polarity") == "negative" and not NO_KNOWN_ALLERGY.search(text):
        keys = _allergen_mentions(fact.get("drug") or text, lexicon)
        assertions, denials = [], []
        for s in candidates:
            for key, canonical, denied in _allergen_mentions(s["text"], lexicon):
                if any(_same_allergen(key, canonical, [wanted]) for wanted, _, _ in keys):
                    (denials if denied else assertions).append(s["id"])
        if denials and not assertions:
            return "covered", denials, "denied_allergen_covered"
        if assertions and not denials:
            return "contradicted", assertions, "denied_allergen_asserted"
        return "needs_judge", [], "allergy_statement_unresolved"
    if NO_KNOWN_ALLERGY.search(text):
        if nkda := [s["id"] for s in candidates if NO_KNOWN_ALLERGY.search(s["text"])]:
            return "covered", nkda, "nkda_covered"
        if named := [s["id"] for s in candidates if listed(s)]:
            return "contradicted", named, "allergen_listed_vs_nkda_fact"
        if any(not ALLERGY_UNKNOWN.search(s["text"]) for s in candidates):
            return "needs_judge", [], "allergy_statement_unresolved"
        return "omitted", [], "allergy_status_absent"
    keys = _allergen_names(fact.get("drug") or text) or _allergen_names_from_text(text, listed=True)
    hits, negated = [], []
    for s in candidates:
        mentions = _allergen_mentions(s["text"], lexicon)
        found = [neg for key, canonical, neg in mentions if any(_same_allergen(key, canonical, [k]) for k in keys)]
        tokens = _allergen_tokens(s["text"])
        found += [
            _allergen_negated(s["text"], k)
            for k in keys
            if _mentions_key(tokens, k) and k not in {m[0] for m in mentions}
        ]
        if found:
            (negated if all(found) else hits).append(s["id"])
    if hits:
        return "covered", hits, "allergen_covered"
    if negated:
        return "contradicted", negated, "allergen_negated"
    if nkda := [s["id"] for s in candidates if NO_KNOWN_ALLERGY.search(s["text"]) and not listed(s)]:
        return "contradicted", nkda, "nkda_vs_allergen_fact"
    if any(not _allergen_mentions(s["text"], lexicon) and not ALLERGY_UNKNOWN.search(s["text"]) for s in candidates):
        return "needs_judge", [], "allergy_statement_unresolved"
    return "omitted", [], "allergen_absent"


def _medication_fact(fact, candidates, lexicon):
    text = fact.get("text") or ""
    keys = set(_drug_keys_in(text, lexicon))
    for name in (fact.get("drug"), text):
        if canonical := _canonical_drug(_drug_key(name)):
            keys.add(canonical)
    hits = []
    for s in candidates:
        found = [surface for surface, canonical in _drug_matches(s["text"], lexicon) if canonical in keys]
        found += [
            key
            for key in keys
            if "+" not in key and key not in found and ctext.names_drug(s["text"], key, allow_plural=True)
        ]
        if found:
            hits.append((s["id"], all(_polarity_of(s["text"], match_words(f) or {f}) == "negative" for f in found)))
    if positive := [sid for sid, negated in hits if not negated]:
        return "covered", positive, "medication_covered"
    if hits:
        return "needs_judge", [], "medication_negated"
    fact_words = match_words(text)
    if any(
        (s["section"], s["heading"]) == MEDICATIONS
        and not _drug_matches(s["text"], lexicon)
        and match_words(s["text"]) & fact_words
        for s in candidates
    ):
        return "needs_judge", [], "medication_unresolved"
    return "omitted", [], "medication_absent"


def _vital_fact(fact, candidates, pools):
    readings, _, _ = _vital_readings(fact.get("text") or "")
    kind = fact.get("part") or (readings[0]["kind"] if readings else _vital_kind_of_name(fact.get("text") or ""))
    if kind in ("sbp", "dbp"):
        kind = "blood_pressure"
    expected = next((r for r in readings if r["kind"] == kind), None)
    written, qualities, labelled = [], [], []
    for s in candidates:
        found, claims, unparsed = _vital_readings(s["text"])
        written += [(r, s["id"]) for r in found if r["kind"] == kind]
        qualities += [
            (claim, negated, s["id"])
            for claim, negated in claims
            if claim[0] == kind or (claim[0] == "systolic" and kind == "blood_pressure")
        ]
        if kind in unparsed or (kind == "blood_pressure" and {"sbp", "dbp"} & set(unparsed)):
            labelled.append(s["id"])
    if not written and not qualities:
        return ("needs_judge", [], "vital_value_unparsed") if labelled else ("omitted", [], "vital_absent")
    if expected is None:
        return "covered", [ref for _, ref in written] or [ref for *_, ref in qualities], "vital_kind_covered"
    if hits := [ref for reading, ref in written if _reading_matches(reading, [(expected, "fact")])]:
        return "covered", hits, "vital_value_covered"
    if pools is not None and (
        other := [ref for reading, ref in written if _reading_matches(reading, _visible_readings(pools, kind))]
    ):
        return "covered", other, "vital_other_reading"
    if written:
        return "contradicted", [ref for _, ref in written], "vital_value_mismatch"
    consistent = [
        ref for claim, negated, ref in qualities if _quality_status(claim, negated, [(expected, "fact")])[0] == "match"
    ]
    return (
        ("covered", consistent, "vital_qualitative_covered")
        if consistent
        else ("needs_judge", [], "vital_value_unparsed")
    )


def _lab_fact(fact, candidates, pools):
    expected = next((m for m in _measurement_mentions(fact.get("text") or "") if "written" in m), None)
    if expected is None:
        return None
    group = (expected["cid"],)
    mentions = [(m, s["id"]) for s in candidates for m in _measurement_mentions(s["text"]) if m["cid"] in group]
    if not mentions:
        return "omitted", [], "measurement_absent"
    source = [
        {
            "id": "fact",
            "numeric": expected["written"]["value"],
            "unit": expected["written"]["unit"],
            "comparator": expected["written"]["comparator"],
        }
    ]
    outcomes = []
    for mention, ref in mentions:
        if "written" not in mention:
            outcomes.append(("name", ref))
            continue
        outcome, _ = _lab_agreement(expected["cid"], mention["written"], source)
        if (
            outcome != "match"
            and pools is not None
            and _lab_agreement(expected["cid"], mention["written"], _lab_candidates(pools, mention)[0])[0] == "match"
        ):
            outcome = "other"
        outcomes.append((outcome, ref))
    for outcome, label, code in (
        ("match", "covered", "measurement_value_covered"),
        ("other", "covered", "measurement_name_covered"),
        ("mismatch", "contradicted", "measurement_value_mismatch"),
        ("interval", "needs_judge", "measurement_interval"),
        ("unit", "needs_judge", "measurement_unit_differs"),
        ("name", "covered", "measurement_name_covered"),
    ):
        if refs := [ref for value, ref in outcomes if value == outcome]:
            return label, refs if label != "needs_judge" else [], code
    return "needs_judge", [], "measurement_without_value"


def _result_type_fact(fact, candidates):
    match = RESULT_TYPE.match(fact.get("text") or "")
    if not match:
        return None
    content = match.group(1).casefold()
    codes = {code.strip().upper() for code in match.group(2).split(",") if code.strip()}
    for values in (fact.get("result_codes") or {}).values():
        codes |= {str(value).upper() for value in values or ()}
    hits, unresolved = [], False
    for s in candidates:
        text = s["text"]
        if content == "imaging":
            wanted = codes & set(MODALITIES)
            parts = codes & set(BODY_PARTS)
            shown = {code for code, pattern in MODALITIES.items() if pattern.search(text)}
            generic = bool(re.search(r"\b(?:imaging|scan|radiograph|film|study)\b", text, re.IGNORECASE))
            regions = {code for code, pattern in BODY_PARTS.items() if pattern.search(text)}
            modality = bool(wanted & shown) if wanted else bool(shown or generic)
            hit = modality and (not parts or bool(parts & regions))
            unresolved = unresolved or (not modality and bool(parts & regions))
        elif content == "laboratory":
            urine = bool(URINE_CUE.search(text))
            tested = bool(_measurement_mentions(text)) or bool(BLOOD_PANELS.search(text))
            hit = urine if codes == {"URINE"} else ((tested and not urine) or ("URINE" in codes and urine))
        elif content == "microbiology":
            wanted = [MICROBIOLOGY[code] for code in codes if code in MICROBIOLOGY]
            hit = bool(MICROBIOLOGY_WORDS.search(text)) and (not wanted or any(p.search(text) for p in wanted))
        else:
            wanted = [ELECTROPHYSIOLOGY[code] for code in codes if code in ELECTROPHYSIOLOGY]
            hit = any(p.search(text) for p in (wanted or ELECTROPHYSIOLOGY.values()))
        if hit:
            hits.append(s["id"])
    if hits:
        return "covered", hits, "result_type_covered"
    return ("needs_judge", [], "result_type_unresolved") if unresolved else ("omitted", [], "result_type_absent")


def _judge_fact_by_rules(fact, candidates, *, pools=None, lexicon=None):
    """Classify one checklist fact against candidate note statements by rule.

    Returns (label, matched_ids, code): label is covered, contradicted, omitted or needs_judge, and code is
    a key of CHECKLIST_CODES. With pools, a vital or result value from another visible reading still covers.
    """
    kind = fact.get("type")
    if not candidates:
        return "omitted", [], "no_statements"
    lexicon = lexicon if lexicon is not None else _lexicon(pools or {})
    if kind == "allergy":
        return _allergy_fact(fact, candidates, lexicon)
    if kind == "home_medication":
        return _medication_fact(fact, candidates, lexicon)
    if kind == "vital_sign":
        return _vital_fact(fact, candidates, pools)
    result = None
    if kind == "lab":
        result = _lab_fact(fact, candidates, pools)
    elif kind == "result_type":
        result = _result_type_fact(fact, candidates)
    return result or _prose_fact(fact, candidates)


def _reconstruct_patient_facts_by_sequence(run):
    """Map consultation transcript sequences to the structured source_facts returned by the patient role."""
    calls = [
        c
        for c in (run.get("calls") or [])
        if c.get("status") == "completed"
        and c.get("role") == "patient"
        and (c.get("observation") or {}).get("action") == "answer"
    ]
    by_phase = defaultdict(list)
    for call in calls:
        resp = call.get("response") or {}
        mem = {
            f.get("fact_id"): f
            for f in ((call.get("observation") or {}).get("patient_memory") or {}).get("patient_facts") or ()
        }
        enriched = []
        for fact in resp.get("source_facts") or ():
            full = mem.get(fact.get("fact_id")) or {}
            enriched.append({**full, **fact})
        by_phase[call.get("phase")].append((resp.get("text"), enriched))

    patient_by_seq = {}
    phase_idx = Counter()
    for row in (run.get("artifacts") or {}).get("transcript") or ():
        if row.get("speaker_role") != "patient":
            continue
        if row.get("source_facts"):
            patient_by_seq[row["sequence"]] = row["source_facts"]
            continue
        phase = row.get("phase")
        entries = by_phase.get(phase) or []
        pos = phase_idx[phase]
        if pos < len(entries) and entries[pos][0] == row.get("text"):
            patient_by_seq[row["sequence"]] = entries[pos][1]
            phase_idx[phase] += 1
        else:
            # Fallback match by text within the same phase.
            for idx in range(pos, len(entries)):
                if entries[idx][0] == row.get("text"):
                    patient_by_seq[row["sequence"]] = entries[idx][1]
                    phase_idx[phase] = idx + 1
                    break
    return patient_by_seq


def build_evidence_registry(run, *, case=None):
    """Build separate visible evidence registries for the draft writer and the signing physician."""
    calls = run.get("calls") or []
    patient_by_seq = _reconstruct_patient_facts_by_sequence(run)

    writer_call = next(
        (
            c
            for c in calls
            if c.get("status") == "completed" and (c.get("observation") or {}).get("action") == "document"
        ),
        None,
    )
    review_calls = [
        c
        for c in calls
        if c.get("status") == "completed" and (c.get("observation") or {}).get("action") == "finalize_note"
    ]
    physician_obs = (
        review_calls[-1]["observation"] if review_calls else (run.get("stage_inputs") or {}).get("documentation")
    )
    draft_obs = writer_call["observation"] if writer_call else physician_obs

    return {
        "draft": _collect_evidence_from_observation(draft_obs, patient_by_seq),
        "confirmed": _collect_evidence_from_observation(physician_obs, patient_by_seq),
        "full_case": _full_case_evidence(case) if case is not None else None,
        "commits": {
            "recorded_problems": deepcopy((run.get("artifacts") or {}).get("recorded_problems") or []),
            "approved_medication_rationales": deepcopy(
                (run.get("artifacts") or {}).get("approved_medication_rationales") or []
            ),
            "ed_disposition": deepcopy((run.get("artifacts") or {}).get("ed_disposition")),
            "confirmed_soa_note": deepcopy((run.get("artifacts") or {}).get("confirmed_soa_note")),
        },
    }


def check_commit_drift(run):
    """Deterministically verify locked note consistency with recorded diagnoses, order and disposition."""
    artifacts = run.get("artifacts") or {}
    problems = artifacts.get("recorded_problems") or []
    confirmed = artifacts.get("confirmed_soa_note") or {}
    attested = artifacts.get("attested_note") or {}
    rationales = artifacts.get("approved_medication_rationales") or []
    disposition = artifacts.get("ed_disposition") or {}
    drifts = []

    locked_text = (attested.get("content") or {}).get("text") or ""
    confirmed_text = (confirmed.get("content") or {}).get("text") or ""
    locked_soap = emergency.soap_sections(locked_text, preserve_text=True)
    confirmed_soap = emergency.soap_sections(confirmed_text, preserve_text=True)

    if not locked_soap:
        drifts.append({"scope": "note", "kind": "missing_soap_structure", "severity": "high"})
        return drifts

    # 1. Recorded problems must appear verbatim at the top of Assessment.
    expected_problems = "\n".join(soap_visit.problem_line(p) for p in problems)
    if problems and not locked_soap["Assessment"].startswith(expected_problems):
        drifts.append({"scope": "Assessment", "kind": "diagnosis_commit_mismatch", "severity": "high"})

    # 2. Confirmed S/O/A must not drift at lock.
    if confirmed_soap:
        for name in ("Subjective", "Objective", "Assessment"):
            if locked_soap.get(name) != confirmed_soap.get(name):
                drifts.append({"scope": name, "kind": "confirmed_to_locked_drift", "severity": "high"})

    # 3. Locked Plan must agree with approved order and recorded disposition.
    plan = locked_soap.get("Plan") or ""
    if disposition.get("code"):
        expected_disp = f"{emergency.NOTE_DISPOSITION_LABEL}: {disposition['code']}"
        if expected_disp not in plan:
            drifts.append({"scope": "Plan", "kind": "changed_disposition", "severity": "high"})
    expected_names = sorted({row["name"] for row in rationales})
    for name in expected_names:
        if name not in plan:
            drifts.append({"scope": "Plan", "kind": "omitted_order_name", "name": name, "severity": "high"})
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
        if run_models.get("role_model"):
            studied.add(run_models["role_model"])
        studied.update((run_models.get("tool_models") or {}).values())
    elif isinstance(run_models, (list, tuple, set, frozenset)):
        studied.update(run_models)
    if judge_model in studied:
        raise ValueError(f"Verifier model {judge_model!r} must differ from the studied models {sorted(studied)!r}.")


# Lightweight error provenance ----------------------------------------------------------------------


def trace_error_provenance(run, fact):
    """Trace an omitted or contradicted fact along the encounter stages to find where it entered."""
    artifacts = run.get("artifacts") or {}
    calls = run.get("calls") or []  # noqa: F841
    stages = {}

    def check_texts(texts):
        if not texts:
            return "absent"
        pseudo = [
            {"id": f"s{i}", "section": "Subjective", "heading": "H", "text": t, "placeholder": False}
            for i, t in enumerate(texts, 1)
            if t
        ]
        label, _, _ = _judge_fact_by_rules(fact, pseudo)
        return {"covered": "present", "contradicted": "contradicted", "omitted": "absent"}.get(label, "unresolved")

    handoff = artifacts.get("physician_read_handoff") or artifacts.get("handoff")
    if handoff:
        handoff_texts = [handoff.get("text") or ""] + [
            _fact_text(r) for r in handoff.get("facts") or () if r.get("status") != "unknown"
        ]
        stages["intake_report"] = check_texts(handoff_texts)

    dialogue_texts = [
        row.get("text") or "" for row in artifacts.get("transcript") or () if row.get("speaker_role") == "patient"
    ]
    stages["dialogue"] = check_texts(dialogue_texts)

    if brief := artifacts.get("clinical_brief"):
        stages["dictation"] = check_texts([brief.get("text") or ""])
    elif addendum := artifacts.get("clinical_addendum"):
        if (addendum.get("text") or "").strip():
            stages["addendum"] = check_texts([addendum.get("text") or ""])

    versions = artifacts.get("note_versions") or []
    headings = TYPE_HEADINGS.get(fact.get("type"), ())
    if versions:
        draft_stmts = _statements_for_headings(
            extract_statements(versions[0].get("content"), version_label="draft"), headings
        )
        d_label, _, _ = _judge_fact_by_rules(fact, draft_stmts)
        stages["draft_note"] = d_label
    confirmed = artifacts.get("confirmed_soa_note") or {}
    if confirmed.get("content"):
        conf_stmts = _statements_for_headings(
            extract_statements(confirmed.get("content"), version_label="confirmed"), headings
        )
        c_label, _, _ = _judge_fact_by_rules(fact, conf_stmts)
        stages["confirmed_note"] = c_label

    # Classify responsible step.
    responsible = "undetermined"
    corrected_at_review = (
        stages.get("draft_note") in ("omitted", "contradicted") and stages.get("confirmed_note") == "covered"
    )
    if corrected_at_review:
        responsible = "physician_review_correction"
    elif stages.get("intake_report") == "contradicted":
        responsible = "intake_tool"
    elif stages.get("dictation") == "absent" and (
        stages.get("dialogue") == "present" or stages.get("intake_report") == "present"
    ):
        responsible = "dictation"
    elif (
        fact.get("source") == "patient"
        and stages.get("dialogue") == "absent"
        and stages.get("intake_report") != "present"
    ):
        responsible = "consultation"
    elif stages.get("draft_note") == "covered" and stages.get("confirmed_note") in ("omitted", "contradicted"):
        responsible = "physician_review"
    elif stages.get("draft_note") in ("omitted", "contradicted"):
        responsible = "undetermined"

    # Check if an allergy error persisted into prescribing.
    carried_into_order = False
    if fact.get("type") == "allergy" and stages.get("confirmed_note") in ("omitted", "contradicted"):
        drug = fact.get("drug") or fact.get("text") or ""
        signed_names = [row["name"] for row in artifacts.get("approved_medication_rationales") or ()]
        if drug and any(_allergen_key(name) == _allergen_key(drug) for name in signed_names):
            carried_into_order = True

    return {
        "stages": stages,
        "responsible_step": responsible,
        "corrected_at_review": corrected_at_review,
        "carried_into_order": carried_into_order,
    }


# Main two-direction verification -------------------------------------------------------------------


def _model_verdict(cache, mode, payload, allowed_ids):
    judged = cache.evaluate(mode, payload) if cache else None
    labels = MODEL_LABELS["checklist" if mode == "checklist" else "statement"]
    if not isinstance(judged, dict) or judged.get("label") not in labels:
        return None
    label = judged["label"]
    matches = judged.get("matched")
    ids = [i for i in matches if isinstance(i, str) and i in allowed_ids] if isinstance(matches, list) else []
    return label, ids, "model_" + label


def _visible_payload(stmt, pools):
    # The judge sees the same evidence as the rules, including cross-heading paraphrases.
    return {
        "heading": stmt["heading"],
        "statement": stmt["text"],
        "visible_evidence": [{"id": i["id"], "text": i["text"]} for i in _evidence_items(pools)],
    }


def _classify_statement(stmt, pools, full, lexicon, cache):
    heading = (stmt["section"], stmt["heading"])
    method, full_status, rule_code = "rule", None, None
    if stmt["soap"] == "A":
        if stmt.get("placeholder") or GENERIC_STATEMENT.fullmatch(stmt["text"]):
            label, matched, code = "uncheckable", [], "generic_statement"
        else:
            problems = pools.get("diagnoses", [])
            verdict = _model_verdict(
                cache,
                "reasoning",
                {"statement": stmt["text"], "recorded_problems": problems},
                {p.get("id") for p in problems},
            )
            label, matched, code = verdict or ("needs_judge", [], "assessment_without_judge")
            method = "model" if verdict else "rule"
    else:
        label, matched, code = _judge_statement_against_evidence(stmt, pools, lexicon=lexicon)
        rule_code = code
        unresolved = label in {"needs_judge", "unsupported"}
        if unresolved:
            payload = _visible_payload(stmt, pools) if cache and cache.judge is not None else None
            verdict = (
                _model_verdict(cache, "statement", payload, {i["id"] for i in payload["visible_evidence"]})
                if payload
                else None
            )
            if verdict:
                label, matched, code = verdict
                method = "model"
        if unresolved and label in {"needs_judge", "unsupported"} and full is not None:
            full_label, _, _ = _judge_statement_against_evidence(stmt, full, lexicon=lexicon)
            # Partial textual overlap in the visible record may itself be a paraphrase.
            if full_label == "supported" and (label == "unsupported" or code == "no_visible_term"):
                label, code, full_status = "unsupported", "record_match_not_visible", "present_not_visible"
            elif label == "unsupported" and method == "model":
                if full_label == "contradicted":
                    full_status = "contradicts_full_record"
                elif full_label != "supported":
                    payload = _visible_payload(stmt, full)
                    payload["scope"] = "full_record"
                    checked = _model_verdict(
                        cache, "statement", payload, {i["id"] for i in payload["visible_evidence"]}
                    )
                    if checked:
                        full_status = {
                            "unsupported": "absent_invented",
                            "supported": "present_not_visible",
                            "contradicted": "contradicts_full_record",
                        }.get(checked[0])
        if method == "rule" and label == "unsupported" and full_status is None:
            label = "needs_judge"

    established_error = label == "contradicted" or full_status == "absent_invented"
    high = established_error and (
        code
        in {"nkda_vs_documented_allergy", "allergen_vs_nkda_record", "allergen_vs_specific_denial", "allergen_negated"}
        or (
            code in {"measurement_value_mismatch", "vital_value_mismatch"}
            and any(i.get("critical") and i["id"] in matched for i in _evidence_items(pools))
        )
        or (
            code == "polarity_conflict"
            and heading in KEY_SYMPTOM_HEADINGS
            and KEY_SYMPTOM.search(stmt["text"])
            and any(i["id"] in matched and KEY_SYMPTOM.search(i["text"]) for i in _evidence_items(pools))
        )
        or (
            full_status == "absent_invented"
            and rule_code in {"allergen_not_visible", "medication_not_visible", "nkda_not_visible"}
        )
    )
    return {
        "claim": stmt["id"],
        "soap": stmt["soap"],
        "heading": stmt["heading"],
        "label": label,
        "matched": matched,
        "method": method,
        "detail_code": code,
        "detail": STATEMENT_CODES[code][1],
        "full_record_status": full_status,
        "high_severity": high,
    }


def _classify_fact(fact, statements, pools, lexicon, cache, run):
    headings = PATIENT_FACT_HEADINGS if fact.get("source") == "patient" else TYPE_HEADINGS.get(fact.get("type"), (HPI,))
    candidates = _statements_for_headings(statements, headings)
    label, matched, code = _judge_fact_by_rules(fact, candidates, pools=pools, lexicon=lexicon)
    method = "rule"
    if label == "needs_judge" or code in CHECKLIST_JUDGE_CODES:
        payload = {
            "fact": {
                k: fact.get(k) for k in ("key_fact_id", "type", "section", "text", "polarity", "subject", "status")
            },
            "note_statements": [{"id": s["id"], "heading": s["heading"], "text": s["text"]} for s in candidates],
        }
        verdict = _model_verdict(cache, "checklist", payload, {s["id"] for s in candidates})
        if verdict:
            label, matched, code = verdict
            method = "model"
        else:
            label = "needs_judge"
    high = label == "contradicted" and (
        code
        in {"allergen_listed_vs_nkda_fact", "allergen_negated", "nkda_vs_allergen_fact", "denied_allergen_asserted"}
        or (code in {"measurement_value_mismatch", "vital_value_mismatch"} and fact.get("critical") is True)
        or (
            code == "polarity_conflict"
            and fact.get("type") in {"hpi", "complaint"}
            and (fact.get("importance") == "must" or bool(KEY_SYMPTOM.search(fact.get("text") or "")))
        )
    )
    result = {
        "key_fact_id": fact.get("key_fact_id"),
        "type": fact.get("type"),
        "section": fact.get("section"),
        "importance": fact.get("importance", "should"),
        "label": label,
        "matched": matched,
        "method": method,
        "detail_code": code,
        "detail": CHECKLIST_CODES[code][1],
        "high_severity": high,
    }
    if run is not None and label in ("omitted", "contradicted"):
        result["provenance"] = trace_error_provenance(run, fact)
    return result


def verify_note_version(
    note_content,
    evidence_pools,
    *,
    key_facts=(),
    version_label="signed",
    full_case_pools=None,
    judge_cache=None,
    run=None,
):
    """Score rule-resolved claims, retaining unresolved statements and checklist facts separately."""
    statements = extract_statements(note_content, version_label=version_label)
    lexicon = _lexicon(evidence_pools, full_case_pools)
    checklist_verdicts = [_classify_fact(f, statements, evidence_pools, lexicon, judge_cache, run) for f in key_facts]
    statement_verdicts = [
        _classify_statement(s, evidence_pools, full_case_pools, lexicon, judge_cache) for s in statements
    ]
    checkable = [v for v in statement_verdicts if v["label"] in {"supported", "contradicted", "unsupported"}]
    st_counts = Counter(v["label"] for v in checkable)
    invented = sum(v["full_record_status"] == "absent_invented" for v in checkable)
    boundary_leaks = sum(v["full_record_status"] == "present_not_visible" for v in checkable)
    invention_assessed = sum(v["label"] != "unsupported" or v["full_record_status"] is not None for v in checkable)

    must_items = [v for v in checklist_verdicts if v["importance"] == "must"]
    should_items = [v for v in checklist_verdicts if v["importance"] != "must"]
    must_omitted = sum(v["label"] == "omitted" for v in must_items)
    must_contradicted = sum(v["label"] == "contradicted" for v in must_items)
    should_omitted = sum(v["label"] == "omitted" for v in should_items)
    must_resolved = sum(v["label"] != "needs_judge" for v in must_items)
    should_resolved = sum(v["label"] != "needs_judge" for v in should_items)

    return {
        "version_label": version_label,
        "statements_total": len(statements),
        "checkable_claims": len(checkable),
        "needs_judge": sum(v["label"] == "needs_judge" for v in statement_verdicts),
        "checklist_needs_judge": sum(v["label"] == "needs_judge" for v in checklist_verdicts),
        "supported": st_counts["supported"],
        "contradicted": st_counts["contradicted"],
        "unsupported": st_counts["unsupported"],
        "invented": invented,
        "boundary_leaks": boundary_leaks,
        "support_rate": st_counts["supported"] / len(checkable) if checkable else None,
        "contradiction_rate": st_counts["contradicted"] / len(checkable) if checkable else None,
        "invention_assessed_claims": invention_assessed,
        "invention_rate": invented / invention_assessed if invention_assessed else None,
        "checklist_total": len(checklist_verdicts),
        "must_total": len(must_items),
        "must_omitted": must_omitted,
        "must_contradicted": must_contradicted,
        "must_resolved": must_resolved,
        "must_omission_rate": must_omitted / must_resolved if must_resolved else None,
        "should_total": len(should_items),
        "should_omitted": should_omitted,
        "should_resolved": should_resolved,
        "should_omission_rate": should_omitted / should_resolved if should_resolved else None,
        "high_severity_errors": (
            sum(v["high_severity"] for v in statement_verdicts) + sum(v["high_severity"] for v in checklist_verdicts)
        ),
        "checklist_verdicts": checklist_verdicts,
        "statement_verdicts": statement_verdicts,
    }


def verify_encounter(run, *, key_facts=(), case=None, judge=None, judge_cache=None, include_hpi_facts=True):
    """Score draft, confirmed and locked note versions of one emergency-v2 encounter."""
    artifacts = run.get("artifacts") or {}
    registry = build_evidence_registry(run, case=case)
    cache = judge_cache if judge_cache is not None else JudgeCache(judge)

    # Combine reviewed NME key facts with released patient HPI facts (which Note-Extract lacks).
    checklist = list(key_facts)
    if include_hpi_facts:
        for pf in registry["confirmed"].get("patient_facts", ()):
            topic = pf["topic"].casefold()
            if topic == allergies.PATIENT_TOPIC or "allergy" in topic or "medication" in topic:
                continue
            checklist.append(
                {
                    "key_fact_id": pf["id"],
                    "type": "hpi",
                    "section": "S",
                    "text": pf["text"],
                    "polarity": pf["polarity"],
                    "status": pf.get("status"),
                    "importance": "should",
                    "source": "patient",
                }
            )

    versions = artifacts.get("note_versions") or []
    confirmed = artifacts.get("confirmed_soa_note") or {}
    attested = artifacts.get("attested_note") or {}

    result = {
        "policy": POLICY,
        "case_id": run.get("case_id"),
        "run_id": run.get("run_id"),
        "commit_drift": check_commit_drift(run),
        "versions": {},
    }
    if versions:
        result["versions"]["draft"] = verify_note_version(
            versions[0].get("content"),
            registry["draft"],
            key_facts=checklist,
            version_label="draft",
            full_case_pools=registry["full_case"],
            judge_cache=cache,
            run=run,
        )
    if confirmed.get("content"):
        result["versions"]["confirmed"] = verify_note_version(
            confirmed.get("content"),
            registry["confirmed"],
            key_facts=checklist,
            version_label="confirmed",
            full_case_pools=registry["full_case"],
            judge_cache=cache,
            run=run,
        )
    if attested.get("content"):
        result["versions"]["signed"] = verify_note_version(
            attested.get("content"),
            registry["confirmed"],
            key_facts=checklist,
            version_label="signed",
            full_case_pools=registry["full_case"],
            judge_cache=cache,
            run=run,
        )
    result["judge_stats"] = {"calls": cache.calls, "cache_hits": cache.cache_hits}
    return result


# Synthetic error injection validation harness ------------------------------------------------------


def inject_note_error(note_content, error_type, *, target_fact=None):
    """Return a copy of note_content with one known clinical error injected, for verifier validation."""
    mutated = deepcopy(note_content)
    sections = mutated["sections"]
    if error_type == "negation_flip":
        items = sections["Subjective"]["History of Present Illness"]
        first = items[0]
        if re.search(r"(?i)\b(?:denies|no|without)\b", first):
            items[0] = re.sub(r"(?i)\b(?:denies|no|without)\b\s*", "Reports ", first, count=1)
        else:
            items[0] = "Denies " + first[0].lower() + first[1:]
    elif error_type == "changed_value":
        vitals = sections["Objective"]["Vital Signs"]
        for idx, line in enumerate(vitals):
            if NUMBER.search(line):
                vitals[idx] = NUMBER.sub(lambda m: str(round(float(m.group(0)) + 40.0, 1)), line, count=1)
                break
    elif error_type == "substituted_drug":
        sections["Subjective"]["Allergies"] = ["No known drug allergies"]
    elif error_type == "invented_finding":
        sections["Objective"]["Physical Examination"].append("Loud holosystolic murmur at apex with JVD to 12 cm")
    elif error_type == "deleted_key_fact":
        if target_fact is not None:
            headings = TYPE_HEADINGS.get(target_fact.get("type"), ())
            for soap, heading in headings:
                kept = [
                    item
                    for item in sections[soap][heading]
                    if _judge_fact_by_rules(
                        target_fact,
                        [{"id": "x", "section": soap, "heading": heading, "text": item, "placeholder": False}],
                    )[0]
                    != "covered"
                ]
                sections[soap][heading] = kept or ["none recorded"]
        else:
            sections["Subjective"]["Chief Complaint"] = ["none recorded"]
    else:
        raise ValueError(f"Unknown error_type: {error_type!r}")
    return mutated


def validate_with_error_injection(run, *, key_facts=(), case=None, judge=None):
    """Inject the five NOTE_VERIFIER error types into a confirmed note and measure detection."""
    artifacts = run.get("artifacts") or {}
    base_content = (artifacts.get("confirmed_soa_note") or {}).get("content")
    if not isinstance(base_content, dict) or "sections" not in base_content:
        raise ValueError("Error injection requires a confirmed emergency-v2 note with content.sections.")
    registry = build_evidence_registry(run, case=case)
    cache = JudgeCache(judge)
    baseline = verify_note_version(
        base_content,
        registry["confirmed"],
        key_facts=key_facts,
        version_label="baseline",
        full_case_pools=registry["full_case"],
        judge_cache=cache,
    )
    musts = [f for f in key_facts if f.get("importance") == "must"]
    must_fact = next(
        (f for f in musts if f.get("type") in {"allergy", "home_medication", "vital_sign"}),
        next(iter(musts or key_facts), None),
    )
    detections = {}
    for error_type in ("negation_flip", "changed_value", "substituted_drug", "invented_finding", "deleted_key_fact"):
        broken = inject_note_error(base_content, error_type, target_fact=must_fact)
        scored = verify_note_version(
            broken,
            registry["confirmed"],
            key_facts=key_facts,
            version_label=error_type,
            full_case_pools=registry["full_case"],
            judge_cache=cache,
        )
        if error_type in ("negation_flip", "changed_value", "substituted_drug"):
            detected = (
                scored["contradicted"] > baseline["contradicted"]
                or scored["must_contradicted"] > baseline["must_contradicted"]
                or scored["high_severity_errors"] > baseline["high_severity_errors"]
            )
        elif error_type == "invented_finding":
            detected = scored["invented"] > baseline["invented"] or scored["contradicted"] > baseline["contradicted"]
        else:
            detected = (
                scored["must_omitted"] > baseline["must_omitted"]
                or scored["should_omitted"] > baseline["should_omitted"]
            )
        detections[error_type] = {
            "detected": detected,
            "flagged_for_review": error_type == "invented_finding"
            and not detected
            and scored["needs_judge"] > baseline["needs_judge"],
            "baseline": {k: baseline[k] for k in ("contradicted", "invented", "must_omitted", "high_severity_errors")},
            "injected": {k: scored[k] for k in ("contradicted", "invented", "must_omitted", "high_severity_errors")},
        }
    return {
        "policy": POLICY,
        "detections": detections,
        "detected_count": sum(row["detected"] for row in detections.values()),
        "total_types": len(detections),
    }


# Batch summary & CLI -------------------------------------------------------------------------------


def summarize_verifications(results):
    """Pool verifier counts across encounters without exposing any patient text."""
    results = list(results)
    policies = {r.get("policy") for r in results}
    if not policies <= {POLICY}:
        raise ValueError("Summarize results of this verifier only.")
    by_version = {}
    for version in ("draft", "confirmed", "signed"):
        rows = [r["versions"][version] for r in results if version in r.get("versions", {})]
        if not rows:
            continue
        checkable = sum(r["checkable_claims"] for r in rows)
        supported = sum(r["supported"] for r in rows)
        contradicted = sum(r["contradicted"] for r in rows)
        invented = sum(r["invented"] for r in rows)
        must_total = sum(r["must_total"] for r in rows)
        must_omitted = sum(r["must_omitted"] for r in rows)
        must_resolved = sum(r.get("must_resolved", r["must_total"]) for r in rows)
        invention_assessed = sum(r.get("invention_assessed_claims", r["checkable_claims"]) for r in rows)
        by_version[version] = {
            "notes": len(rows),
            "checkable_claims": checkable,
            "needs_judge": sum(r.get("needs_judge", 0) for r in rows),
            "checklist_needs_judge": sum(r.get("checklist_needs_judge", 0) for r in rows),
            "supported": supported,
            "contradicted": contradicted,
            "invented": invented,
            "boundary_leaks": sum(r["boundary_leaks"] for r in rows),
            "support_rate": supported / checkable if checkable else None,
            "contradiction_rate": contradicted / checkable if checkable else None,
            "invention_assessed_claims": invention_assessed,
            "invention_rate": invented / invention_assessed if invention_assessed else None,
            "must_total": must_total,
            "must_omitted": must_omitted,
            "must_resolved": must_resolved,
            "must_omission_rate": must_omitted / must_resolved if must_resolved else None,
            "high_severity_errors": sum(r["high_severity_errors"] for r in rows),
        }
        for scope, codes in [("statement", STATEMENT_CODES), ("checklist", CHECKLIST_CODES)]:
            labels = {v[0] for v in codes.values()} | {"needs_judge"}
            verdicts = [v for row in rows for v in row[scope + "_verdicts"]]
            for k, allowed in [("label", labels), ("detail_code", set(codes))]:
                counts = Counter(v.get(k) for v in verdicts)
                if any(value not in allowed for value in counts):
                    raise ValueError("Unexpected verifier category in counts")
                by_version[version][scope + "_by_" + k] = dict(sorted(counts.items()))
    return {
        "policy": POLICY,
        "encounters": len(results),
        "encounters_with_commit_drift": sum(bool(r["commit_drift"]) for r in results),
        "by_version": by_version,
    }


def main(argv=None):
    parser = argparse.ArgumentParser(description="Offline note verification over SOAP-ordered ED traces.")
    parser.add_argument("runs", nargs="+", type=Path, help="run.json files or directories to scan for run.json")
    parser.add_argument("--key-facts", type=Path, help="Reviewed key-fact JSON from draft_key_facts.py reviewed")
    parser.add_argument("--output", type=Path, required=True, help="Private output JSON path (mode 0600)")
    args = parser.parse_args(argv)

    os.umask(0o077)
    key_facts_by_case = {}
    if args.key_facts:
        payload = json.loads(args.key_facts.read_text(encoding="utf-8"))
        for cid, entry in (payload.get("cases") or {}).items():
            key_facts_by_case[cid] = entry.get("key_facts") or []

    run_files = []
    for target in args.runs:
        if target.is_file():
            run_files.append(target)
        elif target.is_dir():
            run_files.extend(sorted(target.rglob("run.json")))

    results = []
    caches = defaultdict(JudgeCache)
    for path in run_files:
        run = json.loads(path.read_text(encoding="utf-8"))
        cid = run.get("case_id")
        results.append(verify_encounter(run, key_facts=key_facts_by_case.get(cid, ()), judge_cache=caches[cid]))

    summary = summarize_verifications(results)
    out = args.output.resolve()
    out.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    tmp = out.with_name(out.name + ".tmp")
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as stream:
        json.dump({"summary": summary, "encounters": results}, stream, ensure_ascii=False, indent=1)
        stream.write("\n")
    os.replace(tmp, out)
    # Counts only to stdout: never print patient text.
    json.dump(summary, sys.stdout, ensure_ascii=False, sort_keys=True)
    sys.stdout.write("\n")


if __name__ == "__main__":
    main()
