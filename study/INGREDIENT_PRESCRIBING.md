# Proposal: ingredient and route prescribing (`emergency-v3`)

**Status:** proposal, not implemented (2026-12-10). Only the scoring exists: the name-based report already scores `emergency-v2` lists by ingredient and by ingredient and route class ([ingredient levels](../results/README.md#emergency-department-study)). A bare module name such as `medication_names.py` is in `simulator/sandbox/experiments/linked/`.

## Why

- In `emergency-v2` the prescriber copies exact catalogue names, and a name fixes a product: its salt, form and strength. Another product of the same drug is a different answer, and copying a name costs turns.
- In the ED the physician chooses a drug and how it is given. The product is a pharmacy detail.
- `emergency-v3` asks for that decision: one active ingredient and one route class per line. The system binds the product.

## The prescriber's line

`{ingredient_id, route_class, problem_id, reason, evidence_id}`. `problem_id` and `evidence_id` work as in `emergency-v2`. A combination product is its own ingredient entry, for example `albuterol+ipratropium`, so one line orders it. Dose, frequency and quantity stay out, as in `emergency-v2`.

## Lookup: `find_drug`

- Input `{query, offset}`. The query matches ingredient names and the synonyms frozen in the directory: brand names, salts and the product names of `emergency-v2`.
- Each result is one ingredient: `{ingredient_id, ingredient, routes: [{route_class, presentations: [{product_id, name, strength, form}]}]}`. Pages hold 8 ingredients, as `formulary_search.PAGE_SIZE` does now.
- The lookup offers only pairs with at least one orderable product. Presentations are shown for information; the prescriber chooses the pair.
- `ingredient_id` and `route_class` are enumerations in the decoding schema, so a line cannot name a pair outside the directory ([model precision](ENGINEERING.md#model-precision)).
- A signed pair must come from a lookup result or the visible list of the same visit, as names must now.

## Binding to an OpenHIS product

- The directory freezes one default product for each pair, chosen offline by a declared rule. One example rule is the product most often given in the source ED, then the lowest `drug_code`.
- On approval the system replaces each pair with its default product and calls `order.save` with `{name, drug_code}` as `issue_names` does now. The HIS adapters and OpenHIS operations do not change.
- The trace records each binding: `{ingredient_id, route_class, product_id, rule}`. Readback checks the bound product as it checks the named product now.

## Pharmacist review

The pharmacist sees each line's ingredient, route class and bound product with its strength and form, beside the problem, the cited evidence, allergies and the medication history. The decision stays approve or return, and a return goes to the same physician. A concern about the bound presentation is a return; the pharmacist never changes a line.

## Modules that change

| Module | Change |
| --- | --- |
| `handoff/mimic_formulary.py`, `data/preparation/bind_medication_directory.py` | Freeze each product's ingredient set and route class, and the default product of each pair, in a new directory version. |
| `formulary_search.py` | Index ingredients and route classes for `find_drug`; resolve a pair to its default product. |
| `medication_names.py`, or a new `medication_ingredients.py` | Proposal, signing and review over pairs; `issue_lines` binds products and calls `order.save`. |
| `soap_visit.py`, or a new v3 visit module | Call the new loop. The Plan names the ingredient, route class and bound product. |
| `scenario_design.py`, `run_batch.code_fingerprint()` | Register `emergency-v3` with the same 27 workflows; hash every new module. |
| `response_contracts.py`, `agents/` | Contracts for `find_drug`, proposal, signing and review with ID enumerations; the action cards. |
| `soap_visit.CHECKS`, `scenario_design.execution_checks()` | New checks: each signed pair came from a lookup or the visible list; each binding follows the frozen rule; the order readback holds the bound product. |
| `handoff/medication_name_results.py`, `handoff/physician_sheet.py` | Score signed pairs against a reference of pairs, with ingredient-only agreement as a sensitivity measure and the bound name as a binding check. A clinician form that answers in pairs, with `a and (b or c)` over pairs. |

## Open decisions

1. **Ingredient identity.** Today's report normalization (`emergency_results.product_ingredients`), a curated table for the cohort, or an external ingredient terminology mapped offline.
2. **Route classes.** The report's grouping (`ROUTE_CLASSES`: enteral, intravenous, inhaled and others), or finer classes such as nebulizer apart from inhaler.
3. **Combinations.** One entry per combination, or a set of ingredients. The report counts two single-ingredient lines as a combination.
4. **Strength.** Does the prescriber choose a strength, or does the binding?
5. **Reference.** A new clinician form in pairs, or the existing name answers converted through the catalogue.
6. **Binding rule.** The most-used product, the first in directory order, or a pharmacist choice that is then part of the workflow.
7. **Name-only entries.** They record no route. Leave them out of the lookup, or give them a curated route.
8. **Comparison with `emergency-v2`.** A separate design, compared on the shared ingredient-and-route measure only, not as a fourth factor.
