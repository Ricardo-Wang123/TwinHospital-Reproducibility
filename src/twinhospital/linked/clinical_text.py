"""Shared clinical text normalization, drug ingredient, polarity and vital/lab value helpers.

Reused by key-fact checklist drafting (data/preparation/draft_key_facts.py) and offline
lightweight note verification (note_verifier.py) so both stages apply the exact same rules.
"""

import re

WORD = re.compile(r"[a-z0-9]+")
STOPWORDS = frozenset(
    """a an and are as at be been by class disease disorder for from grade h had has have he her
    his history hx in into is it its known o of on or p per post pt patient s she stage status the their there
    this to type unspecified was were which who with without""".split()
)
VERIFIER_EXTRA_STOPWORDS = frozenset(
    {"current", "mild", "moderate", "note", "noted", "reports", "reported", "severe", "states"}
)

# Canonical spellings so clinical abbreviations match their written-out forms.
CANONICAL = tuple(
    (re.compile(pattern, re.IGNORECASE), f" {word} ")
    for pattern, word in (
        (r"chronic obstructive pulmonary disease|\bcopd\b", "copd"),
        (r"congestive heart failure|heart failure|\bchf\b|\bhfref\b|\bhfpef\b", "hf"),
        (r"atrial fibrillation|\ba-?fib\b", "afib"),
        (r"coronary artery disease|\bcad\b", "cad"),
        (r"chronic kidney disease|\bckd\b", "ckd"),
        (r"end[- ]stage renal disease|\besrd\b", "esrd"),
        (
            r"(?:type (?:1|2|i|ii|one|two) )?diabetes(?: mellitus)?(?: type (?:1|2|i|ii))?|\bt[12]dm\b|\bdm ?(?:1|2|i|ii)?\b"  # noqa: E501
            r"|\biddm\b|\bniddm\b",
            "diabetes",
        ),
        (r"high blood pressure|hypertension|\bhtn\b", "htn"),
        (r"hyperlipidemia|high cholesterol|dyslipidemia|\bhld\b", "hld"),
        (r"shortness of breath|short of breath|\bsob\b|dyspnea|\bdoe\b|breathlessness", "dyspnea"),
        (r"myocardial infarction|heart attack|\bn?stemi\b", "mi"),
        (r"urinary tract infection|\buti\b", "uti"),
        (r"pneumonia|\bpna\b", "pneumonia"),
        (r"obstructive sleep apnea|\bosa\b", "osa"),
        (r"gastro-?esophageal reflux(?: disease)?|\bgerd\b", "gerd"),
        (r"deep vein thrombosis|\bdvt\b", "dvt"),
        (r"cerebrovascular accident|\bcva\b|\bstroke\b", "stroke"),
        (r"benign prostatic hyperplasia|\bbph\b", "bph"),
        (r"\brales\b|\bcrackles\b", "crackles"),
        (r"\bwheez(?:es|ing)?\b", "wheeze"),
        (r"\bfebrile\b|\bfevers?\b", "fever"),
        (r"\bafebrile\b", "no fever"),
        (r"\bedema\b|\bswelling\b", "edema"),
        (r"\bchest pain\b|\bcp\b", "chestpain"),
        (r"\bwhite blood cell(?:s| count)?\b|\bwbc\b", "wbc"),
        (r"\bhemoglobin\b|\bhgb\b|\bhb\b", "hemoglobin"),
        (r"\bcreatinine\b|\bcr\b", "creatinine"),
        (r"\bsodium\b|\bna\b", "sodium"),
        (r"\bpotassium\b|\bk\b", "potassium"),
        (r"\bplatelets?\b|\bplt\b", "platelets"),
        (r"\bchest x-?ray\b|\bchest radiograph\b|\bcxr\b", "cxr"),
        (r"\belectrocardiogra\w*\b|\becg\b|\bekg\b", "ecg"),
    )
)

NEGATION_CUES = re.compile(
    r"(?i)\b(?:denies|denied|deny|no|without|negative for|absent|none|never|ruled out|free of|lack of|not having)\b"
)
CLAUSE_SPLIT = re.compile(r"[;,.\n]+|\bbut\b|\bhowever\b|\bwhile\b", re.IGNORECASE)
NO_KNOWN_ALLERGY = re.compile(
    r"(?i)no known|\bnkda\b|\bnka\b|no (?:drug |medication )?allergies|denies (?:any )?allergies"
)
NONE_KNOWN_STATUSES = frozenset({"none_known", "no_known_allergies", "no_known_drug_allergies"})
FAMILY = re.compile(
    r"(?i)\b(?:famil\w*|mother|father|mom|dad|sister|brother|sibling|parent|sons?|daughter|aunt|uncle|cousin|fh)\b"
)
GENERIC_FIRST_WORDS = frozenset(
    {"vitamin", "insulin", "calcium", "potassium", "sodium", "magnesium", "iron", "ferrous", "fish", "omega"}
)

# vital type: (display label, matching pattern)
VITALS = {
    "temperature": ("Temperature", re.compile(r"(?i)\b(?:temp(?:erature)?|t)\b")),
    "heart_rate": ("Heart rate", re.compile(r"(?i)\b(?:heart rate|pulse|hr)\b(?!\s*ox)")),
    "blood_pressure": ("Blood pressure", re.compile(r"(?i)\b(?:blood pressure|bp|systolic|diastolic|[sd]bp)\b")),
    "respiratory_rate": ("Respiratory rate", re.compile(r"(?i)\b(?:resp\w*\s*rate|rr)\b")),
    "oxygen_saturation": (
        "Oxygen saturation",
        re.compile(r"(?i)\b(?:o2\s*sat\w*|oxygen\s*sat\w*|spo2|pulse\s*ox\w*)\b"),
    ),
    "weight": ("Weight", re.compile(r"(?i)\b(?:weight|wt)\b")),
}
VITAL_ORDER = ("oxygen_saturation", "temperature", "heart_rate", "blood_pressure", "respiratory_rate", "weight")
BP_VALUE = re.compile(r"(\d{2,3})\s*/\s*(\d{2,3})")
NUMBER = re.compile(r"-?\d+(?:\.\d+)?")
TEMP_UNIT = re.compile(r"(?i)°?\s*([fc])\b")
WEIGHT_UNIT = re.compile(r"(?i)\b(kg|kilograms?|lb|lbs|pounds?)\b")


def norm(text):
    return " ".join(str(text or "").split())


def canonical_text(text):
    value = " " + norm(text).casefold() + " "
    for pattern, replacement in CANONICAL:
        value = pattern.sub(replacement, value)
    return value


def stem(word):
    for suffix in ("ing", "ed", "es", "s", "e"):
        if word.endswith(suffix) and len(word) - len(suffix) >= 4:
            return word[: -len(suffix)]
    return word


def content_words(text, *, extra_stopwords=(), min_length=1):
    excluded = STOPWORDS | frozenset(extra_stopwords) if extra_stopwords else STOPWORDS
    return {
        stem(word)
        for word in WORD.findall(canonical_text(text))
        if word not in excluded and not word.isdigit() and len(word) >= min_length
    }


def same_word(a, b):
    return a == b or (min(len(a), len(b)) >= 5 and (a.startswith(b) or b.startswith(a)))


def word_coverage(target_words, candidate_words):
    if not target_words:
        return 0.0
    return sum(any(same_word(w, c) for c in candidate_words) for w in target_words) / len(target_words)


def ingredient(name):
    """The drug a medication name starts with: its first word, or two when the first names a class."""
    tokens = [w for w in WORD.findall(str(name or "").casefold()) if not w.isdigit()]
    if tokens and tokens[0] in GENERIC_FIRST_WORDS and len(tokens) > 1:
        return " ".join(tokens[:2])
    return tokens[0] if tokens and len(tokens[0]) > 1 else None


def names_drug(text, drug, *, allow_plural=False):
    if not drug:
        return False
    haystack = " " + " ".join(WORD.findall(str(text or "").casefold())) + " "
    if f" {drug} " in haystack:
        return True
    if allow_plural:
        if drug.endswith("s") and len(drug) > 4 and f" {drug[:-1]} " in haystack:
            return True
        if not drug.endswith("s") and f" {drug}s " in haystack:
            return True
    return False


def clause_polarity_for(text, target_words, *, extra_stopwords=()):
    """Return 'negative' or 'positive' for the clause in text that best matches target_words."""
    canon = canonical_text(text)
    best_clause, best_score = canon, -1.0
    for clause in CLAUSE_SPLIT.split(canon):
        clause = clause.strip()
        if not clause:
            continue
        score = word_coverage(target_words, content_words(clause, extra_stopwords=extra_stopwords, min_length=2))
        if score > best_score:
            best_clause, best_score = clause, score
    return "negative" if NEGATION_CUES.search(best_clause) else "positive"


def vital_kind(text):
    raw = str(text or "")
    for kind in VITAL_ORDER:
        if VITALS[kind][1].search(raw):
            return kind
    return None


def parse_vital(kind, text):
    """Extract comparable numeric value(s) from a vital sign string, normalizing temperature and weight units."""
    raw = str(text or "")
    if kind == "blood_pressure":
        match = BP_VALUE.search(raw)
        return ("bp", (float(match.group(1)), float(match.group(2)))) if match else None
    nums = [float(n) for n in NUMBER.findall(raw)]
    if not nums:
        return None
    if kind == "temperature":
        val = next((n for n in nums if 30.0 <= n <= 45.0 or 85.0 <= n <= 115.0), nums[0])
        unit_match = TEMP_UNIT.search(raw)
        unit = unit_match.group(1).lower() if unit_match else ("f" if val > 50.0 else "c")
        return ("temp_c", (val - 32.0) * 5.0 / 9.0 if unit == "f" else val)
    if kind == "weight":
        val = nums[0]
        unit_match = WEIGHT_UNIT.search(raw)
        unit = unit_match.group(1).lower() if unit_match else "kg"
        return ("weight_kg", val * 0.45359237 if unit.startswith(("lb", "pound")) else val)
    if kind == "oxygen_saturation":
        cleaned = re.sub(r"(?i)\b(?:sp)?o2\b", " ", raw)
        sat_nums = [float(n) for n in NUMBER.findall(cleaned)]
        val = next((n for n in sat_nums if 40.0 <= n <= 100.0), sat_nums[0] if sat_nums else None)
        return ("spo2", val) if val is not None else None
    return (kind, nums[0])


def vitals_match(expected, observed):
    if expected is None or observed is None or expected[0] != observed[0]:
        return None
    tag = expected[0]
    if tag == "bp":
        (es, ed), (os_, od) = expected[1], observed[1]
        return abs(es - os_) <= 2.0 and abs(ed - od) <= 2.0
    if tag == "weight_kg":
        return abs(expected[1] - observed[1]) <= max(1.0, 0.02 * abs(expected[1]))
    tolerances = {"temp_c": 0.15, "heart_rate": 2.0, "respiratory_rate": 1.0, "spo2": 1.0}
    return abs(expected[1] - observed[1]) <= tolerances.get(tag, 0.5)


def extract_float(value):
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        return float(value)
    if isinstance(value, str):
        match = NUMBER.search(value)
        if match:
            return float(match.group(0))
    return None


def numeric_equal(expected, observed):
    if expected is None or observed is None:
        return None
    return abs(expected - observed) <= max(0.1, 0.02 * abs(expected))
