"""Gold key-fact drafting and review (data/preparation/draft_key_facts.py), on fictional ED cases only."""

import hashlib
import importlib.util
import json
import os
import stat
from copy import deepcopy
from importlib.abc import Loader
from importlib.machinery import ModuleSpec
from typing import cast

import openpyxl
import pytest
from openpyxl.cell.cell import Cell

from twinhospital.handoff import prepare_synthetic_ed as fictional
from twinhospital.linked import soap_visit
from twinhospital.paths import REPOSITORY_ROOT


def preparation_script(name):
    path = REPOSITORY_ROOT / "data" / "preparation" / f"{name}.py"
    spec = cast(ModuleSpec, importlib.util.spec_from_file_location(name, path))
    module = importlib.util.module_from_spec(spec)
    cast(Loader, spec.loader).exec_module(module)
    return module


keys = preparation_script("draft_key_facts")

CASE, NKA_CASE, MISSING_CASE = fictional.CASE_ID, "fict_copd_nka", "fict_copd_missing"
FLAGS = {"dose_redacted": "false", "prn": "false", "hold": "false"}
EXTRACT = {
    CASE: {
        "chief_complaint": [
            {"seq_num": "1", "category": "FINDING", "text": "Shortness of breath"},
            {"seq_num": "2", "category": "FINDING", "text": "Fever"},
        ],
        "past_medical_history": [
            {
                "seq_num": "1",
                "subject": "PATIENT",
                "concept_name": "COPD",
                "category": "CONDITION",
                "temporal_status": "CURRENT",
            },
            {
                "seq_num": "2",
                "subject": "PATIENT",
                "concept_name": "Hypertension",
                "category": "CONDITION",
                "temporal_status": "CURRENT",
            },
            {
                "seq_num": "3",
                "subject": "FAMILY",
                "family_relation": "mother",
                "concept_name": "Hypertension",
                "category": "CONDITION",
                "temporal_status": "PAST",
            },
        ],
        "allergies": [
            {"seq_num": "1", "title": "Penicillins", "title_std": "Penicillins"},
            {"seq_num": "2", "title": "No Known Allergies"},
        ],
        "medications_on_admission": [
            {
                "seq_num": "1",
                "name": "Tiotropium Bromide",
                "strength": "18 mcg",
                "route": "IH",
                "frequency": "DAILY",
                **FLAGS,
            },
            {"seq_num": "2", "name": "Metformin", "strength": "500 mg", "route": "PO", "frequency": "BID", **FLAGS},
        ],
        "admission_vitals": [
            {
                "temperature_f": "99.0",
                "heart_rate": "104",
                "bp_systolic": "148",
                "bp_diastolic": "86",
                "respiratory_rate": "26",
                "o2_saturation": "87",
                "o2_support_method": "ROOM_AIR",
                "weight_value": "70",
                "weight_unit": "kg",
            }
        ],
        "admission_exam": [
            {
                "system": "RESP",
                "status": "ABNORMAL",
                "abnormal_findings": "Diffuse expiratory wheezes with prolonged expiration",
            },
            {"system": "GENERAL", "status": "NORMAL"},
            {"system": "NEURO", "status": "NOT_ASSESSED"},
        ],
        "prior_procedures": [{"seq_num": "1", "title": "Cholecystectomy"}],
        "pertinent_result_types": [
            {
                "seq_num": "1",
                "content_type": "IMAGING_STUDY",
                "imaging_modalities": "{XR}",
                "body_parts": "{CHEST_THORAX}",
            },
            {
                "seq_num": "2",
                "content_type": "IMAGING_STUDY",
                "imaging_modalities": "{CT}",
                "body_parts": "{CHEST_THORAX}",
            },
            {"seq_num": "3", "content_type": "LABORATORY_RESULTS", "lab_sample_types": "{SERUM,WHOLE_BLOOD}"},
            {"seq_num": "4", "content_type": "LABORATORY_RESULTS", "lab_sample_types": "{URINE}"},
            {"seq_num": "5", "content_type": "MICROBIOLOGY_RESULTS", "microbiology_types": "{SPUTUM_CULTURE}"},
            {"seq_num": "6", "content_type": "MICROBIOLOGY_RESULTS", "microbiology_types": "{VIRAL_PANEL_MOLECULAR}"},
            {"seq_num": "7", "content_type": "ELECTROPHYSIOLOGY_STUDY", "electrophysiology_types": "{ECG}"},
            {"seq_num": "8", "content_type": "CLINICAL_NOTE"},
        ],
    },
    NKA_CASE: {
        "chief_complaint": [{"seq_num": "1", "category": "FINDING", "text": "Weight loss"}],
        "allergies": [{"seq_num": "1", "title": "No Known Allergies"}],
        "admission_vitals": [{"temperature_f": "98.6", "heart_rate_redacted": "true"}],
    },
}
PROPOSED = {  # (table, fact text) -> proposal, for the first case
    ("chief_complaint", "Shortness of breath"): "keep",
    ("chief_complaint", "Fever"): "not_released",
    ("past_medical_history", "COPD (patient, current, condition)"): "keep",
    ("past_medical_history", "Hypertension (patient, current, condition)"): "keep",
    ("past_medical_history", "Hypertension (family: mother, past, condition)"): "not_released",
    ("allergies", "Penicillins"): "keep",
    ("allergies", "No Known Allergies"): "not_released",
    ("medications_on_admission", "Tiotropium Bromide 18 mcg IH DAILY"): "keep",
    ("medications_on_admission", "Metformin 500 mg PO BID"): "not_released",
    ("prior_procedures", "Cholecystectomy"): "not_released",
    ("admission_vitals", "Temperature 99.0 °F"): "keep",
    ("admission_vitals", "Heart rate 104"): "keep",
    ("admission_vitals", "Blood pressure 148/86"): "keep",
    ("admission_vitals", "Respiratory rate 26"): "keep",
    ("admission_vitals", "Oxygen saturation 87% (ROOM_AIR)"): "keep",
    ("admission_vitals", "Weight 70 kg"): "not_released",
    ("admission_exam", "Respiratory: Diffuse expiratory wheezes with prolonged expiration"): "keep",
    ("pertinent_result_types", "Imaging: XR, CHEST_THORAX"): "keep",
    ("pertinent_result_types", "Imaging: CT, CHEST_THORAX"): "not_released",
    ("pertinent_result_types", "Laboratory: SERUM, WHOLE_BLOOD"): "keep",
    ("pertinent_result_types", "Laboratory: URINE"): "not_released",
    ("pertinent_result_types", "Microbiology: SPUTUM_CULTURE"): "not_released",
    ("pertinent_result_types", "Microbiology: VIRAL_PANEL_MOLECULAR"): "keep",
    ("pertinent_result_types", "Electrophysiology: ECG"): "keep",
}
# Words of the fictional facts that must never reach the console.
FACT_WORDS = ("penicillin", "tiotropium", "metformin", "wheez", "breath", "fever", "radiograph", "weight loss")


def nka_case(case):
    """A copy with no known allergies and one fact the patient cannot tell."""
    case = deepcopy(case)
    case["case_id"] = NKA_CASE
    case["his_initial"]["allergy_record"] = {
        "status": "none_known",
        "source_kind": fictional.SOURCE,
        "as_of_offset_hours": 0,
        "items": [],
    }
    for fact in case["patient_initial"]["patient_facts"]:
        if fact["topic"] == "allergy_history":
            fact["value"] = "As far as I know, I have no allergies."
    case["patient_initial"]["patient_facts"].append(
        {
            "fact_id": "weight_loss",
            "topic": "weight",
            "status": "unknown",
            "value": "I've had weight loss.",
            "reporter": "patient",
        }
    )
    return case


def write_cohort(root):
    case = fictional.write(root)
    missing = deepcopy(case)
    missing["case_id"] = MISSING_CASE
    rows = []
    for item in (case, nka_case(case), missing):
        path = root / "cases" / f"{item['case_id']}.json"
        path.write_text(json.dumps(item, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        rows.append({"case_id": item["case_id"], "path": path.relative_to(root).as_posix(), "group": item["group"]})
    (root / "manifest.json").write_text(json.dumps({"cases": rows}, indent=2) + "\n", encoding="utf-8")
    reference = {row["case_id"]: {"source_note_id": "fictional-" + row["case_id"]} for row in rows}
    (root / "reference.private.json").write_text(json.dumps(reference) + "\n", encoding="utf-8")
    return case


def write_extract(path, root, cases=None, **changes):
    reference = hashlib.sha256((root / "reference.private.json").read_bytes()).hexdigest()
    payload = {
        "version": "note_extract_arrival_v1",
        "scope": "evaluator_only",
        "source": {"fictional": True},
        "cohort": {"reference_sha256": reference, "cases": 3},
        "missing_cases": [MISSING_CASE],
        "cases": EXTRACT if cases is None else cases,
        **changes,
    }
    path.write_text(json.dumps(payload, ensure_ascii=False) + "\n", encoding="utf-8")
    return path


@pytest.fixture
def cohort(tmp_path):
    root = tmp_path / "cohort"
    root.mkdir()
    case = write_cohort(root)
    return root, write_extract(tmp_path / "extract.json", root), case


def run(*argv):
    previous = os.umask(0o022)
    try:
        keys.main([str(arg) for arg in argv])
    finally:
        os.umask(previous)


def by_text(payload, case_id=CASE):
    return {(fact["table"], fact["text"]): fact for fact in payload["cases"][case_id]["candidates"]}


def test_each_kind_of_fact_is_proposed_by_its_rule(cohort):
    root, extract, _ = cohort
    payload = keys.draft(root, extract)
    facts = by_text(payload)
    assert {key: fact["proposed"] for key, fact in facts.items()} == PROPOSED
    assert all(
        fact["rule"] is None and not fact["matches"] for fact in facts.values() if fact["proposed"] == "not_released"
    )
    complaint = facts["chief_complaint", "Shortness of breath"]
    assert [(m["source"], m["kind"]) for m in complaint["matches"]] == [
        ("chart", "triage_reason"),
        ("patient", "patient_reported"),
    ]
    assert complaint["matches"][1]["anchor"] == "dyspnea" and complaint["rule"] == "words"
    history = facts["past_medical_history", "Hypertension (patient, current, condition)"]
    assert [m["kind"] for m in history["matches"]] == ["prior_history", "earlier_diagnosis", "patient_reported"]
    assert [m["kind"] for m in facts["allergies", "Penicillins"]["matches"]] == ["patient_reported", "allergy_record"]
    medication = facts["medications_on_admission", "Tiotropium Bromide 18 mcg IH DAILY"]
    assert [m["anchor"] for m in medication["matches"]][0] == "medications" and medication["rule"] == "ingredient"
    assert medication["matches"][1]["kind"] == "current_use"
    assert [m["text"] for m in facts["admission_vitals", "Heart rate 104"]["matches"]] == [
        "Heart rate 104 beats/min",
        "Heart rate 96 beats/min",
    ]
    assert [
        m["kind"]
        for m in facts["admission_exam", "Respiratory: Diffuse expiratory wheezes with prolonged expiration"]["matches"]
    ] == ["finding"]
    assert facts["pertinent_result_types", "Imaging: XR, CHEST_THORAX"]["matches"][0]["text"].startswith(
        "Chest radiograph"
    )
    assert facts["pertinent_result_types", "Microbiology: VIRAL_PANEL_MOLECULAR"]["matches"][0]["text"].startswith(
        "SARS"
    )
    assert [m["kind"] for m in facts["pertinent_result_types", "Electrophysiology: ECG"]["matches"]] == ["ecg"]
    assert payload["cases"][CASE]["excluded"] == {"clinical_note_types": 1, "exam_normal": 1, "exam_not_assessed": 1}


def test_a_result_reported_only_at_departure_is_not_released(cohort):
    root, extract, case = cohort
    assert [row["name"] for row in case["his_initial"]["ed_closing_reports"]] == ["Sputum Gram stain"]
    payload = keys.draft(root, extract)
    assert by_text(payload)["pertinent_result_types", "Microbiology: SPUTUM_CULTURE"]["proposed"] == "not_released"
    texts = [
        m["text"]
        for case_list in payload["cases"].values()
        for fact in case_list["candidates"]
        for m in fact["matches"]
    ]
    assert not any("Gram stain" in text for text in texts)


def test_the_withheld_story_rows_are_never_anchors(cohort):
    root, extract, case = cohort
    payload = keys.draft(root, extract)
    _, record = soap_visit.physician_chart(case, case["his_initial"])
    story = record["withheld_record_refs"]["patient_story"]
    assert len(story) == 4 and payload["cases"][CASE]["withheld_record_refs"]["patient_story"] == story
    anchors = {
        m["anchor"]
        for case_list in payload["cases"].values()
        for fact in case_list["candidates"]
        for m in fact["matches"]
    }
    assert anchors and not anchors & set(story)
    found, _ = keys.released(case)
    assert not {item["anchor"] for items in found.values() for item in items} & set(story)


def test_a_denied_complaint_is_not_released_and_a_reported_one_would_be(cohort):
    root, extract, case = cohort
    fever = by_text(keys.draft(root, extract))["chief_complaint", "Fever"]
    assert fever["proposed"] == "not_released"
    reported = deepcopy(case)
    next(fact for fact in reported["patient_initial"]["patient_facts"] if fact["fact_id"] == "fever")["status"] = (
        "reported"
    )
    found, _ = keys.released(reported)
    facts, _ = keys.candidate_facts(CASE, EXTRACT[CASE])
    matches, _ = keys.match(next(fact for fact in facts if fact["text"] == "Fever"), found)
    assert [m["anchor"] for m in matches] == ["fever"]


def test_a_fact_the_patient_cannot_tell_is_not_an_anchor(cohort):
    root, extract, case = cohort
    payload = keys.draft(root, extract)
    facts = by_text(payload, NKA_CASE)
    assert facts["chief_complaint", "Weight loss"]["proposed"] == "not_released"
    assert "weight_loss" not in {m["anchor"] for fact in facts.values() for m in fact["matches"]}
    told = nka_case(case)
    told["patient_initial"]["patient_facts"][-1]["status"] = "reported"
    found, _ = keys.released(told)
    candidates, _ = keys.candidate_facts(NKA_CASE, EXTRACT[NKA_CASE])
    matches, _ = keys.match(candidates[0], found)
    assert [m["anchor"] for m in matches] == ["weight_loss"]


def test_no_known_allergies_needs_a_negative_record_and_redacted_vitals_are_counted(cohort):
    root, extract, _ = cohort
    payload = keys.draft(root, extract)
    facts = by_text(payload, NKA_CASE)
    allergy = facts["allergies", "No Known Allergies"]
    assert allergy["proposed"] == "keep" and allergy["rule"] == "no known allergies"
    assert [(m["source"], m["kind"]) for m in allergy["matches"]] == [
        ("patient", "patient_reported"),
        ("chart", "allergy_record"),
    ]
    assert by_text(payload)["allergies", "No Known Allergies"]["proposed"] == "not_released"
    assert list(facts) == [
        ("chief_complaint", "Weight loss"),
        ("allergies", "No Known Allergies"),
        ("admission_vitals", "Temperature 98.6 °F"),
    ]
    assert payload["cases"][NKA_CASE]["excluded"] == {"vital_values_redacted": 1}


def test_a_case_without_an_extract_is_counted_and_the_draft_repeats(cohort):
    root, extract, _ = cohort
    first, second = keys.draft(root, extract), keys.draft(root, extract)
    assert keys.json_bytes(first) == keys.json_bytes(second)
    assert first["no_extract_cases"] == [MISSING_CASE] and set(first["cases"]) == {CASE, NKA_CASE}
    assert list(first["groups"]) == sorted([CASE, NKA_CASE, MISSING_CASE])
    ids = [fact["key_fact_id"] for case in first["cases"].values() for fact in case["candidates"]]
    assert len(ids) == len(set(ids)) == 27
    counts = keys.draft_counts(first)
    assert counts["cases_without_extract"] == 1 and counts["candidates"] == 27
    assert (counts["key_facts"], counts["not_released"]) == (17, 10)
    assert counts["by_table"]["pertinent_result_types"] == {"key_facts": 4, "not_released": 3}
    assert counts["per_case"]["candidates"] == {"min": 3, "q1": 8.25, "median": 13.5, "q3": 18.75, "max": 24}


@pytest.mark.parametrize(
    "changes, message",
    [
        ({"version": "other"}, "evaluator-only"),
        ({"cohort": {"reference_sha256": "0" * 64}}, "another cohort reference"),
    ],
)
def test_the_extract_must_belong_to_the_cohort(cohort, tmp_path, changes, message):
    root, _, _ = cohort
    with pytest.raises(ValueError, match=message):
        keys.draft(root, write_extract(tmp_path / "other.json", root, **changes))
    with pytest.raises(ValueError, match="cases that the cohort lacks"):
        keys.draft(root, write_extract(tmp_path / "more.json", root, cases={**EXTRACT, "unknown": {}}))


def headers(sheet):
    return [cell.value for cell in sheet[1]]


def validations(sheet):
    return {validation.formula1: str(validation.sqref) for validation in sheet.data_validations.dataValidation}


def test_the_sheet_lists_both_proposals_with_choices(cohort, tmp_path):
    root, extract, _ = cohort
    payload = keys.draft(root, extract)
    keys.write_sheet(payload, tmp_path / "review.xlsx")
    book = openpyxl.load_workbook(tmp_path / "review.xlsx")
    assert book.sheetnames == [keys.GUIDE, keys.FACTS, keys.NOT_RELEASED, keys.CASES]
    titles = [title for _, title, _ in keys.FACT_COLUMNS]
    facts, held, cases = book[keys.FACTS], book[keys.NOT_RELEASED], book[keys.CASES]
    assert headers(facts) == [title for title in titles if not title.startswith("actually released")]
    assert headers(held) == titles and headers(cases) == [title for _, title, _ in keys.CASE_COLUMNS]
    assert (facts.max_row, held.max_row) == (18, 11)
    assert validations(facts) == {'"must,not_key,wrong,not_released"': "I2:I18"}
    assert validations(held) == {'"must,not_key,wrong"': "J2:J11", '"yes"': "I2:I11"}
    rows = {row[0].value: row for row in cases.iter_rows(min_row=2)}
    assert list(rows) == [CASE, MISSING_CASE, NKA_CASE] and rows[MISSING_CASE][2].value == "无抽取 no extract"
    assert validations(cases) == {'"yes"': "K2 K4"}
    row = next(row for row in facts.iter_rows(min_row=2) if row[5].value == "Shortness of breath")
    assert cast(str, row[6].value).splitlines() == [
        "[分诊原因 triage reason] Shortness of breath",
        "[病人陈述 patient] I've been more and more short of breath for three days.",
    ]
    assert row[7].value == "words 1.00"


def fill(path, verdicts, reviewed, actually_released=()):
    """Write a reviewer's answers: verdicts by extract text, rescued texts, and reviewed case IDs."""
    book = openpyxl.load_workbook(path)
    for name in (keys.FACTS, keys.NOT_RELEASED):
        sheet = book[name]
        column = {title: number for number, title in enumerate(headers(sheet))}
        for row in sheet.iter_rows(min_row=2):
            text = row[column["extract 出院小结抽取的事实"]].value
            if text in verdicts:
                row[column["verdict 判定"]].value = verdicts[text]
            if text in actually_released and "actually released 其实已放出" in column:
                cast(Cell, row[column["actually released 其实已放出"]]).value = "yes"
    for row in book[keys.CASES].iter_rows(min_row=2):
        if row[0].value in reviewed:
            cast(Cell, row[10]).value = "yes"
    book.save(path)


def test_the_reviewed_sheet_gives_lists_for_reviewed_cases_only(cohort, tmp_path, capsys):
    root, extract, _ = cohort
    draft, sheet, output = tmp_path / "out" / "draft.json", tmp_path / "out" / "review.xlsx", tmp_path / "final.json"
    run("draft", "--cohort", root, "--extract", extract, "--output", draft, "--sheet", sheet)
    fill(
        sheet,
        {
            "Shortness of breath": "must",
            "Temperature 99.0 °F": "not_key",
            "Heart rate 104": "Wrong",
            "Blood pressure 148/86": "not_released",
            "Metformin 500 mg PO BID": "wrong",
        },
        reviewed={CASE},
        actually_released={"Fever"},
    )
    run("reviewed", "--draft", draft, "--sheet", sheet, "--output", output)
    result = json.loads(output.read_text(encoding="utf-8"))
    assert result["counts"] == {
        "cases_reviewed": 1,
        "cases_not_reviewed": 1,
        "cases_without_extract": 1,
        "rows_reviewed": 24,
        "key_facts": 13,
        "must": 1,
        "should": 12,
        "not_key": 1,
        "wrong": 2,
        "rescued": 1,
        "not_released_confirmed": 8,
        "not_released_by_reviewer": 1,
    }
    assert list(result["cases"]) == [CASE] and result["not_reviewed_cases"] == [NKA_CASE]
    kept = {fact["text"]: fact for fact in result["cases"][CASE]["key_facts"]}
    assert kept["Shortness of breath"]["importance"] == "must"
    assert {"source": "patient", "anchor": "dyspnea", "kind": "patient_reported"} in kept["Shortness of breath"][
        "anchors"
    ]
    assert kept["Fever"]["rescued_by_reviewer"] and kept["Fever"]["anchors"] == []
    assert not {
        "Temperature 99.0 °F",
        "Heart rate 104",
        "Blood pressure 148/86",
        "Metformin 500 mg PO BID",
        "Cholecystectomy",
    } & set(kept)
    for path in (draft, sheet, output):
        assert stat.S_IMODE(path.stat().st_mode) == 0o600
    assert stat.S_IMODE(draft.parent.stat().st_mode) == 0o700
    printed = capsys.readouterr().out.splitlines()
    assert len(printed) == 2 and json.loads(printed[1]) == result["counts"]
    assert json.loads(printed[0])["key_facts"] == 17
    assert not any(word in line.casefold() for line in printed for word in FACT_WORDS)


def test_a_kept_fact_keeps_its_polarity_and_subject(cohort, tmp_path):
    root, extract, _ = cohort
    draft, sheet, output = tmp_path / "out" / "draft.json", tmp_path / "out" / "review.xlsx", tmp_path / "final.json"
    run("draft", "--cohort", root, "--extract", extract, "--output", draft, "--sheet", sheet)
    family, nka = "Hypertension (family: mother, past, condition)", "No Known Allergies"
    fill(sheet, {}, reviewed={CASE}, actually_released={family, nka})
    run("reviewed", "--draft", draft, "--sheet", sheet, "--output", output)
    kept = {fact["text"]: fact for fact in json.loads(output.read_text(encoding="utf-8"))["cases"][CASE]["key_facts"]}
    assert (kept[family]["subject"], kept[family]["polarity"]) == ("family", "positive")
    assert (kept["COPD (patient, current, condition)"]["subject"], kept["Penicillins"]["polarity"]) == (
        "patient",
        "positive",
    )
    assert kept[nka]["polarity"] == "negative" and "subject" not in kept[nka]


@pytest.mark.parametrize(
    "answers, message",
    [
        (dict(verdicts={"Shortness of breath": "maybe"}), r"关键事实 Key facts row \d+: 'maybe' is not one of"),
        (dict(verdicts={"Fever": "not_released"}), r"未放出 Not released row \d+: 'not_released' is not one of"),
        (dict(verdicts={"Fever": "must"}), r"未放出 Not released row \d+: a must fact needs yes"),
        (dict(actually_released={"Fever": "no"}), r"未放出 Not released row \d+: 'no' is not one of yes or blank"),
        (dict(reviewed={MISSING_CASE}), r"病例 Cases row 3: 'fict_copd_missing' has no draft list"),
    ],
)
def test_the_reader_names_the_row_of_an_invalid_answer(cohort, tmp_path, answers, message):
    root, extract, _ = cohort
    payload = keys.draft(root, extract)
    sheet = tmp_path / "review.xlsx"
    keys.write_sheet(payload, sheet)
    book = openpyxl.load_workbook(sheet)
    for name in (keys.FACTS, keys.NOT_RELEASED):
        column = {title: number for number, title in enumerate(headers(book[name]))}
        for row in book[name].iter_rows(min_row=2):
            text = row[column["extract 出院小结抽取的事实"]].value
            if text in answers.get("verdicts", {}):
                row[column["verdict 判定"]].value = answers["verdicts"][text]
            if text in answers.get("actually_released", {}):
                row[column["actually released 其实已放出"]].value = answers["actually_released"][text]
    for row in book[keys.CASES].iter_rows(min_row=2):
        if row[0].value in answers.get("reviewed", ()):
            cast(Cell, row[10]).value = "yes"
    book.save(sheet)
    with pytest.raises(ValueError, match=message):
        keys.read_review(payload, sheet)


def test_the_reader_refuses_a_sheet_whose_rows_do_not_match_the_draft(cohort, tmp_path):
    root, extract, _ = cohort
    payload = keys.draft(root, extract)
    sheet = tmp_path / "review.xlsx"
    keys.write_sheet(payload, sheet)
    book = openpyxl.load_workbook(sheet)
    book[keys.FACTS].delete_rows(2)
    book.save(tmp_path / "deleted.xlsx")
    with pytest.raises(ValueError, match="1 facts of the draft are missing from the sheet"):
        keys.read_review(payload, tmp_path / "deleted.xlsx")
    book = openpyxl.load_workbook(sheet)
    book[keys.FACTS]["A3"] = book[keys.FACTS]["A2"].value
    book.save(tmp_path / "twice.xlsx")
    with pytest.raises(ValueError, match=r"关键事实 Key facts row 3: .* appears twice"):
        keys.read_review(payload, tmp_path / "twice.xlsx")
    book = openpyxl.load_workbook(sheet)
    book[keys.NOT_RELEASED]["A2"] = book[keys.FACTS]["A2"].value
    book.save(tmp_path / "moved.xlsx")
    with pytest.raises(ValueError, match=r"未放出 Not released row 2: .* is not a fact of this sheet"):
        keys.read_review(payload, tmp_path / "moved.xlsx")


def test_text_that_looks_like_a_formula_stays_text(tmp_path):
    payload = {
        "version": keys.VERSION,
        "groups": {"c1": "copd"},
        "no_extract_cases": [],
        "cases": {
            "c1": {
                "group": "copd",
                "excluded": {},
                "candidates": [
                    {
                        "key_fact_id": "K-000000000001",
                        "table": "chief_complaint",
                        "section": "S",
                        "text": "=1+1",
                        "matches": [],
                        "rule": None,
                        "proposed": "not_released",
                    }
                ],
            }
        },
    }
    keys.write_sheet(payload, tmp_path / "review.xlsx")
    cell = openpyxl.load_workbook(tmp_path / "review.xlsx")[keys.NOT_RELEASED]["F2"]
    assert (cell.value, cell.data_type) == ("=1+1", "s")
