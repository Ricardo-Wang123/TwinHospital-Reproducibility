"""Compare the same signed lists with a MIMIC or clinician reference."""

from collections import Counter, defaultdict
from hashlib import sha256
import json
from pathlib import Path

from sandbox.experiments.linked import assignment_repeat
from sandbox.experiments.linked.contracts import WorkflowFailure
from sandbox.experiments.linked.emergency import receipt, verified_closure
from sandbox.experiments.linked.formulary_search import directory_for_case
from sandbox.experiments.linked.scenario_design import execution_checks

from .ed_metrics import medication_name_process_measures, medication_name_process_summary, note_comparisons
from .emergency_results import PRIMARY_SCOPE, primary_regimen, product_ingredients, recorded_runs


def exact_names(values):
    if not isinstance(values, list) or any(not isinstance(name, str) or not name.strip() for name in values):
        raise ValueError('Medication names must be an array of literal catalogue names.')
    return set(values)


def reference_names(reference):
    if 'medication_names' in reference:
        return exact_names(reference['medication_names'])
    names = set().union(*(exact_names(order['drug']) for medication in reference['medication_evidence'].values()
                          for order in medication['ed_orders']))
    if not names:
        raise ValueError('This MIMIC encounter has no documented primary-order names.')
    return names


def compare_names(signed, reference, directory):
    observed = exact_names(signed)
    if not observed or len(observed) != len(signed) or not observed <= directory:
        raise ValueError('The approved list contains an invalid catalogue name or duplicate.')
    expected = reference_names(reference)
    unavailable = expected - directory
    if unavailable and 'medication_names' in reference:
        raise ValueError(f'Clinician reference includes names outside the catalogue: {sorted(unavailable)!r}')
    return {'matched': sorted(expected & observed), 'missing_selectable': sorted((expected & directory) - observed),
            'additional': sorted(observed - expected), 'unavailable_reference_names': sorted(unavailable),
            'exact_match': None if unavailable else expected == observed}


def compare_primary_ingredients(signed, reference, directory_ingredients, available):
    """Score the source-verified active ingredients separately from literal names."""
    expected = set().union(*primary_regimen(reference).values())
    observed = set().union(*(directory_ingredients[name] for name in signed))
    unavailable = expected - available
    return {'matched': sorted(expected & observed), 'missing_selectable': sorted((expected & available) - observed),
            'additional': sorted(observed - expected), 'unavailable_reference_ingredients': sorted(unavailable),
            'exact_match': None if unavailable else expected == observed}


def write_medication_name_report(batch, case_rows, reference_path, output):
    batch, output = Path(batch), Path(output)
    spec = json.loads((batch / 'specification.json').read_bytes())
    if spec.get('medication_names_only') is not True:
        raise ValueError('Expected a medication-name comparison batch.')
    cases = {case['case_id']: case for case in case_rows}
    profiles = {profile['config_id']: profile for profile in spec['linked_acceptance']['profiles']}
    frozen = {case['case_id']: case for case in spec['cases']}
    if spec['linked_acceptance'].get('version') == assignment_repeat.VERSION:
        assignments = assignment_repeat.verified_rows(spec, list(frozen.values()), spec['scenario_design'])
        pairs = [(row['case_id'], row['config_id']) for row in assignments]
    else:
        pairs = [(cid, config) for cid in frozen for config in profiles]
    expected = {pair: {'case_id': pair[0], 'group': frozen[pair[0]]['group'], 'config_id': pair[1],
                       'status': 'not_run'} for pair in pairs}
    if len(expected) != spec['linked_acceptance']['planned_unique_encounters'] or set(frozen) != set(cases):
        raise ValueError('Frozen case or assignment set disagrees with the comparison.')
    first = Path(next(iter(cases.values()))['path'])
    directory = directory_for_case(json.loads(first.read_bytes()), first)
    if directory is None:
        raise ValueError('The comparison needs its frozen formulary.')
    directory.require_mimic_products()
    ingredients_by_name = {product['name']: product_ingredients(product) for product in directory.products.values()}
    available_ingredients = set().union(*ingredients_by_name.values())
    reference_bytes = Path(reference_path).read_bytes() if reference_path else None
    gold = json.loads(reference_bytes) if reference_bytes is not None else None
    if gold is not None:
        if not set(frozen) <= gold.keys():
            raise ValueError('The reference does not cover all frozen cases.')
        for cid in frozen:
            if 'medication_names' in gold[cid] and reference_names(gold[cid]) - directory.orderable_names:
                raise ValueError(f'{cid}: clinician reference names must appear verbatim in the frozen catalogue.')
    summary = json.loads((batch / 'batch_summary.json').read_bytes())
    for case in summary['cases']:
        for profile_label, attempt in case.get('attempts', {}).items():
            row = expected.get((case['case_id'], attempt.get('config_id')))
            if row is None or profiles[attempt['config_id']]['label'] != profile_label:
                raise ValueError('Recorded attempt falls outside its frozen assignment')
            row.update(status=attempt['status'], attempt=profile_label)
    for case, run, _, record in recorded_runs(batch, case_rows, include_prior=False):
        row = expected[case['case_id'], run['config_id']]
        row.update(status=run['status'], error_type=run.get('error_type'), failure_reason=run.get('failure_reason'),
                   workflow_events=run.get('workflow_event_summary', {}))
        if run['status'] != 'completed':
            continue
        try:
            proof = verified_closure(run)
            checks = execution_checks(run, profiles[run['config_id']], spec['models'])
            if (record.get('invalidated') or run.get('medication_names_only') is not True
                    or run['medication_name_directory'] != directory.descriptor or not all(checks.values())
                    or run['artifacts'].get('ed_closure') != proof):
                raise ValueError('Closure or workflow check differs from the frozen run.')
            if not set(proof['medication_names']) <= directory.orderable_names:
                raise ValueError('The approved list contains a name outside the frozen catalogue.')
            note_consistency = note_comparisons(run, closure=proof)
            process_measures = medication_name_process_measures(run, proof)
            if gold is not None:
                reference = gold[case['case_id']]
                comparison = compare_names(proof['medication_names'], reference, directory.orderable_names)
                ingredient_comparison = (compare_primary_ingredients(
                    proof['medication_names'], reference, ingredients_by_name, available_ingredients)
                    if 'medication_names' not in reference and reference.get('scope') == PRIMARY_SCOPE else None)
            else:
                comparison = None
                ingredient_comparison = None
        except (WorkflowFailure, KeyError, TypeError, ValueError) as error:
            row.update(status='verification_failed', failure_reason=str(error))
            continue
        versions = run['artifacts']['medication_name_versions']
        row.update(medication_names=proof['medication_names'], locked_note_id=proof['document_id'],
                   pharmacy_returns=sum(v['review']['decision'] == 'return' for v in versions),
                   comparison=comparison, primary_ingredient_comparison=ingredient_comparison,
                   note_consistency=note_consistency, process_measures=process_measures)
        rationales = run['artifacts'].get('approved_medication_rationales')
        if rationales is not None:
            row['approved_medication_rationales'] = rationales
            row['verified_signatures_with_rationale'] = len(versions)
        if run['artifacts'].get('ed_note_approved_order') is not None:
            row['openhis_note_medication_plan_verified'] = True
        billing = receipt(run, 'order.save', 'order_id', proof['order_id'])['data'].get('billing_quantity')
        if billing is not None:
            row['billing_quantity'] = billing
    rows = list(expected.values())
    statuses = dict(Counter(row['status'] for row in rows))
    comparisons = [row['comparison'] for row in rows if row.get('comparison') is not None]
    ingredient_comparisons = [row['primary_ingredient_comparison'] for row in rows
                              if row.get('primary_ingredient_comparison') is not None]
    note_checks = [row['note_consistency'] for row in rows if 'note_consistency' in row]
    note_counts = {
        stage: {field: dict(Counter(check[stage][field] for check in note_checks if field in check.get(stage, {})))
                for field in ('medication', 'disposition')}
        for stage in ('draft', 'signed')
    }
    measured = [row for row in rows if 'process_measures' in row]
    by_condition = defaultdict(list)
    for row in measured:
        for task, condition in profiles[row['config_id']]['conditions'].items():
            by_condition[(task, condition['workflow'])].append(row)
    rationale_rows = [row for row in measured if 'approved_medication_rationales' in row]
    frozen_reference = sha256(reference_bytes).hexdigest() if reference_bytes is not None else None
    report = {'planned': len(rows), 'assignment_statuses': statuses,
              'medication_name_list_and_note_completed': statuses.get('completed', 0),
              'reference_sha256': frozen_reference, 'catalogue': directory.descriptor,
              'note_consistency': note_counts,
              'verified_openhis_note_medication_plans': sum(
                  row.get('openhis_note_medication_plan_verified', False) for row in rows),
              'process_measures': medication_name_process_summary(measured),
              'process_measures_by_condition': {
                  f'{task}/{condition}': medication_name_process_summary(subset)
                  for (task, condition), subset in sorted(by_condition.items())
              },
              'signed_rationale_verification': {
                  'encounters_with_verified_drug_links': len(rationale_rows),
                  'verified_drug_links': sum(len(row['approved_medication_rationales']) for row in rationale_rows),
                  'verified_signatures': sum(row['verified_signatures_with_rationale'] for row in rationale_rows),
              },
              'scored': len(comparisons),
              'fully_selectable_references': sum(c['exact_match'] is not None for c in comparisons),
              'exact_name_list_matches': sum(c['exact_match'] is True for c in comparisons),
              **{key: sum(len(c[key]) for c in comparisons)
                 for key in ('matched', 'missing_selectable', 'additional', 'unavailable_reference_names')}}
    if ingredient_comparisons:
        report['primary_ingredients'] = {
            'scored': len(ingredient_comparisons),
            'fully_selectable_references': sum(c['exact_match'] is not None for c in ingredient_comparisons),
            'exact_ingredient_set_matches': sum(c['exact_match'] is True for c in ingredient_comparisons),
            **{key: sum(len(c[key]) for c in ingredient_comparisons) for key in
               ('matched', 'missing_selectable', 'additional', 'unavailable_reference_ingredients')},
        }
    directory_path = output / (f'medication_names_{frozen_reference}' if frozen_reference else 'medication_names_workflow')
    directory_path.mkdir(mode=0o700, parents=True, exist_ok=True)
    for file, payload in (('summary.json', report), ('assignments.private.json', rows)):
        (directory_path / file).write_text(json.dumps(payload, ensure_ascii=False, indent=2) + '\n', encoding='utf-8')
    print(json.dumps(report, ensure_ascii=False))
    return report
