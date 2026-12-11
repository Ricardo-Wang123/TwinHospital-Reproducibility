"""Active ingredient agreement of signed medication names, on fictional fixtures."""

from itertools import product
import json
from random import Random

import pytest

from twinhospital.handoff import prepare_synthetic_ed as fictional
from twinhospital.handoff.ed_metrics import medication_name_paired_contrasts
from twinhospital.handoff.ingredient_identity import catalogue_ingredients, name_ingredients
from twinhospital.handoff.medication_name_results import (
    INGREDIENT_RULE,
    IngredientIndex,
    compare_ingredients,
    compare_names,
    ingredient_index,
    write_medication_name_report,
)
from twinhospital.handoff.prescription_reference import closest_union
from twinhospital.linked.formulary_search import FormularyDirectory
from twinhospital.linked.linked_acceptance import linked_profiles
from twinhospital.linked.scenario_design import EMERGENCY_V3

from test_ed_soap_report import run_two_drug_batch
from test_medication_names import MODELS


def directory(*products):
    """A fictional directory. Each product is (name, declared ingredient or None, route code or None)."""
    rows = []
    for number, (name, ingredient, route) in enumerate(products):
        row = {"drug_code": f"MIM-{number}", "name": name, "source_formulary_code": "fixture"}
        if ingredient:
            row["ingredient"] = ingredient
        if route:
            row.update(route=route, allowed_routes=[route])
        rows.append(row)
    return FormularyDirectory(
        {
            "version": "fixture",
            "native_mapping_sha256": "fixture",
            "official_names": sorted({name for name, _, _ in products}),
            "official_formulary_codes": ["fixture"],
            "products": rows,
        }
    )


def levels(signed, reference, catalogue, *, allow_empty=False):
    """The name and ingredient comparisons of one signed list."""
    names = catalogue.orderable_names
    index = IngredientIndex(catalogue.products.values())
    return (
        compare_names(signed, reference, names, allow_empty=allow_empty),
        compare_ingredients(signed, reference, names, index, allow_empty=allow_empty),
    )


@pytest.fixture(scope="module")
def fictional_directory():
    return FormularyDirectory(fictional.catalogues()[0])


def test_another_product_of_the_same_ingredient_matches_by_ingredient_but_not_by_name():
    catalogue = directory(
        ("Albuterol inhaler", "albuterol", "INHALATION"),
        ("Albuterol nebulizer solution", "albuterol", "NEB"),
        ("Prednisone tablet", "prednisone", "PO"),
    )
    name, ingredient = levels(
        ["Albuterol inhaler", "Prednisone tablet"],
        {"medication_names": ["Albuterol nebulizer solution", "Prednisone tablet"]},
        catalogue,
    )
    assert name["discrepancy_category"] == "omission_and_additional" and name["exact_match"] is False
    assert name["missing_selectable"] == ["albuterol nebulizer solution"]
    assert name["additional"] == ["albuterol inhaler"]
    assert ingredient["discrepancy_category"] == "exact" and ingredient["exact_match"] is True
    assert ingredient["matched"] == ["albuterol", "prednisone"]
    assert (ingredient["recall"], ingredient["precision"]) == (1.0, 1.0)


def test_catalogue_routes_do_not_change_ingredient_agreement():
    catalogue = directory(("Furosemide tablet", "furosemide", "PO"), ("Furosemide injection", "furosemide", "IV"))
    name, ingredient = levels(["Furosemide tablet"], {"medication_names": ["Furosemide injection"]}, catalogue)
    assert name["exact_match"] is False and ingredient["exact_match"] is True


@pytest.mark.parametrize(
    ("signed", "name_category", "category", "recall", "precision"),
    [
        # The combination alternative, given as two single-ingredient products.
        (
            [
                "Albuterol inhaler",
                "Ipratropium nebulizer solution",
                "Methylprednisolone injection",
                "Doxycycline tablet",
            ],
            "omission_and_additional",
            "exact",
            1.0,
            1.0,
        ),
        # The albuterol alternative, given as another albuterol product.
        (
            ["Albuterol inhaler", "Prednisone tablet", "Azithromycin tablet"],
            "omission_and_additional",
            "exact",
            1.0,
            1.0,
        ),
        # Two albuterol products are one ingredient.
        (
            ["Albuterol inhaler", "Albuterol nebulizer solution", "Prednisone tablet", "Azithromycin tablet"],
            "additional_only",
            "exact",
            1.0,
            1.0,
        ),
        # Ipratropium alone is half of the combination, which is closer than the albuterol alternative.
        (
            ["Ipratropium nebulizer solution", "Prednisone tablet", "Azithromycin tablet"],
            "omission_and_additional",
            "omission_only",
            0.75,
            1.0,
        ),
        # Ceftriaxone is in no group.
        (
            ["Albuterol nebulizer solution", "Prednisone tablet", "Azithromycin tablet", "Ceftriaxone injection"],
            "additional_only",
            "additional_only",
            1.0,
            0.75,
        ),
    ],
)
def test_or_alternatives_of_the_fictional_ed_reference_resolve_by_ingredient(
    fictional_directory, signed, name_category, category, recall, precision
):
    name, ingredient = levels(signed, fictional.REFERENCE[fictional.CASE_ID], fictional_directory)
    assert name["discrepancy_category"] == name_category
    assert ingredient["discrepancy_category"] == category and ingredient["exact_match"] is (category == "exact")
    assert ingredient["recall"] == pytest.approx(recall) and ingredient["precision"] == pytest.approx(precision)


def test_part_of_a_combination_product_counts_by_ingredient(fictional_directory):
    reference = {"medication_names": ["Albuterol-ipratropium nebulizer solution"]}
    name, ingredient = levels(["Ipratropium nebulizer solution"], reference, fictional_directory)
    assert name["discrepancy_category"] == "omission_and_additional" and name["recall"] == 0.0
    assert ingredient["discrepancy_category"] == "omission_only"
    assert ingredient["matched"] == ["ipratropium"] and ingredient["missing"] == ["albuterol"]
    assert (ingredient["recall"], ingredient["precision"]) == (0.5, 1.0)


def test_groups_with_equal_ingredients_may_take_different_alternatives():
    catalogue = directory(
        ("Alpha tablet", "alphazine", None),
        ("Alpha syrup", "alphazine", None),
        ("Beta tablet", "betazine", None),
        ("Beta syrup", "betazine", None),
    )
    reference = {"medication_expression": "(Alpha tablet or Beta tablet) and (Alpha syrup or Beta syrup)"}
    _, ingredient = levels(["Alpha tablet", "Beta tablet"], reference, catalogue)
    # Alpha tablet with Beta syrup is a permitted pair, so both ingredients are expected.
    assert ingredient["exact_match"] is True and ingredient["compared_reference"] == ["alphazine", "betazine"]
    assert ingredient["reference_groups"] == [[["alphazine"], ["betazine"]]] * 2


def test_duplicate_catalogue_names_count_once_across_products():
    catalogue = directory(
        ("Furosemide", None, "PO"),
        ("Furosemide", None, "IV"),
        ("Furosemide tablet", None, "PO"),
        ("Prednisone", None, None),
    )
    index = ingredient_index(catalogue)
    assert index.descriptor() == {
        "rule": INGREDIENT_RULE,
        "catalogue_names": 3,
        "names_with_declared_ingredient": 0,
        "distinct_identities": 2,
        "distinct_ingredients": 2,
    }


def test_names_without_an_ingredient_field_use_the_report_name_normalization():
    catalogue = directory(
        ("Ipratropium Bromide Neb", None, "NEB"),
        ("Ipratropium Bromide MDI", None, "INHALATION"),
        ("Albuterol 0.083% Neb Soln", None, "NEB"),
        ("Ipratropium-Albuterol Neb", None, "NEB"),
        ("Metoprolol Succinate XL", None, "PO"),
        ("Metoprolol Tartrate", None, "PO"),
        ("Fictionalol", None, "PO"),
    )
    index = ingredient_index(catalogue)
    assert index.ingredient("Ipratropium Bromide Neb") == index.ingredient("Ipratropium Bromide MDI") == {"ipratropium"}
    assert index.ingredient("Albuterol 0.083% Neb Soln") == {"albuterol"}
    assert index.ingredient("Ipratropium-Albuterol Neb") == {"albuterol", "ipratropium"}
    assert index.ingredient("Metoprolol Succinate XL") == index.ingredient("Metoprolol Tartrate") == {"metoprolol"}
    # A name outside the normalization tables is its own ingredient.
    assert index.ingredient("Fictionalol") == {"fictionalol"}
    assert index.descriptor()["names_with_declared_ingredient"] == 0
    name, ingredient = levels(
        ["Albuterol 0.083% Neb Soln", "Ipratropium Bromide MDI"],
        {"medication_names": ["Ipratropium-Albuterol Neb"]},
        catalogue,
    )
    assert name["exact_match"] is False and ingredient["exact_match"] is True


@pytest.mark.parametrize(
    ("name", "expected"),
    [
        ("Fictionalol hydrochloride monohydrate", {"fictionalol"}),
        ("Potassium chloride", {"potassium chloride"}),
        ("Potassium phosphate", {"potassium phosphate"}),
        ("Iron sulfate tablets", {"iron sulfate"}),
        ("Calcium-chloride dihydrate", {"calcium chloride"}),
        ("Fictionalol [Wonder Brand] 25 mg extended-release tablets", {"fictionalol"}),
        ("*NF* Fictionalol (Wonder (Brand)) oral solution in saline", {"fictionalol"}),
        ("40 mEq Fictionalol sugar-free IV", {"fictionalol"}),
        ("Fictionalol 10 mg/5 mL + Testazine potassium 2 mg", {"fictionalol", "testazine"}),
        ("Fictionalol-Testazine tablets 10/5 mg", {"fictionalol", "testazine"}),
        ("Fictionalol-25mg capsules", {"fictionalol"}),
        ("Fictionalol 25-mg tablet", {"fictionalol"}),
        ("Combivent Respimat [sample] + Fictionalol", {"albuterol", "ipratropium", "fictionalol"}),
        ("Vitamin B-12 10 mcg", {"vitamin b-12"}),
        ("Vitamin D3 1000 IU tablet", {"vitamin d3"}),
        ("5-Fluorouracil topical 1%", {"5-fluorouracil"}),
        ("Beta-carotene tablet", {"beta-carotene"}),
        ("IV", {"iv"}),
        ("10 mg tablet", {"10 mg"}),
    ],
)
def test_name_only_ingredient_rules(name, expected):
    assert name_ingredients(name) == expected


def test_declared_ingredients_take_precedence_and_product_code_scoring_keeps_its_rule():
    from twinhospital.handoff.medication_reference import product_ingredients

    product = {"name": "Fictionalol [Brand] 10 mg + Testazine 2 mg"}
    assert catalogue_ingredients(product) == {"fictionalol", "testazine"}
    assert product_ingredients(product) != catalogue_ingredients(product)
    declared = dict(product, ingredient="Declared A + Declared B")
    assert catalogue_ingredients(declared) == product_ingredients(declared) == {"declared a", "declared b"}


def test_a_catalogue_name_needs_one_set_of_ingredients():
    with pytest.raises(ValueError, match="one nonempty set"):
        IngredientIndex([{"name": "Mixed", "ingredient": "alphazine"}, {"name": "MIXED", "ingredient": "betazine"}])


def test_an_empty_reference_has_no_recall_and_an_empty_list_has_no_precision():
    catalogue = directory(("Prednisone tablet", "prednisone", "PO"))
    for result in levels(["Prednisone tablet"], {"medication_names": []}, catalogue):
        assert result["discrepancy_category"] == "additional_only"
        assert result["recall"] is None and result["precision"] == 0.0
    for result in levels([], {"medication_names": ["Prednisone tablet"]}, catalogue, allow_empty=True):
        assert result["discrepancy_category"] == "omission_only"
        assert result["recall"] == 0.0 and result["precision"] is None
    for result in levels([], {"medication_names": []}, catalogue, allow_empty=True):
        assert result["exact_match"] is True and result["recall"] is None and result["precision"] is None
    with pytest.raises(ValueError):
        levels([], {"medication_names": ["Prednisone tablet"]}, catalogue)


def test_closest_union_equals_the_exhaustive_search():
    rng = Random(20261210)
    for _ in range(500):
        groups = tuple(
            tuple(frozenset(rng.sample("abcdefg", rng.randint(1, 3))) for _ in range(rng.randint(1, 3)))
            for _ in range(rng.randint(0, 4))
        )
        signed = frozenset(rng.sample("abcdefg", rng.randint(0, 4)))
        exhaustive = min(
            (frozenset().union(*selection) for selection in product(*groups)),
            key=lambda target: (len(signed ^ target), -len(signed & target), sorted(target)),
        )
        assert closest_union(groups, signed) == exhaustive


def test_ingredient_levels_join_the_paired_contrasts():
    profiles_map, _ = linked_profiles(MODELS["tool_models"], factorial=True, scenario_design=EMERGENCY_V3)
    profiles = {
        f"cfg:{label}": {
            "label": label,
            "config_id": f"cfg:{label}",
            "conditions": {task: c.to_dict() for task, c in conditions.items()},
        }
        for label, conditions in profiles_map.items()
        if conditions["documentation"].workflow == "manual_documentation"
        and conditions["preconsult"].workflow != "report_during_consultation"
    }

    def comparison(exact):
        return {"exact_match": exact, "recall": 1.0 if exact else 0.5, "precision": 1.0, "additional": []}

    rows = []
    for case_id in ("c1", "c2"):
        for config_id, profile in profiles.items():
            # AI-first prescribing signs another product of the reference ingredient, so only the name differs.
            ai_first = profile["conditions"]["prescription"]["workflow"] == "ai_first_prescribing"
            rows.append(
                {
                    "case_id": case_id,
                    "group": "copd",
                    "config_id": config_id,
                    "status": "completed",
                    "initial_ed_diagnosis": {"status": "scored", "group_match": True},
                    "primary_problem_comparison": comparison(False),
                    "comparison": comparison(False),
                    "primary_problem_ingredient_comparison": comparison(ai_first),
                    "ingredient_comparison": comparison(ai_first),
                }
            )
    result = medication_name_paired_contrasts(rows, profiles)
    metrics = {(item["task"], item["comparator"], item["condition"]): item["metrics"] for item in result["contrasts"]}
    prescribing = metrics["prescription", "physician_prescribing", "ai_first_prescribing"]
    assert prescribing["primary_exact_match"]["mean_difference"] == 0.0
    for metric in (
        "primary_ingredient_exact_match",
        "all_signed_ingredient_exact_match",
        "primary_ingredient_exact_match_given_correct_diagnosis",
    ):
        assert prescribing[metric]["mean_difference"] == pytest.approx(1.0)
        assert prescribing[metric]["eligible_patients"] == 2
    assert prescribing["primary_ingredient_recall"]["mean_difference"] == pytest.approx(0.5)
    assert not any("ingredient_route" in key for key in prescribing)
    consultation = metrics["preconsult", "direct_consultation", "report_before_consultation"]
    assert consultation["primary_ingredient_exact_match"]["mean_difference"] == 0.0
    assert "primary_ingredient_exact_match_given_correct_diagnosis" not in consultation


def test_the_report_adds_ingredient_levels_overall_by_prescribing_and_in_the_v3_blocks(tmp_path):
    products = (
        ("DrugPrimary", "primarium", "PO"),
        ("DrugSecondary", "secundarium", "PO"),
        ("DrugAlt", "primarium", "IV"),
    )
    catalogue = {
        "version": "fixture",
        "native_mapping_sha256": "fixture",
        "official_names": [name for name, _, _ in products],
        "official_formulary_codes": ["fixture"],
        "products": [
            {
                "drug_code": f"MIM-{number}",
                "name": name,
                "source_formulary_code": "fixture",
                "ingredient": ingredient,
                "route": route,
                "allowed_routes": [route],
            }
            for number, (name, ingredient, route) in enumerate(products)
        ],
    }
    # Runs 0 and 2 sign DrugPrimary for the primary problem and DrugSecondary for another; run 2 has the wrong
    # diagnosis. Run 1 signs only DrugSecondary.
    batch, case_rows, _ = run_two_drug_batch(tmp_path, catalogue)
    source_reference = tmp_path / "reference.private.json"
    source_reference.write_text(
        json.dumps({"example": {"ed_primary_icd": {"code": "J441", "icd_version": 10}, "disposition": "admit"}}),
        encoding="utf-8",
    )
    # The clinician answers DrugAlt: the intravenous product of the ingredient that DrugPrimary gives by mouth.
    clinician = tmp_path / "clinician.json"
    clinician.write_text(json.dumps({"example": {"medication_names": ["DrugAlt"]}}), encoding="utf-8")
    report = write_medication_name_report(
        batch, case_rows, source_reference, tmp_path / "results", medication_reference_path=clinician
    )

    v3 = report["emergency_v3"]
    by_name = v3["primary_problem_medication_agreement"]["end_to_end"]["overall"]
    assert by_name["exact_matches"] == 0 and by_name["categories"]["omission_and_additional"] == 2
    primary = v3["primary_problem_ingredient_agreement"]
    assert primary["end_to_end"]["overall"]["exact_matches"] == 2
    assert primary["end_to_end"]["overall"]["categories"]["omission_only"] == 1
    assert primary["given_correct_diagnosis"]["correct_diagnosis_encounters"] == 2
    assert primary["given_correct_diagnosis"]["overall"]["exact_matches"] == 1
    all_signed = v3["all_signed_ingredient_agreement"]["end_to_end"]["overall"]
    assert all_signed["categories"] == {
        "exact": 0,
        "omission_only": 0,
        "additional_only": 2,
        "omission_and_additional": 1,
    }
    assert all_signed["mean_recall"] == pytest.approx(2 / 3)
    assert all_signed["mean_precision"] == pytest.approx(1 / 3)

    overall = report["medication_ingredient_agreement"]
    assert overall["identity"] == {
        "rule": INGREDIENT_RULE,
        "catalogue_names": 3,
        "names_with_declared_ingredient": 3,
        "distinct_identities": 2,
        "distinct_ingredients": 2,
    }
    ingredient = overall["ingredient"]
    assert ingredient["overall"]["categories"] == all_signed["categories"]
    assert [ingredient["overall"][key] for key in ("matched", "missing", "additional")] == [2, 1, 3]
    assert set(ingredient["by_prescribing"]) == {
        "physician_prescribing",
        "ai_first_prescribing",
        "physician_first_prescribing",
    }
    assert all(summary["scored"] == 1 for summary in ingredient["by_prescribing"].values())
    assert set(overall) == {"identity", "ingredient"}
    # The name level is unchanged.
    assert report["medication_name_discrepancies"]["categories"]["omission_and_additional"] == 3

    rows = json.loads(next((tmp_path / "results").glob("*/assignments.private.json")).read_bytes())
    assert len(rows) == 3
    for row in rows:
        assert {"ingredient_comparison", "primary_problem_ingredient_comparison"} <= row.keys()
        assert not any("ingredient_route" in key for key in row)

    # A v1 report in the same destination retains its original files when a caller requests the current ingredient rule.
    summary_path = next((tmp_path / "results").glob("*/summary.json"))
    saved = json.loads(summary_path.read_bytes())
    saved["medication_ingredient_agreement"]["identity"]["rule"] = "catalogue-ingredients-and-route-classes-v1"
    previous = json.dumps(saved)
    summary_path.write_text(previous, encoding="utf-8")
    with pytest.raises(ValueError, match="separate output directory"):
        write_medication_name_report(
            batch, case_rows, source_reference, tmp_path / "results", medication_reference_path=clinician
        )
    assert summary_path.read_text(encoding="utf-8") == previous
