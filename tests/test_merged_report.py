"""Merged report over the parts of one ED medication-name comparison. Fictional fixtures only."""
from copy import deepcopy
import json

import pytest

from handoff import medication_name_results as results


class Directory:
    def __init__(self, descriptor):
        self.descriptor = descriptor


def part(cases, *, halts=None, recovery=None, descriptor=None, **spec_fields):
    spec = {'scenario_design': 'emergency-v2', 'code_hashes': {'clinical.py': 'h1'}, 'models': {'role_model': 'm'},
            'batch': f'part_{cases[0]}', 'cases': [{'case_id': case} for case in cases],
            'acceptance_source_patient_hashes': {case: 'x' for case in cases},
            'linked_acceptance': {'profiles': [{'label': 'A1-B1-C1'}], 'planned_unique_encounters': len(cases)},
            'native_observation': {'workflow_policy_hash': cases[0], 'observer': 'fixture'}, **spec_fields}
    return {'spec': spec, 'profiles': {}, 'directory': Directory(descriptor or {'sha256': 'catalogue'}),
            'reference_bytes': b'reference', 'medication_reference_bytes': None,
            'rows': {(case, 'cfg'): {'case_id': case, 'config_id': 'cfg', 'status': 'completed'} for case in cases},
            'halts': halts or {'status': 'observed', 'counts': {'model_output_format': {'halts': 1, 'dispatched': 3}}},
            'incidents': [{'case_id': case} for case in cases], 'recovery': recovery}


def test_parts_merge_rows_halts_incidents_and_lineages():
    lineage = {'batches': ['part_c', 'part_c_r1']}
    merged = results.merge_parts([part(['a', 'b']), part(['c'], recovery=lineage)], ['p1', 'p2'])
    assert sorted(merged['rows']) == [('a', 'cfg'), ('b', 'cfg'), ('c', 'cfg')]
    assert merged['halts']['status'] == 'observed' and len(merged['halts']['by_part']) == 2
    assert merged['halts']['counts'] == {'model_output_format': {'halts': 2, 'dispatched': 6}}
    assert [incident['case_id'] for incident in merged['incidents']] == ['a', 'b', 'c']
    assert merged['recovery'] == {'parts': [None, lineage]}
    assert merged['parts'] == [{'batch': 'p1', 'cases': 2, 'planned': 2}, {'batch': 'p2', 'cases': 1, 'planned': 1}]


def test_a_part_without_observed_halts_leaves_the_merged_counts_open():
    merged = results.merge_parts([part(['a']), part(['b'], halts={'status': 'not_recorded', 'counts': None})],
                                 ['p1', 'p2'])
    assert merged['halts']['status'] == 'not_recorded' and merged['halts']['counts'] is None


@pytest.mark.parametrize('change, field', [
    ({'code_hashes': {'clinical.py': 'h2'}}, 'code_hashes'),
    ({'models': {'role_model': 'other'}}, 'models'),
    ({'linked_acceptance': {'profiles': [{'label': 'A2-B2-C2'}], 'planned_unique_encounters': 1}},
     'linked_acceptance.profiles'),
    ({'native_observation': {'workflow_policy_hash': 'b', 'observer': 'other'}}, 'native_observation'),
])
def test_parts_that_differ_in_their_setup_are_refused(change, field):
    with pytest.raises(ValueError, match=f'Differs in: {field}$'):
        results.merge_parts([part(['a']), part(['b'], **change)], ['p1', 'p2'])


def test_parts_that_share_a_case_or_differ_in_catalogue_or_reference_are_refused():
    with pytest.raises(ValueError, match='more than one part'):
        results.merge_parts([part(['a', 'b']), part(['b'])], ['p1', 'p2'])
    with pytest.raises(ValueError, match='catalogue and references'):
        results.merge_parts([part(['a']), part(['b'], descriptor={'sha256': 'other'})], ['p1', 'p2'])
    other_reference = part(['b'])
    other_reference['reference_bytes'] = b'other'
    with pytest.raises(ValueError, match='catalogue and references'):
        results.merge_parts([part(['a']), other_reference], ['p1', 'p2'])
    with pytest.raises(ValueError, match='at least two parts'):
        results.merge_parts([part(['a'])], ['p1'])


def renamed(scored, old, new):
    """The same scored batch as if it had run a second fictional case."""
    copy = deepcopy(scored)
    copy['rows'] = {(new if case == old else case, config): json.loads(json.dumps(row).replace(f'"{old}"', f'"{new}"'))
                    for (case, config), row in scored['rows'].items()}
    copy['spec']['cases'] = [{**case, 'case_id': new} if case['case_id'] == old else case
                             for case in copy['spec']['cases']]
    return copy


def test_a_merged_report_counts_every_assignment_of_every_part_once(tmp_path):
    from test_emergency_v2 import run_two_drug_batch

    names = ['DrugPrimary', 'DrugSecondary', 'DrugAlt']
    base_catalogue = {
        'version': 'fixture', 'native_mapping_sha256': 'fixture', 'official_names': names,
        'official_formulary_codes': ['fixture'],
        'products': [{'drug_code': f'MIM-{i}', 'name': name, 'source_formulary_code': 'fixture'}
                     for i, name in enumerate(names)],
    }
    batch, case_rows, _ = run_two_drug_batch(tmp_path, base_catalogue)
    single = results.write_medication_name_report(batch, case_rows, None, tmp_path / 'single')
    first = results._assignment_rows(batch, case_rows, None)
    merged = results._write_report(results.merge_parts([first, renamed(first, 'example', 'example2')],
                                                       ['part1', 'part2']), tmp_path / 'merged')
    assert merged['planned'] == 2 * single['planned'] == 6
    assert merged['assignment_statuses'] == {status: 2 * n for status, n in single['assignment_statuses'].items()}
    assert merged['merged_parts'] == [{'batch': 'part1', 'cases': 1, 'planned': 3},
                                      {'batch': 'part2', 'cases': 1, 'planned': 3}]
    assert merged['initial_ed_diagnosis']['scored'] == 2 * single['initial_ed_diagnosis']['scored']
    [written] = (tmp_path / 'merged').glob('*/summary.json')
    assert json.loads(written.read_text(encoding='utf-8'))['merged_parts'] == merged['merged_parts']
    rows = json.loads(written.with_name('assignments.private.json').read_text(encoding='utf-8'))
    assert sorted({row['case_id'] for row in rows.values()} if isinstance(rows, dict)
                  else {row['case_id'] for row in rows}) == ['example', 'example2']
