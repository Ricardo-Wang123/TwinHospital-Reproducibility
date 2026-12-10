"""Ingredient and ingredient-route agreement of signed medication names, on fictional fixtures."""

from itertools import product
import json
from random import Random

import pytest

from handoff import prepare_synthetic_ed as fictional
from handoff.ed_metrics import medication_name_paired_contrasts
from handoff.medication_name_results import (INGREDIENT_RULE, IngredientIndex, compare_ingredients, compare_names,
                                             ingredient_index, route_class, write_medication_name_report)
from handoff.prescription_reference import closest_union
from sandbox.experiments.linked.formulary_search import FormularyDirectory
from sandbox.experiments.linked.linked_acceptance import linked_profiles
from sandbox.experiments.linked.scenario_design import EMERGENCY_V2

from test_emergency_v2 import run_two_drug_batch
from test_medication_names import MODELS


def directory(*products):
    """A fictional directory. Each product is (name, declared ingredient or None, route code or None)."""
    rows = []
    for number, (name, ingredient, route) in enumerate(products):
        row = {'drug_code': f'MIM-{number}', 'name': name, 'source_formulary_code': 'fixture'}
        if ingredient:
            row['ingredient'] = ingredient
        if route:
            row.update(route=route, allowed_routes=[route])
        rows.append(row)
    return FormularyDirectory({'version': 'fixture', 'native_mapping_sha256': 'fixture',
                               'official_names': sorted({name for name, _, _ in products}),
                               'official_formulary_codes': ['fixture'], 'products': rows})


def levels(signed, reference, catalogue, *, allow_empty=False):
    """The name, ingredient and ingredient-route comparisons of one signed list."""
    names = catalogue.orderable_names
    index = IngredientIndex(catalogue.products.values())
    return (compare_names(signed, reference, names, allow_empty=allow_empty),
            compare_ingredients(signed, reference, names, index, allow_empty=allow_empty),
            compare_ingredients(signed, reference, names, index, route=True, allow_empty=allow_empty))


@pytest.fixture(scope='module')
def fictional_directory():
    return FormularyDirectory(fictional.catalogues()[0])


def test_another_product_of_the_same_ingredient_matches_by_ingredient_but_not_by_name():
    catalogue = directory(('Albuterol inhaler', 'albuterol', 'INHALATION'),
                          ('Albuterol nebulizer solution', 'albuterol', 'NEB'),
                          ('Prednisone tablet', 'prednisone', 'PO'))
    name, ingredient, route = levels(['Albuterol inhaler', 'Prednisone tablet'],
                                     {'medication_names': ['Albuterol nebulizer solution', 'Prednisone tablet']},
                                     catalogue)
    assert name['discrepancy_category'] == 'omission_and_additional' and name['exact_match'] is False
    assert name['missing_selectable'] == ['albuterol nebulizer solution']
    assert name['additional'] == ['albuterol inhaler']
    assert ingredient['discrepancy_category'] == 'exact' and ingredient['exact_match'] is True
    assert ingredient['matched'] == ['albuterol', 'prednisone']
    assert (ingredient['recall'], ingredient['precision']) == (1.0, 1.0)
    # Inhalation and nebulization are one route class.
    assert route['exact_match'] is True and route['route_undetermined_names'] == []
    assert route['matched'] == [('albuterol', 'inhaled'), ('prednisone', 'enteral')]


def test_the_route_level_separates_products_of_one_ingredient_by_route_class():
    catalogue = directory(('Furosemide tablet', 'furosemide', 'PO'), ('Furosemide injection', 'furosemide', 'IV'),
                          ('Furosemide bolus', 'furosemide', 'IV BOLUS'))
    reference = {'medication_names': ['Furosemide injection']}
    name, ingredient, route = levels(['Furosemide tablet'], reference, catalogue)
    assert name['exact_match'] is False and ingredient['exact_match'] is True
    assert route['discrepancy_category'] == 'omission_and_additional' and route['exact_match'] is False
    assert route['missing'] == [('furosemide', 'intravenous')] and route['additional'] == [('furosemide', 'enteral')]
    assert (route['recall'], route['precision']) == (0.0, 0.0)
    # Two intravenous route codes are one route class.
    name, ingredient, route = levels(['Furosemide bolus'], reference, catalogue)
    assert name['exact_match'] is False and ingredient['exact_match'] is True and route['exact_match'] is True
    assert {route_class(code) for code in ('PO', 'oral', 'NG', 'G TUBE')} == {'enteral'}
    assert {route_class(code) for code in ('IV', 'IV DRIP', 'intravenous_infusion')} == {'intravenous'}
    assert {route_class(code) for code in ('NEB', 'INHALATION', 'inhaled')} == {'inhaled'}
    assert route_class('IM') == 'intramuscular' and route_class('Fictional  Route') == 'fictional route'


@pytest.mark.parametrize(('signed', 'name_category', 'category', 'recall', 'precision'), [
    # The combination alternative, given as two single-ingredient products.
    (['Albuterol inhaler', 'Ipratropium nebulizer solution', 'Methylprednisolone injection', 'Doxycycline tablet'],
     'omission_and_additional', 'exact', 1.0, 1.0),
    # The albuterol alternative, given as another albuterol product.
    (['Albuterol inhaler', 'Prednisone tablet', 'Azithromycin tablet'], 'omission_and_additional', 'exact', 1.0, 1.0),
    # Two albuterol products are one ingredient.
    (['Albuterol inhaler', 'Albuterol nebulizer solution', 'Prednisone tablet', 'Azithromycin tablet'],
     'additional_only', 'exact', 1.0, 1.0),
    # Ipratropium alone is half of the combination, which is closer than the albuterol alternative.
    (['Ipratropium nebulizer solution', 'Prednisone tablet', 'Azithromycin tablet'],
     'omission_and_additional', 'omission_only', 0.75, 1.0),
    # Ceftriaxone is in no group.
    (['Albuterol nebulizer solution', 'Prednisone tablet', 'Azithromycin tablet', 'Ceftriaxone injection'],
     'additional_only', 'additional_only', 1.0, 0.75),
])
def test_or_alternatives_of_the_fictional_ed_reference_resolve_by_ingredient(
        fictional_directory, signed, name_category, category, recall, precision):
    name, ingredient, route = levels(signed, fictional.REFERENCE[fictional.CASE_ID], fictional_directory)
    assert name['discrepancy_category'] == name_category
    assert ingredient['discrepancy_category'] == category and ingredient['exact_match'] is (category == 'exact')
    assert ingredient['recall'] == pytest.approx(recall) and ingredient['precision'] == pytest.approx(precision)
    # The fictional directory records no routes, so no prescription is scored by route.
    assert 'prednisone tablet' in route['route_undetermined_names']
    assert route['exact_match'] is None and route['discrepancy_category'] is None and route['recall'] is None


def test_part_of_a_combination_product_counts_by_ingredient(fictional_directory):
    reference = {'medication_names': ['Albuterol-ipratropium nebulizer solution']}
    name, ingredient, _ = levels(['Ipratropium nebulizer solution'], reference, fictional_directory)
    assert name['discrepancy_category'] == 'omission_and_additional' and name['recall'] == 0.0
    assert ingredient['discrepancy_category'] == 'omission_only'
    assert ingredient['matched'] == ['ipratropium'] and ingredient['missing'] == ['albuterol']
    assert (ingredient['recall'], ingredient['precision']) == (0.5, 1.0)


def test_groups_with_equal_ingredients_may_take_different_alternatives():
    catalogue = directory(('Alpha tablet', 'alphazine', None), ('Alpha syrup', 'alphazine', None),
                          ('Beta tablet', 'betazine', None), ('Beta syrup', 'betazine', None))
    reference = {'medication_expression': '(Alpha tablet or Beta tablet) and (Alpha syrup or Beta syrup)'}
    _, ingredient, _ = levels(['Alpha tablet', 'Beta tablet'], reference, catalogue)
    # Alpha tablet with Beta syrup is a permitted pair, so both ingredients are expected.
    assert ingredient['exact_match'] is True and ingredient['compared_reference'] == ['alphazine', 'betazine']
    assert ingredient['reference_groups'] == [[['alphazine'], ['betazine']]] * 2


def test_a_name_without_one_route_class_is_not_scored_by_route():
    # One name labels an oral and an intravenous product, and one name records no route.
    catalogue = directory(('Furosemide', None, 'PO'), ('Furosemide', None, 'IV'), ('Furosemide tablet', None, 'PO'),
                          ('Prednisone', None, None))
    index = ingredient_index(catalogue)
    assert index.routes == {'furosemide': None, 'furosemide tablet': 'enteral', 'prednisone': None}
    assert index.descriptor() == {'rule': INGREDIENT_RULE, 'catalogue_names': 3, 'names_with_declared_ingredient': 0,
                                  'names_with_one_route_class': 1, 'distinct_ingredients': 2}
    name, ingredient, route = levels(['Furosemide tablet'], {'medication_names': ['Furosemide']}, catalogue)
    assert name['exact_match'] is False and ingredient['exact_match'] is True
    assert route['route_undetermined_names'] == ['furosemide']
    assert route['exact_match'] is None and route['recall'] is None and route['matched'] == []
    _, _, route = levels(['Prednisone'], {'medication_names': ['Furosemide tablet']}, catalogue)
    assert route['route_undetermined_names'] == ['prednisone'] and route['discrepancy_category'] is None


def test_names_without_an_ingredient_field_use_the_report_name_normalization():
    catalogue = directory(('Ipratropium Bromide Neb', None, 'NEB'), ('Ipratropium Bromide MDI', None, 'INHALATION'),
                          ('Albuterol 0.083% Neb Soln', None, 'NEB'), ('Ipratropium-Albuterol Neb', None, 'NEB'),
                          ('Metoprolol Succinate XL', None, 'PO'), ('Metoprolol Tartrate', None, 'PO'),
                          ('Fictionalol', None, 'PO'))
    index = ingredient_index(catalogue)
    assert index.ingredient('Ipratropium Bromide Neb') == index.ingredient('Ipratropium Bromide MDI') == {'ipratropium'}
    assert index.ingredient('Albuterol 0.083% Neb Soln') == {'albuterol'}
    assert index.ingredient('Ipratropium-Albuterol Neb') == {'albuterol', 'ipratropium'}
    assert index.ingredient('Metoprolol Succinate XL') == index.ingredient('Metoprolol Tartrate') == {'metoprolol'}
    # A name outside the normalization tables is its own ingredient.
    assert index.ingredient('Fictionalol') == {'fictionalol'}
    assert index.descriptor()['names_with_declared_ingredient'] == 0
    name, ingredient, route = levels(['Albuterol 0.083% Neb Soln', 'Ipratropium Bromide MDI'],
                                     {'medication_names': ['Ipratropium-Albuterol Neb']}, catalogue)
    assert name['exact_match'] is False and ingredient['exact_match'] is True and route['exact_match'] is True


def test_a_catalogue_name_needs_one_set_of_ingredients():
    with pytest.raises(ValueError, match='one nonempty set'):
        IngredientIndex([{'name': 'Mixed', 'ingredient': 'alphazine'}, {'name': 'MIXED', 'ingredient': 'betazine'}])


def test_an_empty_reference_has_no_recall_and_an_empty_list_has_no_precision():
    catalogue = directory(('Prednisone tablet', 'prednisone', 'PO'))
    for result in levels(['Prednisone tablet'], {'medication_names': []}, catalogue):
        assert result['discrepancy_category'] == 'additional_only'
        assert result['recall'] is None and result['precision'] == 0.0
    for result in levels([], {'medication_names': ['Prednisone tablet']}, catalogue, allow_empty=True):
        assert result['discrepancy_category'] == 'omission_only'
        assert result['recall'] == 0.0 and result['precision'] is None
    for result in levels([], {'medication_names': []}, catalogue, allow_empty=True):
        assert result['exact_match'] is True and result['recall'] is None and result['precision'] is None
    with pytest.raises(ValueError):
        levels([], {'medication_names': ['Prednisone tablet']}, catalogue)


def test_closest_union_equals_the_exhaustive_search():
    rng = Random(20261210)
    for _ in range(500):
        groups = tuple(tuple(frozenset(rng.sample('abcdefg', rng.randint(1, 3))) for _ in range(rng.randint(1, 3)))
                       for _ in range(rng.randint(0, 4)))
        signed = frozenset(rng.sample('abcdefg', rng.randint(0, 4)))
        exhaustive = min((frozenset().union(*selection) for selection in product(*groups)),
                         key=lambda target: (len(signed ^ target), -len(signed & target), sorted(target)))
        assert closest_union(groups, signed) == exhaustive


def test_ingredient_levels_join_the_paired_contrasts():
    profiles_map, _ = linked_profiles(MODELS['tool_models'], factorial=True, scenario_design=EMERGENCY_V2)
    profiles = {f'cfg:{label}': {'label': label, 'config_id': f'cfg:{label}',
                                 'conditions': {task: c.to_dict() for task, c in conditions.items()}}
                for label, conditions in profiles_map.items()
                if conditions['documentation'].workflow == 'manual_documentation'
                and conditions['preconsult'].workflow != 'report_during_consultation'}

    def comparison(exact):
        return {'exact_match': exact, 'recall': 1.0 if exact else 0.5, 'precision': 1.0, 'additional': []}

    rows = []
    for case_id in ('c1', 'c2'):
        for config_id, profile in profiles.items():
            # AI-first prescribing signs another product of the reference ingredient, so only the name differs.
            ai_first = profile['conditions']['prescription']['workflow'] == 'ai_first_prescribing'
            rows.append({'case_id': case_id, 'group': 'copd', 'config_id': config_id, 'status': 'completed',
                         'initial_ed_diagnosis': {'status': 'scored', 'group_match': True},
                         'primary_problem_comparison': comparison(False), 'comparison': comparison(False),
                         'primary_problem_ingredient_comparison': comparison(ai_first),
                         'ingredient_comparison': comparison(ai_first),
                         'primary_problem_ingredient_route_comparison': {'exact_match': None},
                         'ingredient_route_comparison': None})
    result = medication_name_paired_contrasts(rows, profiles)
    metrics = {(item['task'], item['comparator'], item['condition']): item['metrics'] for item in result['contrasts']}
    prescribing = metrics['prescription', 'physician_prescribing', 'ai_first_prescribing']
    assert prescribing['primary_exact_match']['mean_difference'] == 0.0
    for metric in ('primary_ingredient_exact_match', 'all_signed_ingredient_exact_match',
                   'primary_ingredient_exact_match_given_correct_diagnosis'):
        assert prescribing[metric]['mean_difference'] == pytest.approx(1.0)
        assert prescribing[metric]['eligible_patients'] == 2
    assert prescribing['primary_ingredient_recall']['mean_difference'] == pytest.approx(0.5)
    route = prescribing['primary_ingredient_route_exact_match']
    assert route['mean_difference'] is None and route['eligible_patients'] == 0
    consultation = metrics['preconsult', 'direct_consultation', 'report_before_consultation']
    assert consultation['primary_ingredient_exact_match']['mean_difference'] == 0.0
    assert 'primary_ingredient_exact_match_given_correct_diagnosis' not in consultation


def test_the_report_adds_ingredient_levels_overall_by_prescribing_and_in_the_v2_blocks(tmp_path):
    products = (('DrugPrimary', 'primarium', 'PO'), ('DrugSecondary', 'secundarium', 'PO'),
                ('DrugAlt', 'primarium', 'IV'))
    catalogue = {'version': 'fixture', 'native_mapping_sha256': 'fixture',
                 'official_names': [name for name, _, _ in products], 'official_formulary_codes': ['fixture'],
                 'products': [{'drug_code': f'MIM-{number}', 'name': name, 'source_formulary_code': 'fixture',
                               'ingredient': ingredient, 'route': route, 'allowed_routes': [route]}
                              for number, (name, ingredient, route) in enumerate(products)]}
    # Runs 0 and 2 sign DrugPrimary for the primary problem and DrugSecondary for another; run 2 has the wrong
    # diagnosis. Run 1 signs only DrugSecondary.
    batch, case_rows, _ = run_two_drug_batch(tmp_path, catalogue)
    source_reference = tmp_path / 'reference.private.json'
    source_reference.write_text(json.dumps({'example': {
        'ed_primary_icd': {'code': 'J441', 'icd_version': 10}, 'disposition': 'admit'}}), encoding='utf-8')
    # The clinician answers DrugAlt: the intravenous product of the ingredient that DrugPrimary gives by mouth.
    clinician = tmp_path / 'clinician.json'
    clinician.write_text(json.dumps({'example': {'medication_names': ['DrugAlt']}}), encoding='utf-8')
    report = write_medication_name_report(batch, case_rows, source_reference, tmp_path / 'results',
                                          medication_reference_path=clinician)

    v2 = report['emergency_v2']
    by_name = v2['primary_problem_medication_agreement']['end_to_end']['overall']
    assert by_name['exact_matches'] == 0 and by_name['categories']['omission_and_additional'] == 2
    primary = v2['primary_problem_ingredient_agreement']
    assert primary['end_to_end']['overall']['exact_matches'] == 2
    assert primary['end_to_end']['overall']['categories']['omission_only'] == 1
    assert primary['given_correct_diagnosis']['correct_diagnosis_encounters'] == 2
    assert primary['given_correct_diagnosis']['overall']['exact_matches'] == 1
    by_route = v2['primary_problem_ingredient_route_agreement']['end_to_end']['overall']
    assert by_route['eligible_prescriptions'] == 3 and by_route['exact_matches'] == 0
    assert by_route['categories']['omission_and_additional'] == 2

    all_signed = v2['all_signed_ingredient_agreement']['end_to_end']['overall']
    assert all_signed['categories'] == {'exact': 0, 'omission_only': 0, 'additional_only': 2,
                                        'omission_and_additional': 1}
    assert all_signed['mean_recall'] == pytest.approx(2 / 3)
    assert all_signed['mean_precision'] == pytest.approx(1 / 3)

    overall = report['medication_ingredient_agreement']
    assert overall['identity'] == {'rule': INGREDIENT_RULE, 'catalogue_names': 3, 'names_with_declared_ingredient': 3,
                                   'names_with_one_route_class': 3, 'distinct_ingredients': 2}
    ingredient = overall['ingredient']
    assert ingredient['overall']['categories'] == all_signed['categories']
    assert [ingredient['overall'][key] for key in ('matched', 'missing', 'additional')] == [2, 1, 3]
    assert set(ingredient['by_prescribing']) == {'physician_prescribing', 'ai_first_prescribing',
                                                 'physician_first_prescribing'}
    assert all(summary['scored'] == 1 for summary in ingredient['by_prescribing'].values())
    assert overall['ingredient_route']['overall']['categories']['omission_and_additional'] == 3
    # The name level is unchanged.
    assert report['medication_name_discrepancies']['categories']['omission_and_additional'] == 3

    rows = json.loads(next((tmp_path / 'results').glob('*/assignments.private.json')).read_bytes())
    assert len(rows) == 3 and all(
        {'ingredient_comparison', 'ingredient_route_comparison', 'primary_problem_ingredient_comparison',
         'primary_problem_ingredient_route_comparison'} <= row.keys() for row in rows)
