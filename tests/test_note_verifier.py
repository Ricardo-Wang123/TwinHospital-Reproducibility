"""Lightweight NME-aligned note verification (document_fact_verification_v3) on fictional fixtures only."""

from copy import deepcopy
import json
import stat

import pytest

from sandbox.experiments.linked import note_verifier as nv, soap_visit
from sandbox.experiments.linked.formulary_search import FormularyDirectory
from sandbox.experiments.linked.linked_acceptance import linked_profiles
from test_medication_names import MODELS
from test_soap_visit import SoapActors, SoapRole, catalogue, soap_case, soap_runner


def _rich_fictional_case(directory):
    case = soap_case(directory)
    case['patient_initial']['patient_facts'] = [
        {'fact_id': 'dyspnea', 'topic': 'reported_symptom', 'status': 'reported',
         'value': 'Shortness of breath for three days', 'source_refs': ['src_aaaaaaaaaaaaaaaaaaaaaaaa']},
        {'fact_id': 'no_cp', 'topic': 'reported_symptom', 'status': 'denied',
         'value': 'Denies chest pain'},
        {'fact_id': 'allergy', 'topic': 'allergy_history', 'status': 'reported',
         'value': 'Allergic to Penicillin (rash)', 'allergens': [{'name': 'Penicillin', 'reaction': 'rash'}]},
        {'fact_id': 'home_med', 'topic': 'home_medication', 'status': 'reported',
         'value': 'Takes Tiotropium 18 mcg daily at home'},
    ]
    case['his_initial']['allergy_record'] = {
        'status': 'allergy_reported', 'items': [{'name': 'Penicillin', 'reaction': 'rash'}]}
    case['his_initial']['current_observations'] = [
        {'record_id': 'obs_' + '1' * 24, 'name': 'Heart rate', 'value_raw': '104', 'unit_raw': 'beats/min',
         'status': 'final', 'available_at': 'physician_consultation', 'source_kind': 'Fixture triage',
         'time': {'recorded_offset_hours': 0.1}},
        {'record_id': 'obs_' + '2' * 24, 'name': 'Temperature', 'value_raw': '99.0', 'unit_raw': 'F',
         'status': 'final', 'available_at': 'physician_consultation', 'source_kind': 'Fixture triage',
         'time': {'recorded_offset_hours': 0.1}},
        {'record_id': 'obs_' + '3' * 24, 'name': 'Blood pressure', 'value_raw': '148/86', 'unit_raw': 'mmHg',
         'status': 'final', 'available_at': 'physician_consultation', 'source_kind': 'Fixture triage',
         'time': {'recorded_offset_hours': 0.1}},
    ]
    case['his_initial']['ed_diagnostic_reports'] = [
        {'record_id': 'obs_' + '4' * 24, 'name': 'Lactate', 'value_raw': '1.0', 'unit_raw': 'mmol/L',
         'status': 'final', 'available_at': 'presentation', 'source_kind': 'Fixture laboratory',
         'time': {'recorded_offset_hours': 0.1}},
    ]
    case['his_initial']['ed_workup'] = [
        {'kind': 'ed_diagnostic_finding', 'display': 'Diffuse expiratory wheezes bilaterally',
         'status': 'documented', 'source_kind': 'Fixture exam', 'source_ref': 'src_' + 'f' * 24},
        {'kind': 'ed_collateral_history', 'display': 'Prior history: COPD and hypertension',
         'status': 'documented', 'source_kind': 'Fixture hx', 'source_ref': 'src_' + 'e' * 24},
    ]
    return case


def _clean_sections():
    return {
        'Subjective': {
            'Chief Complaint': ['Shortness of breath'],
            'History of Present Illness': ['Shortness of breath for three days', 'Denies chest pain'],
            'Past Medical History': ['COPD', 'Hypertension'],
            'Medications': ['Tiotropium 18 mcg daily'],
            'Allergies': ['Penicillin (rash)'],
            'Family and Social History': ['none recorded'],
        },
        'Objective': {
            'Vital Signs': ['Heart rate 104 bpm', 'Temperature 37.2 C', 'Blood pressure 148/86 mmHg'],
            'Physical Examination': ['Diffuse expiratory wheezes bilaterally'],
            'Results': ['Lactate 1.0 mmol/L', 'ECG: fixture rhythm'],
        },
        'Assessment': 'Acute exacerbation of COPD based on dyspnea and wheezing.',
    }


def _gold_key_facts():
    return [
        {'key_fact_id': 'K-cc', 'type': 'complaint', 'section': 'S', 'text': 'Shortness of breath', 'importance': 'must'},
        {'key_fact_id': 'K-hx', 'type': 'history', 'section': 'S', 'text': 'COPD (patient, current)', 'importance': 'must'},
        {'key_fact_id': 'K-alg', 'type': 'allergy', 'section': 'S', 'text': 'Penicillins', 'importance': 'must'},
        {'key_fact_id': 'K-med', 'type': 'home_medication', 'section': 'S', 'text': 'Tiotropium Bromide 18 mcg',
         'importance': 'should'},
        {'key_fact_id': 'K-hr', 'type': 'vital_sign', 'section': 'O', 'part': 'heart_rate',
         'text': 'Heart rate 104', 'importance': 'must'},
        {'key_fact_id': 'K-temp', 'type': 'vital_sign', 'section': 'O', 'part': 'temperature',
         'text': 'Temperature 99.0 °F', 'importance': 'should'},
        {'key_fact_id': 'K-exam', 'type': 'examination_finding', 'section': 'O',
         'text': 'Diffuse expiratory wheezes bilaterally', 'importance': 'must'},
    ]


class RichNoteRole(SoapRole):
    def __init__(self, role, family, *, sections=None, revise_to=None):
        super().__init__(role, family)
        self.custom_sections = sections
        self.revise_to = revise_to

    def respond(self, observation):
        action = observation['action']
        if action == 'answer':
            ids = [f['fact_id'] for f in observation['patient_memory']['patient_facts']]
            return {'action': 'answer', 'expressed_fact_ids': ids, 'unanswered': False}
        if action == 'document':
            return {'action': 'draft', 'content': {'sections': deepcopy(self.custom_sections or _clean_sections()),
                                                   'source_sequences': []}}
        if action == 'finalize_note' and self.revise_to is not None:
            return {'decision': 'revise', 'reason': 'Fixed omission at review', 'finalized': True,
                    'content': {'sections': deepcopy(self.revise_to), 'source_sequences': []}}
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
    profiles, _ = linked_profiles(MODELS['tool_models'], factorial=True, scenario_design='emergency-v2')
    label, conditions = list(profiles.items())[workflow_index]
    runner = soap_runner(tmp_path / label, directory=directory, actors=RichActors(sections=sections, revise_to=revise_to))
    run = runner.run_case(case, run_id=f'v3:{label}', **conditions)
    assert run['status'] == 'completed', run.get('failure_reason')
    return run, case


def test_clean_note_scores_full_support_and_zero_omission_with_fahrenheit_to_celsius_conversion(tmp_path):
    run, case = _run_v2_encounter(tmp_path)
    result = nv.verify_encounter(run, key_facts=_gold_key_facts(), case=case)
    assert result['policy'] == nv.POLICY
    assert result['commit_drift'] == []
    signed = result['versions']['signed']
    # Temperature 99.0 F == 37.22 C matches "Temperature 37.2 C" within tolerance!
    assert signed['must_omitted'] == 0 and signed['must_omission_rate'] == 0.0
    assert signed['should_omitted'] == 0 and signed['contradicted'] == 0
    assert signed['invented'] == 0 and signed['support_rate'] == 1.0
    assert signed['high_severity_errors'] == 0


def test_all_five_synthetic_error_injections_are_detected(tmp_path):
    run, case = _run_v2_encounter(tmp_path)
    validation = nv.validate_with_error_injection(run, key_facts=_gold_key_facts(), case=case)
    assert validation['total_types'] == 5
    for error_type, row in validation['detections'].items():
        assert row['detected'] is True, (error_type, row)
    assert validation['detected_count'] == 5


def test_family_history_and_negation_flips_are_distinguished_accurately():
    evidence = {
        'history': [{'id': 'hx:dm', 'text': 'Mother has diabetes', 'source': 'chart'}],
        'patient_facts': [{'id': 'pt:no_cp', 'text': 'Denies chest pain', 'polarity': 'negative', 'source': 'dialogue'}],
    }
    wrong_experiencer = {
        'sections': {
            'Subjective': {**{h: ['none recorded'] for h in soap_visit.SUBJECTIVE},
                           'Past Medical History': ['Patient has diabetes'],
                           'History of Present Illness': ['Reports chest pain']},
            'Objective': {h: ['none recorded'] for h in soap_visit.OBJECTIVE},
            'Assessment': 'Fixture assessment.',
        }
    }
    scored = nv.verify_note_version(wrong_experiencer, evidence, key_facts=[
        {'key_fact_id': 'K-fh', 'type': 'history', 'section': 'S', 'subject': 'family',
         'text': 'Diabetes (family: mother)', 'importance': 'must'},
    ])
    by_heading = {v['heading']: v for v in scored['statement_verdicts']}
    assert by_heading['Past Medical History']['label'] == 'contradicted'
    assert by_heading['History of Present Illness']['label'] == 'contradicted'
    assert by_heading['History of Present Illness']['high_severity'] is True
    # Patient PMH does not satisfy family history checklist item.
    assert scored['checklist_verdicts'][0]['label'] == 'omitted'


def test_unsupported_claim_distinguishes_visibility_leak_from_pure_invention(tmp_path):
    run, case = _run_v2_encounter(tmp_path)
    leaked_and_invented = _clean_sections()
    # Fixture closing finding is in case['his_initial']['ed_closing_workup'] (withheld from writer!).
    leaked_and_invented['Objective']['Results'].append('Fixture closing finding')
    leaked_and_invented['Objective']['Physical Examination'].append('Janeway lesions on palms')
    registry = nv.build_evidence_registry(run, case=case)
    scored = nv.verify_note_version({'sections': leaked_and_invented}, registry['confirmed'],
                                    version_label='leak_test', full_case_pools=registry['full_case'])
    by_claim = {s['id']: s['text'] for s in nv.extract_statements({'sections': leaked_and_invented}, version_label='leak_test')}
    verdicts = {by_claim[v['claim']]: v for v in scored['statement_verdicts']}
    assert verdicts['Fixture closing finding']['label'] == 'unsupported'
    assert verdicts['Fixture closing finding']['full_record_status'] == 'present_not_visible'
    assert verdicts['Janeway lesions on palms']['label'] == 'unsupported'
    assert verdicts['Janeway lesions on palms']['full_record_status'] == 'absent_invented'
    assert scored['boundary_leaks'] == 1 and scored['invented'] == 1


def test_commit_drift_flags_changed_disposition_and_omitted_order(tmp_path):
    run, _ = _run_v2_encounter(tmp_path)
    broken = deepcopy(run)
    broken['artifacts']['attested_note']['content']['text'] = (
        broken['artifacts']['attested_note']['content']['text']
        .replace('ED disposition: admit', 'ED disposition: discharge')
        .replace('EXAMPLEMED', 'OtherDrug'))
    drifts = nv.check_commit_drift(broken)
    kinds = {d['kind'] for d in drifts}
    assert {'changed_disposition', 'omitted_order_name'} <= kinds


def test_provenance_traces_writer_omission_and_physician_review_correction(tmp_path):
    draft_missing_allergy = _clean_sections()
    draft_missing_allergy['Subjective']['Allergies'] = ['none recorded']
    run, case = _run_v2_encounter(tmp_path, sections=draft_missing_allergy, revise_to=_clean_sections())
    result = nv.verify_encounter(run, key_facts=_gold_key_facts(), case=case)
    draft_alg = next(v for v in result['versions']['draft']['checklist_verdicts'] if v['key_fact_id'] == 'K-alg')
    conf_alg = next(v for v in result['versions']['confirmed']['checklist_verdicts'] if v['key_fact_id'] == 'K-alg')
    assert draft_alg['label'] == 'omitted'
    assert draft_alg['provenance']['corrected_at_review'] is True
    assert draft_alg['provenance']['responsible_step'] == 'physician_review_correction'
    assert conf_alg['label'] == 'covered'


def test_independent_judge_check_and_deduplication_cache(tmp_path):
    with pytest.raises(ValueError, match='must differ from the studied models'):
        nv.require_independent_judge_model('fixture-role', MODELS)
    with pytest.raises(ValueError, match='must differ from the studied models'):
        nv.require_independent_judge_model('fixture-tool', MODELS)
    nv.require_independent_judge_model('independent-judge-model', MODELS)

    def fake_judge(mode, payload):
        return {'label': 'covered' if mode == 'checklist' else 'supported', 'matched': ['model'], 'detail': 'paraphrase'}

    cache = nv.JudgeCache(fake_judge)
    run, case = _run_v2_encounter(tmp_path)
    paraphrase_facts = [{'key_fact_id': 'K-para', 'type': 'examination_finding', 'section': 'O',
                         'text': 'Audible bronchospasm throughout lung fields', 'importance': 'must'}]
    first = nv.verify_encounter(run, key_facts=paraphrase_facts, case=case, judge_cache=cache)
    calls_after_first = cache.calls
    assert calls_after_first >= 1
    assert first['versions']['signed']['checklist_verdicts'][0]['method'] == 'model'
    assert first['versions']['signed']['checklist_verdicts'][0]['label'] == 'covered'
    # Second identical encounter reuses cached judgments without invoking the judge again.
    nv.verify_encounter(run, key_facts=paraphrase_facts, case=case, judge_cache=cache)
    assert cache.calls == calls_after_first and cache.cache_hits > 0


def test_cli_writes_private_output_and_prints_counts_only(tmp_path, capsys):
    run, _ = _run_v2_encounter(tmp_path)
    run_path = tmp_path / 'trace' / 'run.json'
    run_path.parent.mkdir(parents=True)
    run_path.write_text(json.dumps(run), encoding='utf-8')
    kf_path = tmp_path / 'key_facts.json'
    kf_path.write_text(json.dumps({'cases': {run['case_id']: {'key_facts': _gold_key_facts()}}}), encoding='utf-8')
    out_path = tmp_path / 'private_out' / 'verdicts.json'
    nv.main([str(run_path), '--key-facts', str(kf_path), '--output', str(out_path)])
    printed = capsys.readouterr().out
    summary = json.loads(printed)
    assert summary['policy'] == nv.POLICY and summary['encounters'] == 1
    assert summary['by_version']['signed']['must_omission_rate'] == 0.0
    assert 'Penicillin' not in printed and 'Tiotropium' not in printed and 'wheezes' not in printed
    assert stat.S_IMODE(out_path.stat().st_mode) == 0o600
