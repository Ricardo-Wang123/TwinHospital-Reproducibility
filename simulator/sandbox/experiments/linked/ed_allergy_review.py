"""Fixed allergy history in the clinical record."""

import re

LONGITUDINAL_POLICY = 'longitudinal_allergy_history_v1'
PATIENT_TOPIC = 'allergy_history'
DOCUMENTED_TERMS = re.compile(r'allerg|hypersensitiv|anaphyla|adverse (?:drug )?reaction|过敏|不良反应', re.I)
MEDICATION_HISTORY_QUESTION = re.compile(r'(?:home|prior|previous|past|current|usual|regular|daily|what) '
                                         r'(?:drugs|medications|medicines|meds)|'
                                         r'平时.{0,6}(?:用药|吃药)|既往用药|以前.{0,6}(?:用药|吃药)', re.I)
REACTION_QUESTION = re.compile(r'what (?:happens|happened)|which reaction|what (?:kind of )?reactions?|'
                               r'how (?:do|did) you react|'
                               r'具体.{0,6}反应|什么反应|怎么反应|什么症状|哪里不舒服', re.I)


def series(words):
    """Join words as English prose: a, b and c."""
    words = list(words)
    return ' and '.join(words) if len(words) < 3 else ', '.join(words[:-1]) + ' and ' + words[-1]


def patient_statement(fact, mode):
    text = fact['value'].strip().rstrip('。.')
    if mode == 'reaction' and fact.get('allergens'):
        sentences = [f"I get {row['reaction']} from {row['name']}" for row in fact['allergens'] if row.get('reaction')]
        unknown = [row['name'] for row in fact['allergens'] if not row.get('reaction')]
        if unknown:
            sentences.append("I can't say exactly how I react to " + series(unknown))
        text = '. '.join(sentences)
    if mode == 'volunteer':
        text = 'By the way, ' + (text if text.startswith(('I ', "I'")) else text[:1].lower() + text[1:])
    return text + '.'


def documentation_only(question):
    """Recognize requests to establish undocumented allergy history."""
    text = re.sub(r'[_-]+', ' ', question.casefold())
    if not DOCUMENTED_TERMS.search(text):
        return False
    if re.search(r'(?:documented|reported|known|confirmed|prior|previous)\s+(?:\w+\s+){0,3}'
                 r'(?:reaction|anaphyla\w*|allergy to)|\ballergic to\b|'
                 r'cross reactiv|(?:incorrect|excessive|missing)\s+(?:dose|route)|'
                 r'interaction|重复|剂量不|过敏反应已', text):
        return False
    return bool(re.search(r'\b(?:unknown|undocumented|unconfirmed|unverified|unclear|missing|'
                          r'clarif\w*|confirm\w*|verif\w*|ascertain|incomplete)\b|'
                          r'lack of|no (?:documented|recorded) (?:drug )?allerg|'
                          r'过敏史.{0,12}(?:未|不明|待|不详)|(?:核实|确认).{0,12}过敏史', text))
