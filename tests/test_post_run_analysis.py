"""Post-run analysis of the server study, on fictional fixtures only."""

from collections import Counter
from itertools import product
import json
import random
import stat

import pytest

from handoff import post_run_analysis as pra
from handoff.ed_metrics import medication_name_paired_contrasts
from sandbox.experiments.linked import note_verifier as nv, scenario_design
from test_note_verifier import _run_v2_encounter
from test_timeline import final_lineage

PROFILES = {'-'.join(flows): {'conditions': {task: {'workflow': flow}
                                             for task, flow in zip(scenario_design.WORKFLOWS, flows)}}
            for flows in product(*scenario_design.WORKFLOWS.values())}
CONDITIONS = {config_id: {task: c['workflow'] for task, c in profile['conditions'].items()}
              for config_id, profile in PROFILES.items()}
PRIMARY_METRICS = {task: (metric,) for _, task, metric in pra.PRIMARY}


def fictional_rows(cases=8, seed=7):
    rng = random.Random(seed)
    rows = []
    for n in range(cases):
        for config_id in PROFILES:
            match = rng.random() < 0.6
            rows.append({'case_id': f'fictional-{n}', 'group': ('copd', 'uti')[n % 2], 'config_id': config_id,
                         'status': 'completed',
                         'initial_ed_diagnosis': {
                             'status': 'scored', 'group_match': match,
                             'reference': {'code': 'J44.1', 'system': 'ICD-10-CM'},
                             'initial_primary': {'code': 'J44.1' if match else 'N39.0', 'system': 'ICD-10-CM'}},
                         'primary_problem_ingredient_comparison': {
                             'exact_match': False, 'recall': rng.choice((0.0, 0.5, 1.0)),
                             'precision': rng.choice((0.5, 1.0)), 'additional': []}})
    return rows


def test_primary_contrasts_match_the_registered_report_and_take_every_interval_from_the_same_draws():
    rows = fictional_rows()
    groups = {row['case_id']: row['group'] for row in rows}
    values = pra.assignment_values(rows, {'final': []}, {})
    alphas = (pra.ALPHA, pra.ALPHA / pra.PRIMARY_FAMILY)
    primary = pra.contrasts(values, CONDITIONS, groups, PRIMARY_METRICS, primary_only=True, alphas=alphas)
    report = {'medication_names': {'paired_contrasts': medication_name_paired_contrasts(rows, PROFILES)}}
    assert pra.registered_check(primary, report) == {'status': 'identical', 'contrasts_checked': 4}
    for item in primary:
        if item['factor'] == 'B':  # no note scores: every block is missing
            assert item['ci_95'] is None and item['missing_blocks'] == item['planned_blocks'] == 72
            continue
        low, high = item['ci_95']
        assert item['ci_99.17'][0] <= low <= high <= item['ci_99.17'][1]
    # With equal group sizes, weighting groups equally changes nothing, so the same draws give the same interval.
    weighted = pra.contrasts(values, CONDITIONS, groups, PRIMARY_METRICS, primary_only=True, alphas=alphas,
                             weight_groups=True)
    for plain, equal in zip(primary, weighted):
        if plain['factor'] != 'B':
            assert equal['mean_difference'] == pytest.approx(plain['mean_difference'])
            assert equal['ci_99.17'] == pytest.approx(plain['ci_99.17'])


def test_the_s_o_rate_keeps_unresolved_statements_and_the_notes_step_marks_copied_evidence(tmp_path):
    note = {'statements': [
        {'soap': 'S', 'label': 'supported', 'detail_code': 'term_match', 'verbatim': True},
        {'soap': 'S', 'label': 'needs_judge', 'detail_code': 'partial_overlap', 'verbatim': False},
        {'soap': 'O', 'label': 'contradicted', 'detail_code': 'polarity_conflict', 'verbatim': False},
        {'soap': 'O', 'label': 'uncheckable', 'detail_code': 'generic_statement', 'verbatim': False},
        {'soap': 'O', 'label': 'uncheckable', 'detail_code': 'placeholder', 'verbatim': False},
        {'soap': 'A', 'label': 'supported', 'detail_code': 'term_match', 'verbatim': False}]}
    assert pra.note_measures(note) == {'so_support': 0.25, 'so_contradiction': 0.25, 'so_unresolved_share': 0.25,
                                       'so_support_resolved': 0.5, 'so_support_without_verbatim': 0.0}

    run, _ = _run_v2_encounter(tmp_path)
    evidence = next(item['text'] for item in nv._evidence_items(nv.build_evidence_registry(run)['confirmed'])
                    if len(item['text'].split()) >= 3)
    copied, invented = f'  {evidence.upper()}  ', 'Fictional finding seen nowhere else'
    content = run['artifacts']['attested_note']['content']
    content['sections']['Objective']['Physical Examination'] += [copied, invented]
    path = tmp_path / 'run.json'
    path.write_text(json.dumps(run))
    run_id, scored = pra.score_note({'run_id': run['run_id'], 'path': str(path)})
    texts = {s['id']: s['text'] for s in nv.extract_statements(content)}
    flags = {pra._normal(texts[s['claim']]): s['verbatim'] for s in scored['statements']}
    assert run_id == run['run_id'] and flags[pra._normal(copied)] is True and flags[pra._normal(invented)] is False


def test_losses_flag_arm_imbalance_and_the_exploratory_share_reads_the_primary_problem():
    rows = fictional_rows(cases=4)
    final = []
    for row in rows:
        workflows = CONDITIONS[row['config_id']]
        if row['case_id'] == 'fictional-0' and workflows['preconsult'] == 'report_during_consultation':
            row.update(status='failed', initial_ed_diagnosis={'status': 'missing_assessment'})
        analogue = row['case_id'] == 'fictional-1' and workflows['prescription'] == 'ai_first_prescribing'
        final.append({'case_id': row['case_id'], 'config_id': row['config_id'],
                      'problems': [{'code': 'N39.0', 'system': 'ICD-10-CM', 'primary': True},
                                   {'code': 'J44.1', 'system': 'http://hl7.org/fhir/sid/icd-10-cm', 'primary': False}],
                      'primary_prescribing': {'code': 'E11.65', 'system': 'ICD-10-CM', 'names': [
                          'Insulin Glargine 100 unit/mL' if analogue else 'Insulin Regular Human 100 unit/mL']}})
    selection = {'final': final, 'conditions': CONDITIONS, 'reruns': []}
    values = pra.assignment_values(rows, selection, {})
    assert {v['diagnosis_group_any_problem'] for v in values.values()} == {1.0}

    report = pra.losses(rows, values, CONDITIONS)
    gap = next(i for i in report['primary_imbalance'] if i['contrast'] == 'A3 - A1')
    assert gap['loss_share_difference'] == pytest.approx(9 / 36) and gap['over_two_points'] is True
    assert report['by_arm']['A3']['statuses'] == {'completed': 27, 'failed': 9}

    shares = pra.insulin_analogue_share(rows, selection, CONDITIONS)
    assert shares['C2'] == {'hyperglycemia_primary_runs': 33, 'insulin_analogue_runs': 9, 'share': 9 / 33}
    assert shares['C1']['insulin_analogue_runs'] == 0

    misses = pra.misses_by_case(values)
    assert misses['misses'] == sum(v['initial_diagnosis_group_match'] == 0 for v in values.values())
    assert sum(misses['cases_by_miss_count'].values()) == misses['cases_scored'] == 4


def test_select_keeps_each_final_trace_and_lists_the_reruns(tmp_path):
    _, last, cid, (old, _, post) = final_lineage(tmp_path)
    output = tmp_path / 'selection.json'
    counts = pra.select([last], output)
    selection = json.loads(output.read_bytes())
    assert stat.S_IMODE(output.stat().st_mode) == 0o600
    assert counts['coverage'] == {'final_assignments': 3, 'with_trace': 2, 'without_trace': 1}
    final = {e['run_id']: e for e in selection['final']}
    assert set(final) == {f'first:{cid}:{old}', f'last:{cid}:{post}__retry_2'}
    assert final[f'last:{cid}:{post}__retry_2']['recovered_in_batch'] == 'last'
    assert [(r['batch'], r['config_id']) for r in selection['reruns']] == [('last', post)]
    assert set(selection['conditions']) == {old, 'brief_to_note', post}


def test_review_samples_stratify_unresolved_statements_by_documentation_arm_and_are_reproducible():
    def statement(claim, label, code='term_match', soap='S'):
        return {'claim': claim, 'soap': soap, 'label': label, 'detail_code': code}

    selection = {'final': [{'run_id': f'r{n}', 'config_id': config_id} for n, config_id in enumerate(PROFILES)]}
    notes_v32 = {f'r{n}': {'statements': [
        statement('s1', 'needs_judge'), statement('s2', 'contradicted'), statement('s3', 'supported'),
        statement('s4', 'uncheckable', 'placeholder'), statement('a1', 'needs_judge', 'assessment_without_judge', 'A')]}
        for n in range(len(PROFILES))}
    notes_v31 = {run_id: {'statements': [statement('s1', 'needs_judge'), statement('s2', 'supported')]}
                 for run_id in notes_v32}
    sizes = {'unresolved_per_arm': 2, 'version_difference': 3, 'flagged': 1, 'unflagged': 1, 'assessment': 1}
    chosen = pra.review_samples(selection, notes_v32, notes_v31, CONDITIONS, sizes)
    assert chosen == pra.review_samples(selection, notes_v32, notes_v31, CONDITIONS, sizes)
    assert Counter(s for samples in chosen.values() for s in samples) == {
        'unresolved B1': 2, 'unresolved B2': 2, 'unresolved B3': 2, 'version_difference': 3, 'flagged': 1,
        'unflagged': 1, 'assessment': 1}
    assert all(claim == 's2' for (_, claim), samples in chosen.items() if 'version_difference' in samples)
    assert all(claim != 's4' for _, claim in chosen)


def test_the_review_workbook_names_no_arm_and_its_key_maps_every_item_back(tmp_path):
    from openpyxl import load_workbook
    run, _ = _run_v2_encounter(tmp_path)
    path = tmp_path / 'run.json'
    path.write_text(json.dumps(run))
    _, note = pra.score_note({'run_id': run['run_id'], 'path': str(path)})
    selection = {'final': [{'case_id': run['case_id'], 'run_id': run['run_id'], 'config_id': run['config_id'],
                            'path': str(path)}],
                 'conditions': {run['config_id']: {t: c['workflow'] for t, c in run['conditions'].items()}}}
    rows = [{'case_id': run['case_id'], 'config_id': run['config_id'], 'group': 'copd', 'status': 'completed',
             'initial_ed_diagnosis': {'status': 'scored', 'group_match': False,
                                      'reference': {'code': 'J44.1', 'system': 'ICD-10-CM'},
                                      'initial_primary': {'code': 'N39.0', 'system': 'ICD-10-CM'}}}]
    files = {}
    for name, payload in (('selection', selection), ('rows', rows), ('notes', {'policy': nv.POLICY, 'notes': {
            run['run_id']: note}})):
        files[name] = tmp_path / f'{name}.json'
        files[name].write_text(json.dumps(payload))
    counts = pra.review(files['selection'], files['notes'], files['notes'], files['rows'], tmp_path / 'review')
    key = json.loads((tmp_path / 'review' / 'review_key.private.json').read_bytes())
    assert counts['reference_cases'] == len(key['reference_cases']) == 1
    assert counts['statements'] == len(key['statements']) > 0
    cells = [str(cell) for sheet in load_workbook(tmp_path / 'review' / 'review.private.xlsx').worksheets
             for row in sheet.iter_rows(values_only=True) for cell in row if cell is not None]
    hidden = {run['config_id'], run['run_id'], *selection['conditions'][run['config_id']].values()}
    assert not any(secret in cell for cell in cells for secret in hidden)
