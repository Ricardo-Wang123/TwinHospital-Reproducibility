"""The case index, visible evidence and typed note use only fictional source records."""

from copy import deepcopy

import pytest

from tests.support.encounters import soap_case
from tests.support.prescribing import catalogue
from twinhospital.linked import evidence_ledger as ledger
from twinhospital.linked import note_fields as fields
from twinhospital.linked.chart import HistoryChart
from twinhospital.linked.formulary_search import FormularyDirectory

PROBLEMS = [{"problem_id": "p1", "code": "R05", "display": "Cough"}]


def draft():
    return {
        "Subjective": {
            **dict.fromkeys(fields.SUBJECTIVE, []),
            "Chief Complaint": [{"text": "Cough.", "cites": ["F1"]}],
        },
        "Objective": dict.fromkeys(fields.OBJECTIVE, []),
        "Assessment": {"p1": [{"text": "Cough persists.", "cites": ["F1"]}]},
    }


def test_case_ids_ignore_release_and_dialogue_order():
    case = soap_case(FormularyDirectory(catalogue()))
    facts = [{"fact_id": key, "status": "reported", "value": key + " finding"} for key in ("one", "two", "three")]
    chart = HistoryChart(case["his_initial"])
    turns = [{"speaker_role": "patient", "sequence": 2, "text": "three finding."}]
    obs = {"transcript": turns, "current_encounter_measurements": chart.query("current_observations")}
    a = ledger.build_table(ledger.CaseIndex(facts, chart), obs, {2: facts[2:]})
    b = ledger.build_table(
        ledger.CaseIndex(facts, chart),
        {**obs, "transcript": [*turns, {"speaker_role": "patient", "sequence": 6, "text": "I don't know."}]},
        {2: facts[2:]},
    )
    assert a["entries"] == [e for e in b["entries"] if e["id"] != "T6"]
    assert ledger.resolve("F3", b) == ["three"]
    assert ledger.resolve("T6", b) == ["T6"]
    assert all(k not in a["keys"] for k in ("F1", "F2"))
    assert any(e["id"].startswith("R") and "104" in e["text"] for e in a["entries"])
    brief = ledger.build_table(
        ledger.CaseIndex(facts, chart),
        {},
        {},
        dictations=[("BR", "clinical_brief", [{"text": "A finding.", "cites": ["F3"]}], b)],
    )
    assert [e["id"] for e in brief["entries"]] == ["BR1"]
    assert ledger.resolve("BR1", brief) == ["three"]
    signed = ledger.build_table(
        ledger.CaseIndex(facts, chart),
        {},
        {},
        confirmed=(
            {
                "Subjective": {
                    **dict.fromkeys(fields.SUBJECTIVE, []),
                    "Chief Complaint": [{"id": "S1", "text": "A finding.", "cites": ["BR1"]}],
                },
                "Objective": dict.fromkeys(fields.OBJECTIVE, []),
                "Assessment": {"p1": []},
            },
            PROBLEMS,
            brief,
        ),
    )
    assert ledger.resolve("S1", signed) == ["three"]
    for broken in ("missing", "S1"):
        bad = deepcopy(signed)
        bad["links"]["BR1"] = [broken]
        with pytest.raises(ValueError):
            ledger.resolve("S1", bad)


def test_opening_medication_status_keeps_its_source_and_cutoff():
    chart = HistoryChart(soap_case(FormularyDirectory(catalogue()))["his_initial"])
    opening = {
        "medications": {
            "status": "unknown",
            "record_label": "No medication record",
            "source_record_status": "not_documented_by_opening",
            "as_of_offset_hours": 0,
            "source_kind": "Fictional admission chart",
        }
    }
    record = ledger.build_table(
        ledger.CaseIndex([], chart), {"hospital_history": {"initial_view": {"opening_summary": opening}}}, {}
    )
    (row,) = record["entries"]
    assert row["source"] == "medications" and "not_documented_by_opening" in row["text"]
    assert "as of offset hours: 0" in row["text"] and "Fictional admission chart" in row["text"]


@pytest.mark.parametrize(
    ("heading", "item", "text"),
    [
        ("Vital Signs", {"name": "Temperature", "value": "99.0", "unit": "F"}, "Temperature 99.0 F (37.2 C)"),
        ("Vital Signs", {"name": "Temperature", "value": "37.2", "unit": "C"}, "Temperature 37.2 C (99.0 F)"),
        ("Vital Signs", {"name": "Weight", "value": "100", "unit": "lb"}, "Weight 100 lb (45.4 kg)"),
        ("Vital Signs", {"name": "Weight", "value": "45.4", "unit": "kg"}, "Weight 45.4 kg (100.1 lb)"),
        (
            "Medications",
            {
                "name": "Tiotropium",
                "dose": "18",
                "unit": "mcg",
                "route": "inhaled",
                "frequency": "daily",
                "as_needed": True,
            },
            "Tiotropium 18 mcg inhaled daily as needed",
        ),
        (
            "Physical Examination",
            {"system": "RESP", "status": "abnormal", "finding": "Wheezes"},
            "RESP: abnormal - Wheezes",
        ),
        ("Allergies", {"allergen": "Penicillin", "reaction": "rash"}, "Penicillin (rash)"),
        ("Allergies", {"no_known_allergies": True}, "No known allergies"),
        ("Past Medical History", {"condition": "COPD", "category": "condition", "status": "current"}, "COPD (current)"),
        ("Social History", {"substance": "tobacco", "status": "past", "text": "Quit."}, "Tobacco (past): Quit."),
        ("Family History", {"relative": "Mother", "condition": "lung cancer"}, "Mother: lung cancer"),
    ],
)
def test_rendering(heading, item, text):
    assert fields.item_text(heading, item) == text


@pytest.mark.parametrize("cites", [[], ["F2"], ["F1"] * 5, "F1"])
def test_invalid_cites(cites):
    raw = draft()
    raw["Subjective"]["Chief Complaint"][0]["cites"] = cites
    with pytest.raises(ValueError):
        fields.note_content(raw, PROBLEMS, ["F1"])


def test_version_edits_use_displayed_ids():
    raw = draft()
    raw["Subjective"]["History of Present Illness"] = [
        {"kind": "finding", "text": "Cough today.", "cites": ["F1", "F1"]}
    ]
    content = fields.note_content(raw, PROBLEMS, ["F1"])
    changes = [
        {"action": "delete", "item": "S1"},
        {"action": "replace", "item": "S2", "new": {"kind": "finding", "text": "Cough.", "cites": ["F1"]}},
        {"action": "add", "problem_id": "p1", "new": {"text": "It persists.", "cites": ["F1"]}},
    ]
    revised = fields.apply_changes(content, changes, PROBLEMS, ["F1"])
    assert "History of Present Illness:\nCough.\n" in revised["text"]
    assert "Chief Complaint:\nNone recorded" in revised["text"]
    assert "F1" not in revised["text"]
    assert [row["id"] for _, _, row in fields.iter_items(revised["items"], PROBLEMS)] == ["S1", "A:p1:1", "A:p1:2"]
    assert content["items"]["Subjective"]["History of Present Illness"][0]["cites"] == ["F1"]
    with pytest.raises(ValueError):
        fields.apply_changes(content, changes + [changes[0]], PROBLEMS, ["F1"])
    with pytest.raises(ValueError):
        fields.apply_changes(content, [{"action": "delete", "item": "A:p1:1"}], PROBLEMS, ["F1"])
