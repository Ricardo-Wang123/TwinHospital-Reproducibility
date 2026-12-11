"""Lightweight NME-aligned note verification (document_fact_verification_v3) on fictional fixtures only."""

import json
import stat
from copy import deepcopy

import pytest

from test_medication_names import MODELS
from test_soap_visit import SoapActors, SoapRole, catalogue, soap_case, soap_runner
from twinhospital.linked import note_verifier as nv
from twinhospital.linked import soap_visit
from twinhospital.linked.formulary_search import FormularyDirectory
from twinhospital.linked.linked_acceptance import linked_profiles


def _rich_fictional_case(directory):
    case = soap_case(directory)
    case["patient_initial"]["patient_facts"] = [
        {
            "fact_id": "dyspnea",
            "topic": "reported_symptom",
            "status": "reported",
            "value": "Shortness of breath for three days",
            "source_refs": ["src_aaaaaaaaaaaaaaaaaaaaaaaa"],
        },
        {"fact_id": "no_cp", "topic": "reported_symptom", "status": "denied", "value": "Denies chest pain"},
        {
            "fact_id": "allergy",
            "topic": "allergy_history",
            "status": "reported",
            "value": "Allergic to Penicillin (rash)",
            "allergens": [{"name": "Penicillin", "reaction": "rash"}],
        },
        {
            "fact_id": "home_med",
            "topic": "home_medication",
            "status": "reported",
            "value": "Takes Tiotropium 18 mcg daily at home",
        },
    ]
    case["his_initial"]["allergy_record"] = {
        "status": "allergy_reported",
        "items": [{"name": "Penicillin", "reaction": "rash"}],
    }
    case["his_initial"]["current_observations"] = [
        {
            "record_id": "obs_" + "1" * 24,
            "name": "Heart rate",
            "value_raw": "104",
            "unit_raw": "beats/min",
            "status": "final",
            "available_at": "physician_consultation",
            "source_kind": "Fixture triage",
            "time": {"recorded_offset_hours": 0.1},
        },
        {
            "record_id": "obs_" + "2" * 24,
            "name": "Temperature",
            "value_raw": "99.0",
            "unit_raw": "F",
            "status": "final",
            "available_at": "physician_consultation",
            "source_kind": "Fixture triage",
            "time": {"recorded_offset_hours": 0.1},
        },
        {
            "record_id": "obs_" + "3" * 24,
            "name": "Blood pressure",
            "value_raw": "148/86",
            "unit_raw": "mmHg",
            "status": "final",
            "available_at": "physician_consultation",
            "source_kind": "Fixture triage",
            "time": {"recorded_offset_hours": 0.1},
        },
    ]
    case["his_initial"]["ed_diagnostic_reports"] = [
        {
            "record_id": "obs_" + "4" * 24,
            "name": "Lactate",
            "value_raw": "1.0",
            "unit_raw": "mmol/L",
            "status": "final",
            "available_at": "presentation",
            "source_kind": "Fixture laboratory",
            "time": {"recorded_offset_hours": 0.1},
        },
    ]
    case["his_initial"]["ed_workup"] = [
        {
            "kind": "ed_diagnostic_finding",
            "display": "Diffuse expiratory wheezes bilaterally",
            "status": "documented",
            "source_kind": "Fixture exam",
            "source_ref": "src_" + "f" * 24,
        },
        {
            "kind": "ed_diagnostic_finding",
            "display": "No murmur",
            "status": "documented",
            "source_kind": "Fixture examination",
            "source_ref": "src_" + "d" * 24,
        },
        {
            "kind": "ed_collateral_history",
            "display": "Prior history: COPD and hypertension",
            "status": "documented",
            "source_kind": "Fixture hx",
            "source_ref": "src_" + "e" * 24,
        },
    ]
    return case


def _clean_sections():
    return {
        "Subjective": {
            "Chief Complaint": ["Shortness of breath"],
            "History of Present Illness": ["Shortness of breath for three days", "Denies chest pain"],
            "Past Medical History": ["COPD", "Hypertension"],
            "Medications": ["Tiotropium 18 mcg daily"],
            "Allergies": ["Penicillin (rash)"],
            "Family and Social History": ["none recorded"],
        },
        "Objective": {
            "Vital Signs": ["Heart rate 104 bpm", "Temperature 37.2 C", "Blood pressure 148/86 mmHg"],
            "Physical Examination": ["Diffuse expiratory wheezes bilaterally"],
            "Results": ["Lactate 1.0 mmol/L", "ECG: fixture rhythm"],
        },
        "Assessment": "Acute exacerbation of COPD based on dyspnea and wheezing.",
    }


def _gold_key_facts():
    return [
        {
            "key_fact_id": "K-cc",
            "type": "complaint",
            "section": "S",
            "text": "Shortness of breath",
            "importance": "must",
        },
        {
            "key_fact_id": "K-hx",
            "type": "history",
            "section": "S",
            "text": "COPD (patient, current)",
            "importance": "must",
        },
        {"key_fact_id": "K-alg", "type": "allergy", "section": "S", "text": "Penicillins", "importance": "must"},
        {
            "key_fact_id": "K-med",
            "type": "home_medication",
            "section": "S",
            "text": "Tiotropium Bromide 18 mcg",
            "importance": "should",
        },
        {
            "key_fact_id": "K-hr",
            "type": "vital_sign",
            "section": "O",
            "part": "heart_rate",
            "text": "Heart rate 104",
            "importance": "must",
        },
        {
            "key_fact_id": "K-temp",
            "type": "vital_sign",
            "section": "O",
            "part": "temperature",
            "text": "Temperature 99.0 °F",
            "importance": "should",
        },
        {
            "key_fact_id": "K-exam",
            "type": "examination_finding",
            "section": "O",
            "text": "Diffuse expiratory wheezes bilaterally",
            "importance": "must",
        },
    ]


class RichNoteRole(SoapRole):
    def __init__(self, role, family, *, sections=None, revise_to=None):
        super().__init__(role, family)
        self.custom_sections = sections
        self.revise_to = revise_to

    def respond(self, observation):
        action = observation["action"]
        if action == "answer":
            ids = [f["fact_id"] for f in observation["patient_memory"]["patient_facts"]]
            return {"action": "answer", "expressed_fact_ids": ids, "unanswered": False}
        if action == "document":
            return {
                "action": "draft",
                "content": {"sections": deepcopy(self.custom_sections or _clean_sections()), "source_sequences": []},
            }
        if action == "finalize_note" and self.revise_to is not None:
            return {
                "decision": "revise",
                "reason": "Fixed omission at review",
                "finalized": True,
                "content": {"sections": deepcopy(self.revise_to), "source_sequences": []},
            }
        return super().respond(observation)


class RichActors(SoapActors):
    def __init__(self, sections=None, revise_to=None):
        super().__init__()
        self.sections = sections
        self.revise_to = revise_to

    def session(self, scope, role, family):
        return RichNoteRole(role, family, sections=self.sections, revise_to=self.revise_to)


def _run_v2_encounter(tmp_path, *, sections=None, revise_to=None, workflow_index=0):
    directory = FormularyDirectory(catalogue())
    case = _rich_fictional_case(directory)
    profiles, _ = linked_profiles(MODELS["tool_models"], factorial=True, scenario_design="emergency-v3")
    label, conditions = list(profiles.items())[workflow_index]
    runner = soap_runner(
        tmp_path / label, directory=directory, actors=RichActors(sections=sections, revise_to=revise_to)
    )
    run = runner.run_case(case, run_id=f"v3:{label}", **conditions)
    assert run["status"] == "completed", run.get("failure_reason")
    return run, case


def test_clean_note_scores_full_support_and_zero_omission_with_fahrenheit_to_celsius_conversion(tmp_path):
    run, case = _run_v2_encounter(tmp_path)
    result = nv.verify_encounter(run, key_facts=_gold_key_facts(), case=case)
    assert result["policy"] == nv.POLICY
    assert result["commit_drift"] == []
    signed = result["versions"]["signed"]
    # Temperature 99.0 F == 37.22 C matches "Temperature 37.2 C" within tolerance!
    assert signed["must_omitted"] == 0 and signed["must_omission_rate"] == 0.0
    assert signed["should_omitted"] == 0 and signed["contradicted"] == 0
    assert signed["invented"] == 0 and signed["support_rate"] == 1.0
    assert signed["high_severity_errors"] == 0


def test_all_five_synthetic_error_injections_are_detected(tmp_path):
    run, case = _run_v2_encounter(tmp_path)
    validation = nv.validate_with_error_injection(run, key_facts=_gold_key_facts(), case=case)
    assert validation["total_types"] == 5
    for error_type, row in validation["detections"].items():
        assert row["detected"] is True, (error_type, row)
    assert validation["detected_count"] == 5


def test_family_history_and_negation_flips_are_distinguished_accurately():
    evidence = {
        "history": [{"id": "hx:dm", "text": "Mother has diabetes", "source": "chart"}],
        "patient_facts": [
            {"id": "pt:no_cp", "text": "Denies chest pain", "polarity": "negative", "source": "dialogue"}
        ],
    }
    wrong_experiencer = {
        "sections": {
            "Subjective": {
                **{h: ["none recorded"] for h in soap_visit.SUBJECTIVE},
                "Past Medical History": ["Patient has diabetes"],
                "History of Present Illness": ["Reports chest pain"],
            },
            "Objective": {h: ["none recorded"] for h in soap_visit.OBJECTIVE},
            "Assessment": "Fixture assessment.",
        }
    }
    scored = nv.verify_note_version(
        wrong_experiencer,
        evidence,
        key_facts=[
            {
                "key_fact_id": "K-fh",
                "type": "history",
                "section": "S",
                "subject": "family",
                "text": "Diabetes (family: mother)",
                "importance": "must",
            },
        ],
    )
    by_heading = {v["heading"]: v for v in scored["statement_verdicts"]}
    assert by_heading["Past Medical History"]["label"] == "contradicted"
    assert by_heading["History of Present Illness"]["label"] == "contradicted"
    assert by_heading["History of Present Illness"]["high_severity"] is True
    # Patient PMH does not satisfy family history checklist item.
    assert scored["checklist_verdicts"][0]["label"] == "omitted"


def test_unsupported_claim_distinguishes_visibility_leak_from_pure_invention(tmp_path):
    run, case = _run_v2_encounter(tmp_path)
    leaked_and_invented = _clean_sections()
    # Fixture closing finding is in case['his_initial']['ed_closing_workup'] (withheld from writer!).
    leaked_and_invented["Objective"]["Results"].append("Fixture closing finding")
    leaked_and_invented["Objective"]["Physical Examination"].append("Janeway lesions on palms")
    registry = nv.build_evidence_registry(run, case=case)
    scored = nv.verify_note_version(
        {"sections": leaked_and_invented},
        registry["confirmed"],
        version_label="leak_test",
        full_case_pools=registry["full_case"],
    )
    by_claim = {
        s["id"]: s["text"] for s in nv.extract_statements({"sections": leaked_and_invented}, version_label="leak_test")
    }
    verdicts = {by_claim[v["claim"]]: v for v in scored["statement_verdicts"]}
    assert verdicts["Janeway lesions on palms"]["label"] == "needs_judge"
    assert verdicts["Janeway lesions on palms"]["high_severity"] is False
    assert scored["invented"] == 0

    def fixture_judge(mode, payload):
        if payload.get("statement") in {"Fixture closing finding", "Janeway lesions on palms"}:
            return {"label": "unsupported", "matched": []}

    adjudicated = nv.verify_note_version(
        {"sections": leaked_and_invented},
        registry["confirmed"],
        full_case_pools=registry["full_case"],
        judge_cache=nv.JudgeCache(fixture_judge),
    )
    assert adjudicated["boundary_leaks"] == 1 and adjudicated["invented"] == 1


def test_commit_drift_flags_changed_disposition_and_omitted_order(tmp_path):
    run, _ = _run_v2_encounter(tmp_path)
    broken = deepcopy(run)
    broken["artifacts"]["attested_note"]["content"]["text"] = (
        broken["artifacts"]["attested_note"]["content"]["text"]
        .replace("ED disposition: admit", "ED disposition: discharge")
        .replace("EXAMPLEMED", "OtherDrug")
    )
    drifts = nv.check_commit_drift(broken)
    kinds = {d["kind"] for d in drifts}
    assert {"changed_disposition", "omitted_order_name"} <= kinds


def test_provenance_traces_writer_omission_and_physician_review_correction(tmp_path):
    draft_missing_allergy = _clean_sections()
    draft_missing_allergy["Subjective"]["Allergies"] = ["none recorded"]
    run, case = _run_v2_encounter(tmp_path, sections=draft_missing_allergy, revise_to=_clean_sections())
    result = nv.verify_encounter(run, key_facts=_gold_key_facts(), case=case)
    draft_alg = next(v for v in result["versions"]["draft"]["checklist_verdicts"] if v["key_fact_id"] == "K-alg")
    conf_alg = next(v for v in result["versions"]["confirmed"]["checklist_verdicts"] if v["key_fact_id"] == "K-alg")
    assert draft_alg["label"] == "omitted"
    assert draft_alg["provenance"]["corrected_at_review"] is True
    assert draft_alg["provenance"]["responsible_step"] == "physician_review_correction"
    assert conf_alg["label"] == "covered"


def test_independent_judge_check_and_deduplication_cache(tmp_path):
    with pytest.raises(ValueError, match="must differ from the studied models"):
        nv.require_independent_judge_model("fixture-role", MODELS)
    with pytest.raises(ValueError, match="must differ from the studied models"):
        nv.require_independent_judge_model("fixture-tool", MODELS)
    nv.require_independent_judge_model("independent-judge-model", MODELS)

    def fake_judge(mode, payload):
        return {
            "label": "covered" if mode == "checklist" else "supported",
            "matched": ["model"],
            "detail": "paraphrase",
        }

    cache = nv.JudgeCache(fake_judge)
    run, case = _run_v2_encounter(tmp_path)
    paraphrase_facts = [
        {
            "key_fact_id": "K-para",
            "type": "examination_finding",
            "section": "O",
            "text": "Audible bronchospasm throughout lung fields",
            "importance": "must",
        }
    ]
    first = nv.verify_encounter(run, key_facts=paraphrase_facts, case=case, judge_cache=cache)
    calls_after_first = cache.calls
    assert calls_after_first >= 1
    assert first["versions"]["signed"]["checklist_verdicts"][0]["method"] == "model"
    assert first["versions"]["signed"]["checklist_verdicts"][0]["label"] == "covered"
    # Second identical encounter reuses cached judgments without invoking the judge again.
    nv.verify_encounter(run, key_facts=paraphrase_facts, case=case, judge_cache=cache)
    assert cache.calls == calls_after_first and cache.cache_hits > 0


def test_cli_writes_private_output_and_prints_counts_only(tmp_path, capsys):
    run, _ = _run_v2_encounter(tmp_path)
    run_path = tmp_path / "trace" / "run.json"
    run_path.parent.mkdir(parents=True)
    run_path.write_text(json.dumps(run), encoding="utf-8")
    kf_path = tmp_path / "key_facts.json"
    kf_path.write_text(json.dumps({"cases": {run["case_id"]: {"key_facts": _gold_key_facts()}}}), encoding="utf-8")
    out_path = tmp_path / "private_out" / "verdicts.json"
    nv.main([str(run_path), "--key-facts", str(kf_path), "--output", str(out_path)])
    printed = capsys.readouterr().out
    summary = json.loads(printed)
    assert summary["policy"] == nv.POLICY and summary["encounters"] == 1
    assert summary["by_version"]["signed"]["must_omission_rate"] == 0.0
    assert "Penicillin" not in printed and "Tiotropium" not in printed and "wheezes" not in printed
    assert stat.S_IMODE(out_path.stat().st_mode) == 0o600


def one_claim(heading, text, evidence, *, gold=(), full=None):
    section = "Subjective" if heading in soap_visit.SUBJECTIVE else "Objective"
    note = {"sections": {section: {heading: [text]}}}
    scored = nv.verify_note_version(note, evidence, key_facts=gold, full_case_pools=full)
    report = next(v for v in scored["statement_verdicts"] if v["heading"] == heading)
    return scored, report


@pytest.mark.parametrize(
    "sentence",
    [
        "Medication adherence: good",
        "Specific medication unknown",
        "Medication list not documented",
        "Last dose unknown",
    ],
)
def test_words_about_medication_are_not_drug_names(sentence):
    _, verdict = one_claim("Medications", sentence, {})
    assert verdict["detail_code"] not in {"medication_match", "medication_not_visible"}
    assert verdict["label"] in {"needs_judge", "uncheckable"}
    assert not verdict["high_severity"]


def test_medication_dose_and_timing_need_support_from_the_matching_medication():
    evidence = {
        "home_medications": [
            {"id": "m", "text": "Home medications: metformin 500 mg twice daily"},
            {"id": "i", "text": "Uses insulin"},
        ]
    }
    _, report = one_claim("Medications", "Home medications: metformin 500 mg twice daily", evidence)
    assert report["label"] == "supported" and report["matched"] == ["m"]
    for text in ("Last dose of home insulin was this morning", "Metformin 850 mg twice daily"):
        scored, report = one_claim("Medications", text, evidence)
        assert report["label"] == "needs_judge"
        assert scored["invented"] == scored["high_severity_errors"] == 0


def lab_evidence(name, *measurements):
    pools = nv.defaultdict(list)
    for i, (value, unit, flag) in enumerate(measurements):
        nv._ingest_chart_record(
            pools, {"name": name, "value_raw": value, "unit_raw": unit, "flag_raw": flag}, f"visible:{i}", "ed_results"
        )
    return pools


@pytest.mark.parametrize(
    ("claim", "label"),
    [
        ("Lactate 2.1 mmol/L", "supported"),
        ("Lactate 18.7 mg/dL", "supported"),
        ("Lactate 2.1-4.1 mmol/L", "needs_judge"),
        ("Lactate 2.1 widgets/L", "needs_judge"),
        ("Lactate 7.1 mmol/L", "contradicted"),
    ],
)
def test_lab_checks_all_readings_units_rounding_and_ranges(claim, label):
    evidence = lab_evidence("Lactate", ("2.08", "mmol/L", ""), ("4.1", "mmol/L", ""))
    _, report = one_claim("Results", claim, evidence)
    assert report["label"] == label
    assert not report["high_severity"]


def test_reporting_threshold_is_not_an_exact_number_and_unknown_units_can_hide_a_match():
    threshold = lab_evidence("Lactate", ("<2", "mmol/L", ""))
    assert one_claim("Results", "Lactate 1.0 mmol/L", threshold)[1]["label"] == "needs_judge"
    assert one_claim("Results", "Lactate <2 mmol/L", threshold)[1]["label"] == "supported"
    mixed = lab_evidence("Lactate", ("5", "mmol/L", ""), ("1", "custom/L", ""))
    assert one_claim("Results", "Lactate 1.0 mmol/L", mixed)[1]["label"] == "needs_judge"
    calcium = lab_evidence("Calcium", ("2.0", "mmol/L", ""))
    assert one_claim("Results", "Calcium 2.0 mEq/L", calcium)[1]["label"] == "needs_judge"


def test_critical_flag_and_confirmed_allergy_contradiction_set_severity():
    critical = lab_evidence("Lactate", ("4.2", "mmol/L", "critical high"))
    assert one_claim("Results", "Lactate 2.0 mmol/L", critical)[1]["high_severity"]
    pools = {"allergies": [{"id": "a", "text": "Penicillin allergy", "names": ["penicillin"], "polarity": "positive"}]}
    assert one_claim("Allergies", "No known drug allergies", pools)[1]["high_severity"]
    assert one_claim("Allergies", "Allergic to sesame", {}, full={})[0]["high_severity_errors"] == 0


def test_only_released_asserted_facts_are_checkable_and_polarity_stays_in_its_clause():
    facts = [
        {"fact_id": "x", "topic": "symptom", "value": "Chest pain", "status": "denied"},
        {"fact_id": "y", "topic": "symptom", "value": "Nausea", "status": "unknown"},
    ]
    entries = nv._patient_fact_entries(facts, "dialogue")
    assert len(entries) == 1 and entries[0]["polarity"] == "negative"
    gold = [{"key_fact_id": "k", "type": "hpi", "text": "Chest pain", "polarity": "negative", "source": "patient"}]
    score, _ = one_claim(
        "History of Present Illness", "Denies chest pain but reports fever", {"patient_facts": entries}, gold=gold
    )
    assert score["checklist_verdicts"][0]["label"] == "covered"
    score, _ = one_claim("History of Present Illness", "Reports chest pain", {"patient_facts": entries}, gold=gold)
    assert score["checklist_verdicts"][0]["high_severity"]
    score, _ = one_claim("History of Present Illness", "Tired after dinner", {"patient_facts": entries}, gold=gold)
    assert score["checklist_verdicts"][0]["label"] == "needs_judge"
    assert not score["checklist_verdicts"][0]["high_severity"]


def test_fixed_detail_counts_keep_unadjudicated_items_out_of_both_rates():
    gold = [{"key_fact_id": "key", "type": "examination_finding", "text": "Fictional finding", "importance": "must"}]
    score, verdict = one_claim("Physical Examination", "Janeway lesions on palms", {}, gold=gold)
    result = {"policy": nv.POLICY, "versions": {"signed": score}, "commit_drift": []}
    counts = nv.summarize_verifications([result])["by_version"]["signed"]
    assert (counts["checkable_claims"], counts["must_total"], counts["must_resolved"]) == (0, 1, 0)
    assert counts["support_rate"] is counts["must_omission_rate"] is None
    assert counts["statement_by_detail_code"][verdict["detail_code"]] == 1
    assert set(counts["statement_by_detail_code"]) <= set(nv.STATEMENT_CODES)
    assert set(counts["checklist_by_detail_code"]) <= set(nv.CHECKLIST_CODES)
    assert counts["checklist_by_label"] == {"needs_judge": 1}
    assert "Janeway" not in json.dumps(counts)
    with pytest.raises(ValueError, match="Unexpected verifier category"):
        nv.summarize_verifications(
            [
                {
                    **result,
                    "versions": {
                        "signed": {**score, "statement_verdicts": [{**verdict, "detail_code": "free patient text"}]}
                    },
                }
            ]
        )


def test_distinct_insulin_products_and_combination_brands_do_not_substitute_for_source_names():
    for given, claimed in [("Lantus", "Humalog"), ("amoxicillin", "Augmentin"), ("hydrocodone", "Norco")]:
        evidence = {"home_medications": [{"id": "m", "text": given}]}
        assert one_claim("Medications", claimed, evidence)[1]["label"] == "needs_judge"


def test_legacy_summary_keeps_the_recorded_policy_and_fixed_fallback_code():
    score, _ = one_claim("Past Medical History", "Some fictional history", {})
    for name in ["needs_judge", "checklist_needs_judge", "must_resolved", "invention_assessed_claims"]:
        score.pop(name)
    for item in score["statement_verdicts"]:
        item.pop("detail_code")
    old = {"policy": "document_fact_verification_v3", "versions": {"signed": score}, "commit_drift": []}
    assert nv.summarize_verifications([old])["by_version"]["signed"]["statement_by_detail_code"] == {
        "legacy_unclassified": len(score["statement_verdicts"])
    }
    with pytest.raises(ValueError, match="single verifier policy"):
        nv.summarize_verifications([old, {**old, "policy": nv.POLICY}])


def test_specific_denial_does_not_establish_no_known_allergies_or_a_positive_allergy():
    pools = nv.defaultdict(list)
    fact = {
        "fact_id": "x",
        "topic": "allergy_history",
        "status": "denied",
        "value": "Denies penicillin allergy",
        "allergens": [{"name": "Penicillin"}],
    }
    nv._route_patient_fact(pools, nv._patient_fact_entries([fact], "dialogue")[0])
    assert one_claim("Allergies", "No known drug allergies", pools)[1]["label"] == "needs_judge"
    assert one_claim("Allergies", "Penicillin allergy", pools)[1]["label"] == "contradicted"
    score, verdict = one_claim(
        "Allergies",
        "Denies penicillin allergy",
        pools,
        gold=[{"type": "allergy", "drug": "penicillin", "text": "Denies penicillin allergy", "polarity": "negative"}],
    )
    assert verdict["label"] == "supported" and score["checklist_verdicts"][0]["label"] == "covered"


def test_a_negation_does_not_reach_an_examination_finding_asserted_after_a_comma():
    """v3.2: "no" negates its own comma element and a bare list of findings, not a later asserted finding."""
    exam = {
        "exam_findings": [
            {"id": "skin", "text": "Skin: no jaundice, capillary refill 2 seconds, dry palms, red patch on left shin"},
            {"id": "general", "text": "No acute distress, alert and oriented"},
            {"id": "extremities", "text": "Extremities: no edema, 2+ pulses bilaterally"},
            {"id": "heart", "text": "No murmurs, rubs, or gallops"},
            {"id": "abdomen", "text": "Abdomen: no rebound, guarding present"},
        ]
    }
    for claim, label in [
        ("Red patch on left shin.", "supported"),
        ("Capillary refill 2 seconds.", "supported"),
        ("Dry palms.", "supported"),
        ("No jaundice.", "supported"),
        ("Alert and oriented.", "supported"),
        ("2+ pulses bilaterally.", "supported"),
        ("No murmurs, rubs, or gallops.", "supported"),
        ("Guarding present.", "supported"),
        ("Jaundice.", "contradicted"),
        ("Acute distress.", "contradicted"),
        ("Edema.", "contradicted"),
        ("Gallops.", "contradicted"),
        ("Rebound.", "contradicted"),
    ]:
        assert one_claim("Physical Examination", claim, exam)[1]["label"] == label, claim


def test_a_symptom_denial_still_governs_its_whole_list():
    review = {
        "patient_facts": [
            {
                "id": "pt:a",
                "text": "Denies fever, chills, or night sweats",
                "polarity": "negative",
                "source": "dialogue",
            },
            {"id": "pt:b", "text": "Denies nausea, vomiting, dry cough", "polarity": "negative", "source": "dialogue"},
        ]
    }
    for claim, label in [
        ("Chills.", "contradicted"),
        ("Night sweats.", "contradicted"),
        ("Dry cough.", "contradicted"),
        ("Denies chills.", "supported"),
        ("Denies dry cough.", "supported"),
    ]:
        assert one_claim("History of Present Illness", claim, review)[1]["label"] == label, claim


def test_family_and_social_history_attributes_only_a_statement_that_names_a_relative():
    history = {
        "history": [
            {
                "id": "fh",
                "text": "Family History: Possible asthma in uncle. No known history of epilepsy.",
                "source": "chart",
            }
        ]
    }
    for heading, claim, label, code in [
        ("Family and Social History", "Possible asthma in uncle.", "supported", "term_match"),
        ("Family and Social History", "No known history of epilepsy.", "supported", "term_match"),
        ("Past Medical History", "Possible asthma in uncle.", "supported", "term_match"),
        ("Past Medical History", "Asthma.", "contradicted", "experiencer_conflict"),
    ]:
        verdict = one_claim(heading, claim, history)[1]
        assert (verdict["label"], verdict["detail_code"]) == (label, code), (heading, claim)


def test_a_no_known_allergies_row_is_an_allergy_status_not_an_allergen():
    pools = nv.defaultdict(list)
    nv._ingest_allergy_record(pools, {"items": [{"name": "No known allergies or adverse reactions"}]}, "chart")
    assert [(a["polarity"], a["names"]) for a in pools["allergies"]] == [("negative", [])]
    assert one_claim("Allergies", "No known drug allergies.", pools)[1]["detail_code"] == "nkda_match"
    assert one_claim("Allergies", "Allergic to penicillin.", pools)[1]["detail_code"] == "allergen_vs_nkda_record"


def test_a_one_letter_result_row_is_not_a_test_name_in_a_statement():
    evidence = nv.defaultdict(list)
    for i, (name, value, unit) in enumerate(
        [("Potassium", "3.1", "mmol/L"), ("L", "27", ""), ("Fictional Panel X", "7", "")]
    ):
        nv._ingest_chart_record(
            evidence, {"name": name, "value_raw": value, "unit_raw": unit, "flag_raw": ""}, f"visible:{i}", "ed_results"
        )
    assert [cid for cid, _ in nv._lab_name_patterns(evidence)] == ["name:fictional panel x"]
    for claim, code in [
        ("Potassium 3.1 mmol/L", "measurement_value_match"),
        ("Potassium 4.1 mmol/L (L)", "measurement_value_mismatch"),
        ("Fictional panel X 7", "measurement_value_match"),
    ]:
        assert one_claim("Results", claim, evidence)[1]["detail_code"] == code, claim


def test_the_checklist_reads_a_finding_noted_after_a_negated_list_as_present():
    gold = [
        {
            "key_fact_id": "k",
            "type": "examination_finding",
            "section": "O",
            "text": "Left knee bruise",
            "importance": "must",
        }
    ]
    score, _ = one_claim("Physical Examination", "No wheeze, left knee bruise noted", {}, gold=gold)
    assert score["checklist_verdicts"][0]["label"] == "covered"
    score, _ = one_claim("Physical Examination", "No wheeze or left knee bruise", {}, gold=gold)
    assert score["checklist_verdicts"][0]["label"] == "contradicted"
