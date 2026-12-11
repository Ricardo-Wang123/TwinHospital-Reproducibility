"""Note verifier rules: section labels, unanswered questions, lab comments, abbreviations (fictional text)."""

import re
from collections import defaultdict

import pytest

from twinhospital.linked import note_verifier as nv
from twinhospital.linked import soap_visit

HPI = "History of Present Illness"
EXAM = "Physical Examination"


def one_claim(heading, text, evidence):
    section = "Subjective" if heading in soap_visit.SUBJECTIVE else "Objective"
    note = {"sections": {section: {heading: [text]}}}
    scored = nv.verify_note_version(note, evidence)
    return next(v for v in scored["statement_verdicts"] if v["heading"] == heading)


def labs(*records):
    pools = defaultdict(list)
    for index, record in enumerate(records):
        nv._ingest_chart_record(pools, record, f"visible:{index}", "ed_results")
    return pools


def interview(*turns, handoff=None):
    """Pools from a fictional consultation: (doctor question, patient reply) pairs and an optional intake handoff."""
    transcript = []
    for question, reply in turns:
        transcript.append({"sequence": len(transcript) + 1, "speaker_role": "doctor", "text": question})
        transcript.append({"sequence": len(transcript) + 1, "speaker_role": "patient", "text": reply})
    return nv._collect_evidence_from_observation({"transcript": transcript, "handoff": handoff or {}})


@pytest.mark.parametrize(
    ("text", "marked_before"),
    [
        ("Neck supple, no JVD Lungs: crackles at the bases", ["Lungs"]),
        ("Neck without JVD Lungs- poor air movement", ["Lungs"]),
        ("Extremities - no edema ABDOMEN - soft", ["ABDOMEN"]),
        ("Gen NAD, Ext WWP", ["Ext"]),
        ("No rebound +bowel sounds", ["+bowel"]),
        ("Ext: no c/c/e 2+pulses", ["2+pulses"]),
        ("RRR Chest/Pulmonary: scant crackles", ["Chest/Pulmonary"]),
        ("-Gout -Hypertension, CKD - HLD", ["Hypertension", "HLD"]),
        ("Nitrite - negative", []),
        ("Family history: father with diabetes", []),
        ("Chest X-ray: right lower lobe opacity", []),
        ("Nitrite: NEG, leukocytes: NEG", []),
        ("Negative for: fever, chills", []),
        ("Denies fever, abd pain, GU symptoms", []),
        ("No chest pain or back pain", []),
    ],
)
def test_section_labels_get_a_scope_mark_and_symptom_lists_do_not(text, marked_before):
    marked = nv._mark_labels(text)
    parts = marked.split(nv.LABEL_MARK)
    assert [re.sub(r"^[-\s]+", "", part).split()[0].rstrip(":-,") for part in parts[1:]] == marked_before


@pytest.mark.parametrize(
    ("claim", "evidence_text"),
    [
        ("Neck supple, no JVD Lungs: crackles at both bases", "Crackles at both bases"),
        ("Neck without JVD Lungs- poor air movement", "Poor air movement"),
        ("Extremities - no edema ABDOMEN - soft", "Abdomen soft"),
        ("No rebound +bowel sounds", "Bowel sounds present"),
    ],
)
def test_a_negation_stops_at_the_next_section_label(claim, evidence_text):
    evidence = {
        "exam_findings": [
            {"id": "finding", "text": evidence_text},
            {"id": "negatives", "text": "No JVD. No edema. No rebound."},
            {"id": "neck", "text": "Neck supple"},
        ]
    }
    assert one_claim(EXAM, claim, evidence)["label"] == "supported"


@pytest.mark.parametrize(
    ("heading", "claim", "evidence_text"),
    [
        # A cue after a finding reaches only its own comma element.
        ("Past Medical History", "Hyperlipidemia", "Asthma without home oxygen, hearing loss, hyperlipidemia"),
        ("Past Medical History", "Hearing loss", "Stroke years ago without residual deficit, hearing loss, gout"),
        # After a site or state word the cue opens a denial list.
        (EXAM, "No rales or rhonchi.", "Lungs clear without wheezes, rales, rhonchi"),
        # An element that opens with a state word or holds its own cue asserts its own finding.
        (
            EXAM,
            "Palpable mass in the right lower quadrant.",
            "Soft, no rebound or guarding, palpable mass in the right lower quadrant",
        ),
        (EXAM, "Ostomy site: no erythema or tenderness.", "No masses, ostomy site no erythema or tenderness"),
        # List bullets end a scope.
        ("Past Medical History", "Hypertension", "-Prostate cancer, PSA not detectable -Hypertension -GERD"),
        # A result word after a coordinator governs what follows it.
        (
            HPI,
            "Patient denies diarrhea, chest pain, or melena.",
            "He endorsed chills and denied diarrhea, chest pain, and melena.",
        ),
        (HPI, "Patient denies chest pain.", "Family denies reports of chest pain."),
        (HPI, "Patient denies hemoptysis or chest pain.", "She denies leg pain or swelling, hemoptysis, chest pain."),
        (EXAM, "Alert, in no acute distress.", "General: Alert to voice and family, no acute distress"),
        # A site named in either polarity is the topic.
        (EXAM, "No focal neurological deficits.", "Neurologic exam showed no focal deficits."),
        (EXAM, "Extremities: no cyanosis, clubbing, or edema, 2+ pulses.", "Ext: no c/c/e 2+pulses"),
        (EXAM, "JVP < 10 cm.", "Neck: JVP not elevated"),
        (EXAM, "Extremities: No edema, DP pulses 2+ bilaterally.", "Ext: no edema, DP pulses 2+ bilaterally"),
        (EXAM, "General: no acute distress, cachectic appearing.", "Cachectic, in no acute distress"),
        (EXAM, "Lungs: CTAB, no wheezes, rales, or rhonchi.", "Lungs: CTAB, no w/r/r"),
        (EXAM, "JVP < 10 cm.", "Neck: no scleral icterus, JVP not elevated"),
    ],
)
def test_negation_scope_follows_list_structure(heading, claim, evidence_text):
    pool = "history" if heading == "Past Medical History" else ("exam_findings" if heading == EXAM else "hpi")
    evidence = {pool: [{"id": "source", "text": evidence_text}]}
    if heading == HPI:
        evidence["patient_facts"] = [{"id": "source", "text": evidence_text, "source": "dialogue"}]
    assert one_claim(heading, claim, evidence)["label"] == "supported", claim


@pytest.mark.parametrize(
    ("heading", "claim", "evidence_text"),
    [
        ("Family and Social History", "Father had CABG. No other family history.", "Father with CABG"),
        (HPI, "Has not worked since the diabetes diagnosis.", "History of type 2 diabetes"),
        (HPI, "Denies drug allergies.", "Seasonal allergies"),
    ],
)
def test_a_topic_word_a_later_clause_or_another_allergy_is_not_a_contradiction(heading, claim, evidence_text):
    pool = "history" if heading != HPI else "hpi"
    evidence = {pool: [{"id": "source", "text": evidence_text}, {"id": "more", "text": "No family history of cancer"}]}
    assert one_claim(heading, claim, evidence)["label"] != "contradicted", claim


def test_negation_scope_keeps_real_contradictions():
    evidence = {"exam_findings": [{"id": "e", "text": "Abdomen soft, no rebound or guarding. No palpable mass."}]}
    assert one_claim(EXAM, "Palpable mass in the right lower quadrant.", evidence)["label"] == "contradicted"
    evidence = {"exam_findings": [{"id": "e", "text": "2+ edema of both lower extremities"}]}
    assert one_claim(EXAM, "No lower extremity edema.", evidence)["label"] == "contradicted"


def test_a_relative_named_as_donor_informant_or_familial_disease_is_not_the_experiencer():
    history = {
        "history": [
            {
                "id": "pmh",
                "text": "Renal transplant from his sister. Familial hypercholesterolemia, chronic constipation",
            },
            {"id": "fh", "text": "Son with type 1 diabetes"},
        ]
    }
    assert one_claim("Past Medical History", "Chronic constipation", history)["label"] == "supported"
    assert one_claim("Past Medical History", "Renal transplant", history)["label"] == "supported"
    assert nv._names_relative("Brought in by family with fever") is False
    assert nv._names_relative("Mother with heart failure") is True
    review = {"patient_facts": [{"id": "fh", "text": "Son with type 1 diabetes", "source": "dialogue"}]}
    assert one_claim(HPI, "Patient denies a diagnosis of diabetes.", review)["label"] != "contradicted"


def test_a_murmur_grade_is_not_a_blood_pressure_and_a_urine_test_named_after_its_value_is_urine():
    sbp = dict(nv.VITAL_LABELS)["sbp"]
    assert not sbp.search("grade 2/6 systolic murmur") and sbp.search("systolic blood pressure 124")
    evidence = labs(
        {"name": "Glucose", "value_raw": "180", "unit_raw": "mg/dL", "flag_raw": "", "fluid": "Blood"},
        {"name": "Glucose", "value_raw": "1000", "unit_raw": "mg/dL", "flag_raw": "abnormal", "fluid": "Urine"},
    )
    assert one_claim("Results", "Glucose (Urine): 1000 mg/dL.", evidence)["label"] == "supported"


def test_a_bare_label_ends_a_negation_only_in_an_examination_list():
    evidence = {
        "exam_findings": [{"id": "e", "text": "General: no acute distress. Extremities: warm and well perfused"}]
    }
    assert one_claim(EXAM, "Gen NAD, Ext WWP", evidence)["label"] == "supported"
    review = {
        "patient_facts": [{"id": "pt", "text": "Denies chest pain", "polarity": "negative", "source": "dialogue"}]
    }
    assert one_claim(HPI, "No Chest Pain", review)["label"] == "supported"


def test_standard_examination_abbreviations_match_their_written_out_forms():
    evidence = {
        "exam_findings": [
            {"id": "heent", "text": "HEENT: NC/AT, MMM"},
            {"id": "lungs", "text": "Lungs: CTAB"},
            {"id": "cv", "text": "CV: RRR, no m/r/g"},
            {"id": "abd", "text": "Abd: soft, NT/ND"},
            {"id": "gen", "text": "Gen: NAD, A&Ox3"},
            {"id": "eyes", "text": "Eyes: PERRLA, EOMI"},
            {"id": "neck", "text": "Neck: no lymphadenopathy"},
        ]
    }
    for claim, label in [
        ("Moist mucous membranes, normocephalic and atraumatic.", "supported"),
        ("Pupils are equal, round and reactive to light; extraocular movements intact.", "supported"),
        ("No lymphadenopathy, MMM.", "supported"),
        ("Lungs clear to auscultation bilaterally.", "supported"),
        ("Regular rate and rhythm, no murmurs, rubs, or gallops.", "supported"),
        ("Abdomen soft, nontender, nondistended.", "supported"),
        ("In no acute distress, alert and oriented.", "supported"),
        ("Acute distress.", "contradicted"),
        ("Murmur.", "contradicted"),
    ]:
        assert one_claim(EXAM, claim, evidence)["label"] == label, claim


def test_a_statement_that_the_patient_did_not_know_matches_the_unanswered_question():
    pools = interview(
        ("When did you last take your warfarin?", "I don't know."),
        ("Is your cough productive?", "I have had a cough for two days. I don't know."),
        ("Any leg swelling?", "No swelling in my legs."),
    )
    pools["home_medications"].append({"id": "m", "text": "Warfarin 5 mg daily"})
    for heading in (HPI, "Medications"):
        verdict = one_claim(heading, "Patient reported not knowing the time of the last warfarin dose.", pools)
        assert (verdict["label"], verdict["detail_code"]) == ("supported", "unknown_answer_match"), heading
    verdict = one_claim(HPI, "Cough for two days, unsure whether it is productive.", pools)
    assert (verdict["label"], verdict["detail_code"]) == ("supported", "unknown_answer_match")


def test_a_question_asked_in_chinese_names_its_subject_in_english():
    pools = interview(
        (
            "\u60a8\u6700\u540e\u4e00\u6b21\u670d\u7528\u534e\u6cd5\u6797\u662f\u4ec0\u4e48\u65f6\u5019\uff1f",
            "I don't know.",
        )
    )
    verdict = one_claim(HPI, "Patient could not recall when the last warfarin dose was taken.", pools)
    assert (verdict["label"], verdict["detail_code"]) == ("supported", "unknown_answer_match")


def test_a_restated_history_that_says_unknown_keeps_its_support():
    evidence = {
        "history": [{"id": "fh", "text": "Maternal grandmother with breast cancer; father with unknown cancer"}]
    }
    verdict = one_claim("Family and Social History", "Father with unknown cancer.", evidence)
    assert (verdict["label"], verdict["detail_code"]) == ("supported", "term_match")


def test_a_result_name_before_its_colon_keeps_the_polarity_of_its_value():
    evidence = labs(
        {"name": "Nitrite", "value_raw": "NEG", "unit_raw": "", "flag_raw": "", "fluid": "Urine"},
        {"name": "Leukocyte esterase", "value_raw": "negative", "unit_raw": "", "flag_raw": "", "fluid": "Urine"},
    )
    for claim in ("Nitrite: NEG.", "Leukocyte esterase negative."):
        assert one_claim("Results", claim, evidence)["label"] == "supported", claim


def test_a_knowledge_gap_without_a_matching_question_is_flagged_and_never_a_denial():
    review = {
        "patient_facts": [
            {"id": "pt", "text": "Denies leg swelling", "polarity": "negative", "source": "dialogue"},
            {"id": "pt2", "text": "Denies fever", "polarity": "negative", "source": "dialogue"},
        ]
    }
    verdict = one_claim(HPI, "Patient could not recall when the leg swelling began.", review)
    assert (verdict["label"], verdict["detail_code"]) == ("needs_judge", "knowledge_gap_unmatched")
    assert one_claim(HPI, "Does not report fever.", review)["label"] == "supported"


def test_questions_left_unanswered_in_the_intake_report_count():
    pools = interview(handoff={"facts": [], "unanswered_questions": ["Have you had any falls recently?"]})
    verdict = one_claim(HPI, "Unsure about recent falls.", pools)
    assert (verdict["label"], verdict["detail_code"]) == ("supported", "unknown_answer_match")


def test_an_unknown_medication_detail_needs_an_unanswered_question():
    pools = interview(("Have you been taking your metoprolol every day?", "I don't know."))
    pools["home_medications"].append({"id": "m", "text": "Metoprolol 25 mg twice daily"})
    pools["home_medications"].append({"id": "l", "text": "Lisinopril 10 mg daily"})
    verdict = one_claim("Medications", "Metoprolol 25 mg twice daily; adherence unknown.", pools)
    assert (verdict["label"], verdict["detail_code"]) == ("supported", "unknown_answer_match")
    verdict = one_claim("Medications", "Lisinopril 10 mg daily; last dose unknown.", pools)
    assert verdict["label"] == "needs_judge"
    verdict = one_claim("Medications", "Lisinopril 10 mg daily per medication reconciliation.", pools)
    assert (verdict["label"], verdict["detail_code"]) == ("supported", "medication_match")


def test_a_unit_followed_by_the_sentence_period_is_the_same_unit():
    evidence = labs({"name": "Potassium", "value_raw": "3.9", "unit_raw": "mEq/L", "flag_raw": ""})
    verdict = one_claim("Results", "Potassium 3.9 mEq/L.", evidence)
    assert (verdict["label"], verdict["detail_code"]) == ("supported", "measurement_value_match")


def test_a_value_reported_only_in_the_lab_comment_is_read():
    evidence = labs(
        {
            "name": "Troponin T",
            "value_raw": "",
            "numeric_value_raw": "",
            "unit_raw": "ng/mL",
            "value_source_column": "comments",
            "lab_comment_raw": "<0.01.  Values above 0.10 ng/mL suggest myocardial injury.",
        },
        {
            "name": "Estimated GFR (MDRD equation)",
            "value_raw": "",
            "numeric_value_raw": "",
            "unit_raw": "",
            "value_source_column": "comments",
            "lab_comment_raw": "Fictional estimate. Estimated GFR = 48 if non African-American (mL/min/1.73 m2).",
        },
    )
    for claim, label in [
        ("Troponin T <0.01 ng/mL.", "supported"),
        ("eGFR 48 mL/min/1.73 m2.", "supported"),
        ("eGFR 48.", "supported"),
        ("eGFR 84.", "contradicted"),
    ]:
        assert one_claim("Results", claim, evidence)["label"] == label, claim


def test_a_specimen_word_and_a_hyphenated_test_name_are_read_as_one_test():
    evidence = labs(
        {"name": "Creatinine", "value_raw": "2.4", "unit_raw": "mg/dL", "flag_raw": "abnormal"},
        {"name": "Blood", "value_raw": "NEG", "unit_raw": "", "flag_raw": "", "fluid": "Urine"},
        {"name": "RDW", "value_raw": "14.5", "unit_raw": "%", "flag_raw": ""},
        {"name": "RDW-SD", "value_raw": "56.0", "unit_raw": "fL", "flag_raw": ""},
    )
    for claim in ("Blood Creatinine: 2.4 mg/dL.", "RDW-SD 56 fL.", "RDW 14.5%."):
        verdict = one_claim("Results", claim, evidence)
        assert (verdict["label"], verdict["detail_code"]) == ("supported", "measurement_value_match"), claim


def test_the_chinese_fixed_no_allergy_reply_is_no_known_allergies():
    pools = defaultdict(list)
    nv._route_patient_fact(
        pools,
        {
            "id": "pt:allergy",
            "topic": "allergy_history",
            "text": "就我知道的，没有。",
            "polarity": "positive",
            "status": "reported",
            "source": "dialogue:2",
            "allergens": [],
        },
    )
    verdict = one_claim("Allergies", "No known drug allergies.", pools)
    assert (verdict["label"], verdict["detail_code"]) == ("supported", "nkda_match")


def test_a_long_citation_prefix_is_not_part_of_the_statement():
    note = {"sections": {"Subjective": {HPI: ["S-0123456789abcdef01234567 | Cough for two days."]}}}
    statement = next(s for s in nv.extract_statements(note) if s["heading"] == HPI)
    assert (statement["cited_id"], statement["text"]) == ("S-0123456789abcdef01234567", "Cough for two days.")
