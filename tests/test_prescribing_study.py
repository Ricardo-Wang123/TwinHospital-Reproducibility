import json
from copy import deepcopy
from pathlib import Path

import pytest

from handoff import rx_scores, rx_study
from sandbox.experiments.linked import prescribing_trial as trial
from sandbox.experiments.linked.clinical import LinkedEncounterRunner, _Execution
from sandbox.experiments.linked.formulary_search import FormularyDirectory
from sandbox.experiments.linked.run_batch import file_sha256
from test_medication_names import RecordedRole, RecordedHIS, catalogue, name_case


def save(path, value):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(value))


class FixturePhysician(RecordedRole):
    def respond(self, observation):
        action = observation['action']
        if observation.get('names_only_response') and action in {
            'sign_medication_names',
            'propose_medication_names',
        }:
            if 'EXAMPLEMED' not in observation['available_medication_names']:
                return {'action': 'search_formulary', 'queries': ['EXAMPLEMED'], 'offset': 0}
            return {'action': action, 'medication_names': ['EXAMPLEMED']}
        return super().respond(observation)


class FixtureRoles:
    def session(self, scope, role, family):
        actor = FixturePhysician(role, family)
        actor.model_name = trial.MODEL
        return actor


def test_single_checkpoint_profile_and_seed(tmp_path):
    template = Path(__file__).resolve().parents[1] / 'simulator/config/provider.ollama.example.json'
    assert trial.SEEDS == (17,) and trial.INTAKE_SEED == 101
    for seed in trial.SEEDS:
        profile = rx_study.load_profile(template, seed)
        assert profile['role_model'] == trial.MODEL
        assert set(profile['tool_models'].values()) == {trial.MODEL}
        model_settings = profile['generation_policy']['models']
        assert list(model_settings) == [trial.MODEL]
        assert model_settings[trial.MODEL]['request_parameters']['seed'] == seed
        rx_study.frozen_profile(tmp_path, profile, 'fixture-immutable-digest')
    with pytest.raises(ValueError):
        rx_study.frozen_profile(tmp_path, profile, 'different-digest')


def test_agreement_and_repeatability_are_independent():
    reference = {'a', 'b'}
    observed = [['a', 'b'], ['a', 'c'], ['a', 'b']]
    values = rx_scores.patient_scores(observed, reference)
    assert values['recall'] == pytest.approx(5 / 6)
    assert values['exact'] == pytest.approx(2 / 3)
    assert values['repeat_disagreement'] == pytest.approx(4 / 9)
    for signed, category in [
        (['a'], 'omission_only'),
        (['a', 'b', 'c'], 'addition_only'),
        (['A', 'B'], 'exact'),
        (['A', 'x'], 'omission_and_addition'),
    ]:
        assert rx_scores.compare(signed, reference)['category'] == category
    stable = rx_scores.patient_scores([['c'], ['c'], ['c']], reference)
    assert stable['recall'] == 0 and stable['repeat_disagreement'] == 0


def test_explicit_no_drug_and_insufficient_evidence_survive_sheet_import(tmp_path):
    from openpyxl import Workbook
    from handoff.physician_sheet import read_answers
    from handoff.rx_scores import compare
    workbook = Workbook()
    worksheet = workbook.active
    worksheet.title = '最终用药'
    worksheet.append(['病例编号', '最终用药（填写）'])
    worksheet.append(['fictional-a', '无需用药'])
    worksheet.append(['fictional-b', '资料不足'])
    worksheet.append(['fictional-c', 'Example Brand、Example, Product'])
    file = tmp_path / 'review.xlsx'
    workbook.save(file)
    labels = read_answers(file)
    assert labels['fictional-a'] == {'medication_names': []}
    assert labels['fictional-b'] == {'status': 'insufficient_evidence'}
    assert labels['fictional-c']['medication_names'] == ['Example Brand', 'Example, Product']
    assert compare(['Example Brand'], set())['category'] == 'addition_only'
    assert compare(['Example Brand'], set())['recall'] is None
    worksheet.append(['fictional-d', None])
    workbook.save(file)
    with pytest.raises(ValueError, match='No finalized'):
        read_answers(file)


def test_and_requires_each_group_and_or_accepts_one_drug():
    from handoff.prescription_reference import PrescriptionReference
    from handoff.medication_name_results import compare_names

    catalogue = {'alpha', 'beta', 'gamma', 'delta', 'long and compound (sr)'}
    for expression in ('alpha and beta or gamma', 'ALPHA、(BETA or GAMMA)',
                       'beta OR gamma AND alpha', 'alpha\nbeta or gamma'):
        rule = PrescriptionReference.from_expression(expression, catalogue)
        assert rule.compare(['Alpha', 'Beta'])['category'] == 'exact'
        assert rule.compare(['gamma', 'ALPHA'])['category'] == 'exact'
        assert rule.compare(['alpha'])['recall'] == 0.5
        assert rule.compare(['beta'])['missing'] == ['alpha']
        assert rule.compare(['beta', 'delta'])['category'] == 'omission_and_addition'
        both = rule.compare(['alpha', 'beta', 'gamma'])
        assert both['category'] == 'addition_only' and both['precision'] == pytest.approx(2 / 3)
        assert compare_names(['alpha', 'gamma'], {'medication_expression': expression}, catalogue)['exact_match']
        repeated = rx_scores.patient_scores([['Alpha', 'Beta'], ['ALPHA', 'BETA'], ['alpha', 'gamma']], rule)
        assert repeated['exact'] == 1 and repeated['repeat_disagreement'] == pytest.approx(4 / 9)
    compound = PrescriptionReference.from_expression('long and compound (SR) and beta or gamma or delta', catalogue)
    assert compound.compare(['LONG AND COMPOUND (SR)', 'delta'])['category'] == 'exact'
    fixed = PrescriptionReference.fixed(['Alpha', 'ALPHA'])
    assert fixed.compare(['alpha', 'ALPHA'])['precision'] == 1
    for text in ('alpha or outside', 'alpha and', 'or alpha', 'alpha and (beta or gamma'):
        with pytest.raises(ValueError):
            PrescriptionReference.from_expression(text, catalogue)


def test_single_round_schedule_and_archived_score_only(tmp_path):
    spec = {'protocol': trial.PROTOCOL, 'conditions': list(trial.CONDITIONS), 'seeds': [17],
            'report_seed': trial.INTAKE_SEED, 'cases': [{'case_id': str(i)} for i in range(100)]}
    assignments = [(c['case_id'], w, seed) for c, w, seed in rx_study.assignment_ids(spec)]
    assert len(set(assignments)) == len(assignments) == 900
    assert {seed for _, _, seed in assignments} == {17}
    legacy = {**spec, 'protocol': trial.LEGACY_PROTOCOL, 'seeds': [17, 43, 89]}
    assert len(list(rx_study.assignment_ids(legacy))) == 2700
    with pytest.raises(ValueError, match='seeds or workflows'):
        list(rx_study.assignment_ids({**spec, 'seeds': legacy['seeds']}))
    save(tmp_path / 'plan.json', legacy)
    with pytest.raises(ValueError, match='archived'):
        rx_study.main(['intake', '--study', str(tmp_path), '--profile', 'never-opened'])
    with pytest.raises(ValueError, match='seed 17'):
        trial.run_encounter(None, {}, 'unused', 'A1-B1', 43)


def test_all_nine_workflows_one_round_with_native_receipt_fixture(tmp_path):
    source_directory = catalogue()
    source_directory['official_names'].append('Alternate Fixture')
    source_directory['products'].append({
        **source_directory['products'][0], 'name': 'Alternate Fixture', 'drug_code': 'MIM-alternate',
    })
    directory = FormularyDirectory(source_directory)
    case = name_case(directory)
    case_path = tmp_path / 'inputs/cases/example.json'
    save(case_path, case)
    save(case_path.parent.parent / 'formulary_directory.json', source_directory)
    spec = {
        'protocol': trial.PROTOCOL,
        'conditions': list(trial.CONDITIONS),
        'report_seed': trial.INTAKE_SEED,
        'cases': [
            {
                'case_id': 'example',
                'group': 'copd',
                'formulary': directory.descriptor,
                'sha256': file_sha256(case_path),
                'path': str(case_path),
            }
        ],
        'seeds': list(trial.SEEDS),
        'implementation': 'fixture-implementation',
    }
    save(tmp_path / 'profile.json', {'model': trial.MODEL, 'revision': 'fixture-revision'})

    def new_runner():
        return LinkedEncounterRunner(
            FixtureRoles(),
            RecordedHIS(),
            medication_directory=directory,
            close_prescription_loop=True,
            medication_names_only=True,
            shared_intake_directory=tmp_path / 'intake',
        )

    prep = _Execution(new_runner(), case, 'common-intake', 'intake')
    prep.prepare_shared_intake('tool_a')
    save(
        tmp_path / 'preparation/example/intake' / str(trial.INTAKE_SEED) / 'identity.json',
        {'run_id': 'common-intake'},
    )
    report_hash = rx_study.require_report(tmp_path, case)
    restricted_reference = tmp_path / 'source-reference.private.json'
    save(
        restricted_reference,
        {'example': {'medication_evidence': {'principal': {'ed_orders': [{'drug': ['EXAMPLEMED']}]}}}},
    )
    spec['historical_reference_sha256'] = file_sha256(restricted_reference)
    for row, workflow, seed in rx_study.assignment_ids(spec):
        rid = f'fixture-{workflow}-{seed}'
        report = report_hash if workflow[1] != '1' else None
        run = trial.run_encounter(new_runner(), case, rid, workflow, seed, report)
        assert run['status'] == 'completed', (workflow, run.get('failure_reason'))
        assert run['native_complete'] and trial.verify(run)['medication_names'] == ['EXAMPLEMED']
        unit = tmp_path / 'runs/example' / workflow / str(seed)
        save(
            unit / 'identity.json',
            {
                'run_id': rid,
                'assignment': {
                    'model': trial.MODEL,
                    'revision': 'fixture-revision',
                    'case_hash': row['sha256'],
                    'plan': spec['implementation'],
                    'condition': workflow,
                    'seed': seed,
                    'report_hash': report,
                },
            },
        )
        save(unit / 'result.json', run)
    output = tmp_path / 'scores'
    counts = rx_scores.score(tmp_path, spec, restricted_reference, output)
    assert counts == {
        'status': 'complete',
        'patients': 1,
        'planned': 9,
        'verified': 9,
        'reference_fully_selectable_cases': 1,
    }
    report = rx_study.read(output / 'summary.json')
    assert len(report['cells']) == 9 and len(report['paired_differences']) == 18
    assert report['encounter_seeds'] == [17] and report['assignments_per_patient'] == 9
    for cell in report['cells'].values():
        assert cell['scored_patients'] == 1 and 'complete_triplets' not in cell
        assert set(cell['full_reference']) == {'recall', 'precision', *rx_scores.CATEGORIES}
    assert all(set(contrast['effects']) == {'recall', 'exact'} for contrast in report['paired_differences'].values())
    assert all(cell['full_reference']['exact'] == 1 for cell in report['cells'].values())
    # The evaluator reuses the same issued records under two independent references.
    # A lowercased alternative set evaluates the same native receipts.
    from openpyxl import Workbook
    sheet_path = tmp_path / 'physician.xlsx'
    book = Workbook()
    book.active.title = '最终用药'
    book.active.append(['病例编号', '最终用药（填写）'])
    book.active.append(['example', 'examplemed or alternate fixture'])
    book.save(sheet_path)
    spec['primary_reference'] = 'clinician'
    rx_scores.clinician_reference(tmp_path, spec, sheet_path, seal=True)
    rx_scores.score(tmp_path, spec, sheet_path, tmp_path / 'physician-scores')
    primary = rx_study.read(tmp_path / 'physician-scores/summary.json')
    assert primary['reference_kind'] == 'clinician_primary'
    assert primary['reference_cases_with_alternatives'] == 1
    assert primary['signed_readback_sha256'] == report['signed_readback_sha256']
    assert all(cell['full_reference']['exact'] == 1 for cell in primary['cells'].values())
    book.active['B2'] = 'examplemed and alternate fixture'
    separate_reference = tmp_path / 'both.xlsx'
    book.save(separate_reference)
    rx_scores.score(tmp_path, spec, separate_reference, tmp_path / 'both-required', secondary_reference=True)
    both = rx_study.read(tmp_path / 'both-required/summary.json')
    assert both['signed_readback_sha256'] == primary['signed_readback_sha256']
    assert all(cell['full_reference']['omission_only'] == 1 for cell in both['cells'].values())
    with pytest.raises(ValueError, match='separate output'):
        rx_scores.score(tmp_path, spec, sheet_path, output)
    book.active['B2'] = 'unknown spelling'
    book.save(sheet_path)
    with pytest.raises(ValueError, match='outside'):
        rx_scores.clinician_reference(tmp_path, spec, sheet_path, seal=True)
    damaged = deepcopy(run)
    sig = next(c for c in damaged['calls'] if c['response']['action'] == 'sign_medication_names')
    sig['model_name'] = 'unplanned-checkpoint'
    with pytest.raises(Exception, match='mixed model routing'):
        trial.verify(damaged)
    (unit / 'result.json').unlink()
    result = rx_scores.score(tmp_path, spec, restricted_reference, output)
    assert result['verified'] == 8 and result['status'] == 'incomplete'
    assert rx_study.read(output / 'summary.json')['paired_differences'] == {}


def test_native_ollama_receives_one_checkpoint_and_the_assigned_seed(tmp_path, monkeypatch):
    import requests
    from sandbox.experiments.linked.provider import BudgetedTransport, BudgetLedger

    model_digest = '4' * 64
    observed = []

    def response(payload):
        reply = requests.Response()
        reply.status_code = 200
        reply._content = json.dumps(payload).encode()
        return reply

    def listed(session, url, **kwargs):
        assert url == 'http://127.0.0.1:11434/api/tags'
        return response({'models': [{'name': trial.MODEL, 'digest': model_digest}]})

    def generate(session, url, *, json, **kwargs):
        assert url == 'http://127.0.0.1:11434/api/chat'
        observed.append((json['model'], json['options']['seed']))
        return response(
            {
                'model': trial.MODEL,
                'message': {'role': 'assistant', 'content': '{"action":"report_read"}'},
                'prompt_eval_count': 80,
                'eval_count': 8,
                'done_reason': 'stop',
            }
        )

    monkeypatch.setattr(requests.Session, 'get', listed)
    monkeypatch.setattr(requests.Session, 'post', generate)
    template = Path(__file__).resolve().parents[1] / 'simulator/config/prescribing.gemma.json'
    roles = ('doctor', 'rx_ai', 'patient', 'preconsult_ai')
    for seed in (*trial.SEEDS, trial.INTAKE_SEED):
        profile = rx_study.load_profile(template, seed)
        assert rx_study.runtime_revision(profile, model_digest) == model_digest
        with pytest.raises(ValueError, match='differ'):
            rx_study.runtime_revision(profile, 'f' * 64)
        transport = BudgetedTransport(
            profile, BudgetLedger(tmp_path / 'budget.sqlite'), tmp_path / 'evidence', key='fixture-local'
        )
        for role in roles:
            transport.complete(
                [{'role': 'user', 'content': '{"action":"prepare_consultation"}'}],
                model=trial.MODEL,
                case_id='fictional',
                role=role,
                data_kind='synthetic_independent',
                config_id='A2-B2',
                run_id='fixture',
            )
    assert observed == [(trial.MODEL, seed) for seed in (*trial.SEEDS, trial.INTAKE_SEED) for _ in roles]


def test_cli_preparation_encounter_and_resume_with_real_camel(tmp_path, monkeypatch):
    from contextlib import nullcontext
    from sandbox.experiments.linked import fhir_his, native_his, protocol_his
    from sandbox.experiments.linked.provider import BudgetedTransport
    import itertools

    directory = FormularyDirectory(catalogue())
    case = dict(
        name_case(directory),
        data_kind='synthetic_independent',
        provenance={'source_dataset': None, 'uses_patient_records': False},
    )
    pack = tmp_path / 'pack'
    study = tmp_path / 'study'
    save(pack / 'cases/example.json', case)
    save(pack / 'formulary_directory.json', catalogue())
    save(pack / 'catalog.json', {'MIM-2': {}})
    save(
        pack / 'manifest.json',
        {
            'cases': [
                {
                    'case_id': 'example',
                    'patient_key': 'example',
                    'group': 'copd',
                    'path': 'cases/example.json',
                }
            ]
        },
    )
    save(
        pack / 'reference.private.json',
        {'example': {'medication_evidence': {'principal': {'ed_orders': [{'drug': ['EXAMPLEMED']}]}}}},
    )
    ticket = itertools.count()
    provider_calls = []

    def infer(self, messages, *, model, case_id, role, **kwargs):
        observation = json.loads(next(m['content'] for m in reversed(messages) if m['role'] == 'user'))
        answer = FixturePhysician(role, None).respond(observation)
        provider_calls.append((role, observation['action']))
        envelope = {
            'id': 'test',
            'object': 'chat.completion',
            'created': 1,
            'model': model,
            'choices': [
                {
                    'index': 0,
                    'finish_reason': 'stop',
                    'message': {'role': 'assistant', 'content': json.dumps(answer)},
                }
            ],
            'usage': {'prompt_tokens': 30, 'completion_tokens': 20, 'total_tokens': 50},
        }
        return envelope, 'unit-' + str(next(ticket))

    monkeypatch.setattr(BudgetedTransport, 'complete', infer)
    monkeypatch.setattr(rx_study, 'runtime_revision', lambda *unused: '4' * 64)
    monkeypatch.setattr(native_his, 'NativeOpenHISPort', lambda *args, **kwargs: RecordedHIS())
    monkeypatch.setattr(protocol_his, 'PaperProtocolPort', lambda native: native)
    monkeypatch.setattr(fhir_his, 'fhir_workflow', lambda native, **kwargs: nullcontext(native))
    template = Path(__file__).resolve().parents[1] / 'simulator/config/prescribing.gemma.json'
    rx_study.main(['plan', '--pilot', '--pack', str(pack), '--study', str(study)])
    common = ['--profile', str(template), '--study', str(study)]
    rx_study.main(['intake', *common])
    chosen = [
        'run',
        *common,
        '--condition',
        'A3-B3',
        '--seed',
        '17',
        '--credentials',
        str(tmp_path / 'mock-credentials'),
    ]
    rx_study.main(chosen)
    rx_study.main(
        [
            'score',
            '--comparison',
            'mimic',
            '--study',
            str(study),
            '--reference',
            str(pack / 'reference.private.json'),
            '--output',
            str(study / 'scores'),
        ]
    )
    assert rx_study.read(study / 'scores/summary.json')['verified'] == 1
    assert ('rx_ai', 'propose_medication_names') in provider_calls
    completed = list(provider_calls)
    rx_study.main(chosen)
    rx_study.main(['intake', *common])
    assert completed == provider_calls
