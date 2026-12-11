"""Compare the same signed lists with a MIMIC or clinician reference."""

import json
from collections import Counter, defaultdict
from functools import lru_cache, reduce
from hashlib import sha256
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import Any, cast

from twinhospital.handoff.ed_metrics import (
    coherence_measures,
    coherence_summary,
    compare_ed_disposition,
    compare_initial_ed_diagnosis,
    disposition_summary,
    fulfilment_table,
    initial_ed_diagnosis_summary,
    medication_name_paired_contrasts,
    medication_name_process_measures,
    medication_name_process_summary,
    not_admitted_summary,
    note_comparisons,
    note_edit_measures,
    note_edit_summary,
    operation_breakdown,
    paper_work_measures,
    paper_work_summary,
)
from twinhospital.handoff.ed_readback import recorded_runs
from twinhospital.handoff.ingredient_identity import RULE as INGREDIENT_RULE
from twinhospital.handoff.ingredient_identity import catalogue_ingredients
from twinhospital.handoff.medication_reference import PRIMARY_SCOPE, primary_regimen, product_ingredients
from twinhospital.handoff.physician_sheet import read_answers
from twinhospital.handoff.prescription_reference import SCORING_RULE, PrescriptionReference, catalogue_keys, name_key
from twinhospital.linked import assignment_repeat, batch_recovery, document_fact_verification
from twinhospital.linked.contracts import WorkflowFailure, digest
from twinhospital.linked.emergency import DESIGN_V4, receipt, verified_closure
from twinhospital.linked.formulary_search import directory_for_case
from twinhospital.linked.native_partition import NativePartitionPlan
from twinhospital.linked.scenario_design import SOAP_DESIGNS, execution_checks
from twinhospital.linked.workflow_events import ENCOUNTER_ANOMALIES, HALT_CATEGORIES, HALT_CODES

DISEASE_GROUPS = ("type2_diabetes", "heart_failure", "copd", "pneumonia", "uti")
DISCREPANCY_NAMES = {"addition_only": "additional_only", "omission_and_addition": "omission_and_additional"}


class IngredientIndex:
    """Active ingredients of each catalogue name, keyed like the name scorer.

    A product's ingredients come from its `ingredient` field, split at '+', or, when it has none (the MIMIC
    directory), from its name under the rule of ingredient_identity.
    """

    def __init__(self, products):
        self.ingredients, self.declared = {}, set()
        for product in products:
            key = name_key(product["name"])
            found = catalogue_ingredients(product)
            if not found or "" in found or self.ingredients.setdefault(key, found) != found:
                raise ValueError(f"Catalogue name {product['name']!r} needs one nonempty set of ingredients")
            if product.get("ingredient"):
                self.declared.add(key)

    def ingredient(self, name):
        return self.ingredients[name_key(name)]

    def descriptor(self):
        return {
            "rule": INGREDIENT_RULE,
            "catalogue_names": len(self.ingredients),
            "names_with_declared_ingredient": len(self.declared),
            "distinct_identities": len(set(self.ingredients.values())),
            "distinct_ingredients": len(frozenset().union(*self.ingredients.values())),
        }


@lru_cache(maxsize=4)
def ingredient_index(directory):
    return IngredientIndex(directory.products.values())


def exact_names(values):
    if not isinstance(values, list) or any(not isinstance(name, str) or not name.strip() for name in values):
        raise ValueError("Medication names must be an array of literal catalogue names.")
    return set(values)


def reference_names(reference):
    if "medication_names" in reference:
        return exact_names(reference["medication_names"])
    names = set().union(
        *(
            exact_names(order["drug"])
            for medication in reference["medication_evidence"].values()
            for order in medication["ed_orders"]
        )
    )
    if not names:
        raise ValueError("This MIMIC encounter has no documented primary-order names.")
    return names


def prescription_reference(reference, catalogue):
    if "medication_expression" in reference:
        if "medication_names" in reference:
            raise ValueError("Provide only one physician medication reference")
        return PrescriptionReference.from_expression(reference["medication_expression"], catalogue)
    return PrescriptionReference.fixed(reference_names(reference))


def reference_rule(signed, reference, directory, *, allow_empty=False):
    """Check a signed list against the catalogue and read its reference. Return the rule and unavailable names."""
    observed = exact_names(signed)
    if (not allow_empty and not observed) or len(observed) != len(signed) or not observed <= directory:
        raise ValueError("The approved list contains an invalid catalogue name or duplicate.")
    catalogue = catalogue_keys(frozenset(directory))
    rule = prescription_reference(reference, catalogue)
    unavailable = rule.names - catalogue
    if unavailable and ("medication_names" in reference or "medication_expression" in reference):
        raise ValueError(f"Clinician reference includes names outside the catalogue: {sorted(unavailable)!r}")
    return rule, unavailable


def compare_names(signed, reference, directory, *, allow_empty=False):
    rule, unavailable = reference_rule(signed, reference, directory, allow_empty=allow_empty)
    comparison = rule.compare(signed, allow_empty=allow_empty)
    missing = sorted(set(comparison["missing"]) - unavailable)
    category = DISCREPANCY_NAMES.get(comparison["category"], comparison["category"])
    return {
        "matched": comparison["matched"],
        "missing_selectable": missing,
        "additional": comparison["extra"],
        "unavailable_reference_names": sorted(unavailable),
        "reference_groups": comparison["reference_groups"],
        "compared_reference_names": comparison["compared_reference_names"],
        "recall": comparison["recall"],
        "precision": comparison["precision"],
        "discrepancy_category": None if unavailable else category,
        "exact_match": None if unavailable else category == "exact",
    }


def compare_ingredients(signed, reference, directory, index, *, allow_empty=False):
    """Compare the same list by active ingredient instead of literal name.

    Each name is replaced with the ingredients of its catalogue products (IngredientIndex). A prescription is
    scored only when every reference name is in the catalogue. Otherwise its category and rates are None.
    """
    rule, unavailable = reference_rule(signed, reference, directory, allow_empty=allow_empty)
    result = {"unavailable_reference_names": sorted(unavailable)}
    if unavailable:
        return {
            **result,
            "matched": [],
            "missing": [],
            "additional": [],
            "reference_groups": [],
            "compared_reference": [],
            "recall": None,
            "precision": None,
            "discrepancy_category": None,
            "exact_match": None,
        }
    comparison = rule.compare_identities(signed, index.ingredient, allow_empty=allow_empty)
    category = DISCREPANCY_NAMES.get(comparison["category"], comparison["category"])
    return {
        **result,
        "matched": comparison["matched"],
        "missing": comparison["missing"],
        "additional": comparison["extra"],
        "reference_groups": comparison["reference_groups"],
        "compared_reference": comparison["compared_reference"],
        "recall": comparison["recall"],
        "precision": comparison["precision"],
        "discrepancy_category": category,
        "exact_match": category == "exact",
    }


def ingredient_comparison(signed, reference, directory, index, *, allow_empty=False):
    """The ingredient comparison of one list, or None without a reference."""
    return (
        None if reference is None else compare_ingredients(signed, reference, directory, index, allow_empty=allow_empty)
    )


def name_discrepancy_summary(comparisons):
    eligible = [c for c in comparisons if c["exact_match"] is not None]
    counts = Counter(c["discrepancy_category"] for c in eligible)
    additional = counts["additional_only"] + counts["omission_and_additional"]
    categories = ("exact", "omission_only", "additional_only", "omission_and_additional")
    return {
        "eligible_prescriptions": len(eligible),
        "prescriptions_with_additional_names": additional,
        "additional_prescription_rate": additional / len(eligible) if eligible else None,
        "categories": {category: counts[category] for category in categories},
        "rates": {category: counts[category] / len(eligible) if eligible else None for category in categories},
    }


def medication_agreement_summary(comparisons):
    """Name discrepancy summary extended with mean recall, precision and exact-match counts."""
    summary = name_discrepancy_summary(comparisons)
    eligible = [c for c in comparisons if c["exact_match"] is not None]
    recalls = [c["recall"] for c in eligible if c.get("recall") is not None]
    precisions = [c["precision"] for c in eligible if c.get("precision") is not None]
    return {
        **summary,
        "scored": len(comparisons),
        "exact_matches": sum(c["exact_match"] is True for c in eligible),
        "exact_agreement": summary["rates"]["exact"],
        "mean_recall": sum(recalls) / len(recalls) if recalls else None,
        "mean_precision": sum(precisions) / len(precisions) if precisions else None,
    }


def ingredient_agreement(rows, profiles, index):
    """Ingredient agreement of the approved lists, overall and by prescribing condition, beside the name level."""

    def summary(subset):
        comparisons = [row["ingredient_comparison"] for row in subset]
        return {
            **medication_agreement_summary(comparisons),
            **{key: sum(len(c[key]) for c in comparisons) for key in ("matched", "missing", "additional")},
        }

    scored = [row for row in rows if row.get("ingredient_comparison") is not None]
    return {
        "identity": index.descriptor(),
        "ingredient": {
            "overall": summary(scored),
            "by_prescribing": {
                workflow: summary(subset)
                for workflow, subset in sorted(_group_rows(scored, profiles, "prescription").items())
            },
        },
    }


def compare_primary_ingredients(signed, reference, directory_ingredients, available):
    """Score the source-verified active ingredients separately from literal names."""
    expected = set().union(*primary_regimen(reference).values())
    observed = set().union(*(directory_ingredients[name] for name in signed))
    unavailable = expected - available
    return {
        "matched": sorted(expected & observed),
        "missing_selectable": sorted((expected & available) - observed),
        "additional": sorted(observed - expected),
        "unavailable_reference_ingredients": sorted(unavailable),
        "exact_match": None if unavailable else expected == observed,
    }


def workflow_halt_summary(batch, spec, assignments, batch_summary):
    journal = batch / "batch_sessions.jsonl"
    if not spec.get("execution_policy", {}).get("app_iii_halt_logging") or not journal.is_file():
        return {"status": "halt_log_unavailable", "counts": None}, []
    counts = defaultdict(Counter)
    incidents = []
    sessions = defaultdict(set)
    dispatched = set()
    stop_sessions = set()
    with journal.open() as stream:
        for line in stream:
            event = json.loads(line)
            kind, session = event["event"], event.get("session_id")
            if kind in {"batch_session_started", "batch_session_finished"}:
                sessions[session].add(kind)
            elif kind == "case_dispatched":
                dispatched.add(event["case_id"])
            elif kind == "workflow_halt_triggered":
                assignment = assignments.get((event["case_id"], event["config_id"]))
                category = event["category"]
                if not assignment or HALT_CODES.get(event["reason_code"]) != category or session in stop_sessions:
                    raise ValueError("Batch halt must identify one valid trigger and assignment per session.")
                stop_sessions.add(session)
                group = assignment["group"]
                counts[category][group] += 1
                incidents.append({**event, "group": group})
    closed = {"batch_session_started", "batch_session_finished"}
    if sessions.get(batch_summary.get("session_started_at")) != closed or any(
        sessions[s] != closed for s in stop_sessions
    ):
        return {"status": "halt_log_incomplete", "counts": None}, incidents
    groups = {row["case_id"]: row["group"] for row in assignments.values()}
    started = Counter(groups[cid] for cid in dispatched if cid in groups)
    return {
        "status": "observed",
        "dispatched_cases_by_group": {group: started[group] for group in DISEASE_GROUPS},
        "counts": {
            category: {
                **{group: counts[category][group] for group in DISEASE_GROUPS},
                "total": counts[category].total(),
            }
            for category in HALT_CATEGORIES
        },
    }, incidents


def workflow_anomaly_summary(batch, spec, assignments, batch_summary):
    """Encounter anomalies that the dispatcher recorded without halting, by category and reason code."""
    execution = spec.get("execution_policy", {})
    label = execution.get("app_iii_halt_logging")
    journal = batch / "batch_sessions.jsonl"
    row = {"batch": spec.get("batch"), "halt_policy": label}
    if label == "first_classified_terminal_anomaly_per_session":
        return {**row, "status": "not_recorded_by_policy", "counts": None}
    if label != ENCOUNTER_ANOMALIES or not journal.is_file():
        return {**row, "status": "anomaly_log_unavailable", "counts": None}
    categories = execution["encounter_anomaly_dispatch"]["recorded_categories"]
    counts, attempts, sessions, recording = Counter(), set(), defaultdict(set), set()
    with journal.open() as stream:
        for line in stream:
            event = json.loads(line)
            kind, session = event["event"], event.get("session_id")
            if kind in {"batch_session_started", "batch_session_finished"}:
                sessions[session].add(kind)
            elif kind == "workflow_anomaly_recorded":
                attempt = (session, event["case_id"], event["profile"], event["attempt_number"])
                if (
                    not assignments.get((event["case_id"], event["config_id"]))
                    or attempt in attempts
                    or event["category"] not in categories
                    or HALT_CODES.get(event["reason_code"]) != event["category"]
                ):
                    raise ValueError("A recorded anomaly must identify one valid reason code and assignment attempt.")
                attempts.add(attempt)
                recording.add(session)
                counts[event["category"], event["reason_code"]] += 1
    closed = {"batch_session_started", "batch_session_finished"}
    if sessions.get(batch_summary.get("session_started_at")) != closed or any(sessions[s] != closed for s in recording):
        return {**row, "status": "anomaly_log_incomplete", "counts": None}
    codes = {category: [code for code, owner in HALT_CODES.items() if owner == category] for category in categories}
    return {
        **row,
        "status": "observed",
        "counts": {
            category: {
                **{code: counts[category, code] for code in codes[category]},
                "total": sum(counts[category, code] for code in codes[category]),
            }
            for category in categories
        },
    }


def _load_reference(path, frozen, directory, *, validate_medications=True):
    if path is None:
        return None, None
    raw = Path(path).read_bytes()
    gold = read_answers(path, content=raw, expected_catalogues=[directory.descriptor["sha256"]])
    if not set(frozen) <= gold.keys():
        raise ValueError("The reference does not cover all frozen cases.")
    if validate_medications:
        keys = catalogue_keys(directory.orderable_names)
        for cid in frozen:
            label = gold[cid]
            if "medication_names" in label or "medication_expression" in label:
                if prescription_reference(label, keys).names - keys:
                    raise ValueError(f"{cid}: clinician reference contains a name outside the frozen catalogue.")
    return raw, gold


def _assignment_rows(
    batch, case_rows, reference_path, medication_reference_path=None, *, workflow_audit=False, partition_plan=None
):
    """Score one batch's assignments. A recovery batch's rows replace the rerun rows of its source batches."""
    batch = Path(batch)
    spec = json.loads((batch / "specification.json").read_bytes())
    from twinhospital.linked.study_registration import check_archived_study, check_report_references

    check_archived_study(spec, batch, partition_plan)
    if spec.get("medication_names_only") is not True:
        raise ValueError("Expected a medication-name comparison batch.")
    is_v2 = spec.get("scenario_design") in SOAP_DESIGNS
    cases = {case["case_id"]: case for case in case_rows}
    profiles = {profile["config_id"]: profile for profile in spec["linked_acceptance"]["profiles"]}
    frozen = {case["case_id"]: case for case in spec["cases"]}
    if spec["linked_acceptance"].get("version") == assignment_repeat.VERSION:
        assignments = assignment_repeat.verified_rows(spec, list(frozen.values()), spec["scenario_design"])
        pairs = [(row["case_id"], row["config_id"]) for row in assignments]
    else:
        pairs = [(cid, config) for cid in frozen for config in profiles]
    expected = {
        pair: {
            "case_id": pair[0],
            "group": frozen[pair[0]]["group"],
            "config_id": pair[1],
            "status": "not_run",
            "initial_ed_diagnosis": {"status": "missing_run"},
        }
        for pair in pairs
    }
    if len(expected) != spec["linked_acceptance"]["planned_unique_encounters"] or set(frozen) != set(cases):
        raise ValueError("Frozen case or assignment set disagrees with the comparison.")
    first = Path(next(iter(cases.values()))["path"])
    directory = directory_for_case(json.loads(first.read_bytes()), first)
    if directory is None:
        raise ValueError("The comparison needs its frozen formulary.")
    if any(case.get("data_kind") == "mimic_derived" for case in frozen.values()):
        # As at packing and at run time, only MIMIC cases must use the source directory's products.
        directory.require_mimic_products()
    ingredients_by_name = {product["name"]: product_ingredients(product) for product in directory.products.values()}
    available_ingredients = set().union(*ingredients_by_name.values())
    identities = ingredient_index(directory)
    reference_bytes, source_gold = _load_reference(
        reference_path, frozen, directory, validate_medications=medication_reference_path is None
    )
    med_reference_bytes, med_gold = _load_reference(
        medication_reference_path, frozen, directory, validate_medications=True
    )
    check_report_references(spec, reference_bytes, med_reference_bytes, workflow_audit=workflow_audit)
    active_med_gold = med_gold if med_gold is not None else source_gold
    summary = json.loads((batch / "batch_summary.json").read_bytes())
    from twinhospital.handoff.pharmacy_fulfilment import report_result, stored_results
    from twinhospital.linked.v4_checks import PHARMACY_CHECKS

    pharmacy_results = stored_results(batch) if spec.get("scenario_design") == DESIGN_V4 else {}
    for case in summary["cases"]:
        for profile_label, attempt in case.get("attempts", {}).items():
            row = expected.get((case["case_id"], attempt.get("config_id")))
            if row is None or profiles[attempt["config_id"]]["label"] != profile_label:
                raise ValueError("Recorded attempt falls outside its frozen assignment")
            row.update(status=attempt["status"], attempt=profile_label)
    for case, run, _, record in recorded_runs(batch, case_rows, include_prior=False):
        row = expected[case["case_id"], run["config_id"]]
        source_reference = (source_gold or {}).get(case["case_id"])
        med_reference = (active_med_gold or {}).get(case["case_id"])
        row.update(
            run_id=run["run_id"],
            status=run["status"],
            error_type=run.get("error_type"),
            failure_reason=run.get("failure_reason"),
            workflow_events=run.get("workflow_event_summary", {}),
        )
        if is_v2:
            row["prescribing_diagnosis"] = run.get("prescribing_diagnosis")
        row["initial_ed_diagnosis"] = (
            {"status": "invalidated"}
            if record.get("invalidated")
            else compare_initial_ed_diagnosis(run, source_reference)
        )
        if run["status"] != "completed":
            row["work_and_time"], row["operations"] = paper_work_measures(run)
            continue
        policy = spec.get("document_fact_verification_policy")
        cited = run.get("scenario_design") == DESIGN_V4
        assisted = profiles[run["config_id"]]["conditions"]["preconsult"]["workflow"] != "direct_consultation"
        if cited and policy and not record.get("invalidated"):
            row["intake_verification_status"] = "not_applicable"
            if assisted:
                try:
                    row["intake_fact_verification"] = document_fact_verification.verified_intake(run, policy)
                except (KeyError, TypeError, ValueError) as error:
                    row.update(intake_verification_status="unverified", intake_verification_error=str(error))
                else:
                    row["intake_verification_status"] = "verified"
        try:
            proof = verified_closure(run)
            checks = execution_checks(run, profiles[run["config_id"]], spec["models"])
            if (
                record.get("invalidated")
                or run.get("medication_names_only") is not True
                or run["medication_name_directory"] != directory.descriptor
                or not all(value for key, value in checks.items() if key not in PHARMACY_CHECKS)
                or run["artifacts"].get("ed_closure") != proof
            ):
                raise ValueError("Closure or workflow check differs from the frozen run.")
            if not set(proof["medication_names"]) <= directory.orderable_names:
                raise ValueError("The approved list contains a name outside the frozen catalogue.")
            note_consistency = note_comparisons(run, closure=proof)
            process_measures = medication_name_process_measures(run, proof)
            work_and_time, operations = paper_work_measures(run, proof)
            coherence = coherence_measures(run) if is_v2 else None
            note_edits = note_edit_measures(run) if is_v2 else None
            if med_reference is not None and med_reference != {"status": "insufficient_evidence"}:
                comparison = compare_names(proof["medication_names"], med_reference, directory.orderable_names)
                primary_comparison = (
                    compare_names(
                        coherence["primary_problem_medication_names"],
                        med_reference,
                        directory.orderable_names,
                        allow_empty=True,
                    )
                    if coherence is not None
                    else None
                )
                regimen_comparison = (
                    compare_primary_ingredients(
                        proof["medication_names"], med_reference, ingredients_by_name, available_ingredients
                    )
                    if med_gold is None
                    and "medication_evidence" in med_reference
                    and med_reference.get("scope") == PRIMARY_SCOPE
                    else None
                )
            else:
                comparison = None
                primary_comparison = None
                regimen_comparison = None
        except (WorkflowFailure, KeyError, TypeError, ValueError) as error:
            row.update(status="verification_failed", failure_reason=str(error))
            continue
        if cited:
            row["fulfilment"] = report_result(run, spec, pharmacy_results)
        versions = run["artifacts"]["medication_name_versions"]
        row.update(
            medication_names=proof["medication_names"],
            locked_note_id=proof["document_id"],
            pharmacy_returns=sum(v["review"]["decision"] == "return" for v in versions),
            comparison=comparison,
            primary_ingredient_comparison=regimen_comparison,
            note_consistency=note_consistency,
            process_measures=process_measures,
            final_disposition=compare_ed_disposition(proof, source_reference),
            work_and_time=work_and_time,
            operations=operations,
        )
        # The same verified lists again by ingredient. They are scored after the checks above, so they can neither
        # fail a row nor change its name-level comparison.
        scored_reference = med_reference if comparison is not None else None
        row["ingredient_comparison"] = ingredient_comparison(
            proof["medication_names"], scored_reference, directory.orderable_names, identities
        )
        if is_v2:
            row["coherence"] = coherence
            row["primary_problem_comparison"] = primary_comparison
            row["primary_problem_ingredient_comparison"] = ingredient_comparison(
                cast(dict[str, Any], coherence)["primary_problem_medication_names"],
                scored_reference,
                directory.orderable_names,
                identities,
                allow_empty=True,
            )
            if note_edits is not None:
                row["note_edits"] = note_edits
        rationales = run["artifacts"].get("approved_medication_rationales")
        if rationales is not None:
            row["approved_medication_rationales"] = rationales
            row["verified_signatures_with_rationale"] = len(versions)
        if run["artifacts"].get("ed_note_approved_order") is not None:
            row["openhis_note_medication_plan_verified"] = True
        if policy:
            try:
                audits = document_fact_verification.verified_audits(run, policy=policy, assisted=assisted and not cited)
            except (KeyError, IndexError, TypeError, ValueError, WorkflowFailure) as error:
                row.update(document_verification_status="unverified", document_verification_error=str(error))
            else:
                status = "structurally_verified" if "cited_note_verification" in audits else "verified"
                row.update(audits, document_verification_status=status)
        billing = receipt(run, "order.save", "order_id", proof["order_id"])["data"].get("billing_quantity")
        if billing is not None:
            row["billing_quantity"] = billing
    halt_counts, incidents = workflow_halt_summary(batch, spec, expected, summary)
    anomaly_counts = {
        **workflow_anomaly_summary(batch, spec, expected, summary),
        "batch": spec.get("batch") or batch.name,
        "session_started_at": summary.get("session_started_at"),
        "session_finished_at": summary.get("session_finished_at"),
        "workers": (spec.get("execution_policy") or {}).get("workers"),
        "code_hashes_sha256": digest(spec["code_hashes"]) if spec.get("code_hashes") else None,
    }
    recovery = None
    if batch_recovery.is_recovery(spec):
        plan = spec["linked_acceptance"]["assignment_plan"]
        batch_recovery.require_same_setup(batch_recovery.source_specification(plan), spec)
        earlier = _assignment_rows(
            plan["source_batch"],
            case_rows,
            reference_path,
            medication_reference_path=medication_reference_path,
            workflow_audit=workflow_audit,
            partition_plan=partition_plan,
        )
        expected = batch_recovery.merge_rows(earlier["rows"], expected, plan, spec["batch"])
        halt_counts = batch_recovery.merge_halt_counts(earlier["halts"], halt_counts)
        anomaly_counts = batch_recovery.merge_anomaly_counts(earlier["anomalies"], anomaly_counts)
        incidents = earlier["incidents"] + incidents
        recovery = batch_recovery.recovery_summary(earlier["recovery"], plan, spec["batch"])
    return {
        "spec": spec,
        "profiles": profiles,
        "directory": directory,
        "reference_bytes": reference_bytes,
        "medication_reference_bytes": med_reference_bytes,
        "rows": expected,
        "halts": halt_counts,
        "anomalies": anomaly_counts,
        "incidents": incidents,
        "recovery": recovery,
    }


def _group_rows(rows, profiles, task):
    grouped = defaultdict(list)
    for row in rows:
        grouped[profiles[row["config_id"]]["conditions"][task]["workflow"]].append(row)
    return grouped


def _v2_agreement_block(rows, profiles, key):
    """End-to-end medication agreement for all factors, and correct-diagnosis split for B and C only."""
    all_comp = [row[key] for row in rows if row.get(key) is not None]
    correct_rows = [row for row in rows if row.get("initial_ed_diagnosis", {}).get("group_match") is True]
    correct_comp = [row[key] for row in correct_rows if row.get(key) is not None]
    by_config = defaultdict(list)
    for row in rows:
        if row.get(key) is not None:
            by_config[profiles[row["config_id"]]["label"]].append(row[key])

    def by_task(subset, task):
        return {
            workflow: medication_agreement_summary([row[key] for row in group if row.get(key) is not None])
            for workflow, group in sorted(_group_rows(subset, profiles, task).items())
        }

    return {
        "end_to_end": {
            "overall": medication_agreement_summary(all_comp),
            "by_preconsultation": by_task(rows, "preconsult"),
            "by_documentation": by_task(rows, "documentation"),
            "by_prescribing": by_task(rows, "prescription"),
            "by_configuration": {
                label: medication_agreement_summary(items) for label, items in sorted(by_config.items())
            },
        },
        # Diagnosis precedes documentation (C) and prescribing (B); factor A can change it, so A is never split here.
        "given_correct_diagnosis": {
            "correct_diagnosis_encounters": len(correct_rows),
            "overall": medication_agreement_summary(correct_comp),
            "by_documentation": by_task(correct_rows, "documentation"),
            "by_prescribing": by_task(correct_rows, "prescription"),
        },
    }


def _emergency_v2_summary(rows, profiles, spec):
    wrong = [row for row in rows if row.get("initial_ed_diagnosis", {}).get("group_match") is False]
    return {
        "scenario_design": spec["scenario_design"],
        "prescribing_diagnosis": spec.get("prescribing_diagnosis", "own_assessment"),
        "medication_scoring_scope": "primary_problem",
        "wrong_diagnosis": {
            "total": len(wrong),
            "by_preconsultation": {w: len(g) for w, g in sorted(_group_rows(wrong, profiles, "preconsult").items())},
            "by_documentation": {w: len(g) for w, g in sorted(_group_rows(wrong, profiles, "documentation").items())},
            "by_prescribing": {w: len(g) for w, g in sorted(_group_rows(wrong, profiles, "prescription").items())},
        },
        "coherence": {
            "overall": coherence_summary(rows),
            "by_preconsultation": {
                w: coherence_summary(g) for w, g in sorted(_group_rows(rows, profiles, "preconsult").items())
            },
            "by_documentation": {
                w: coherence_summary(g) for w, g in sorted(_group_rows(rows, profiles, "documentation").items())
            },
            "by_prescribing": {
                w: coherence_summary(g) for w, g in sorted(_group_rows(rows, profiles, "prescription").items())
            },
        },
        "not_admitted": {
            "overall": not_admitted_summary(rows),
            "by_preconsultation": {
                w: not_admitted_summary(g) for w, g in sorted(_group_rows(rows, profiles, "preconsult").items())
            },
            "by_documentation": {
                w: not_admitted_summary(g) for w, g in sorted(_group_rows(rows, profiles, "documentation").items())
            },
            "by_prescribing": {
                w: not_admitted_summary(g) for w, g in sorted(_group_rows(rows, profiles, "prescription").items())
            },
        },
        "note_edits": {
            "overall": note_edit_summary(rows),
            "by_documentation": {
                w: note_edit_summary(g) for w, g in sorted(_group_rows(rows, profiles, "documentation").items())
            },
        },
        "primary_problem_medication_agreement": _v2_agreement_block(rows, profiles, "primary_problem_comparison"),
        "all_signed_medication_agreement": _v2_agreement_block(rows, profiles, "comparison"),
        "primary_problem_ingredient_agreement": _v2_agreement_block(
            rows, profiles, "primary_problem_ingredient_comparison"
        ),
        "all_signed_ingredient_agreement": _v2_agreement_block(rows, profiles, "ingredient_comparison"),
        "paired_contrasts": medication_name_paired_contrasts(rows, profiles),
    }


def write_medication_name_report(
    batch, case_rows, reference_path, output, *, medication_reference_path=None, workflow_audit=False
):
    scored = _assignment_rows(
        batch,
        case_rows,
        reference_path,
        medication_reference_path=medication_reference_path,
        workflow_audit=workflow_audit,
    )
    return _write_report(scored, Path(output))


# Specification fields in which the parts of one comparison differ, besides those a recovery batch may change.
PART_FIELDS = frozenset({"cases", "acceptance_source_patient_hashes", "pharmacy_his_project", "pharmacy_his_url"})


def require_same_comparison(first, other, partition_plan=None):
    """Refuse to merge parts that differ in anything but their cases, name, timing window, ledger and plan.

    The parts must share code, models, inputs, policies and the 27 profiles, as a recovery batch shares them with
    its source batch (batch_recovery.require_same_setup).
    """
    if partition_plan is not None:
        first, other = (partition_plan.comparison_view(spec) for spec in (first, other))
    differing = sorted(
        key
        for key in (set(first) | set(other)) - batch_recovery.VARIABLE_FIELDS - PART_FIELDS
        if first.get(key) != other.get(key)
    )
    if first["linked_acceptance"]["profiles"] != other["linked_acceptance"]["profiles"]:
        differing.append("linked_acceptance.profiles")
    observed = [
        {key: value for key, value in (spec.get("native_observation") or {}).items() if key != "workflow_policy_hash"}
        for spec in (first, other)
    ]
    if observed[0] != observed[1]:
        differing.append("native_observation")
    if differing:
        raise ValueError("The parts of one comparison must share their setup. Differs in: " + ", ".join(differing))


def merge_part_halts(parts):
    """Sum workflow halts over the parts. Each part keeps its own lineage of batches."""
    statuses = [part.get("status") for part in parts]
    merged = {
        "status": "observed"
        if set(statuses) == {"observed"}
        else next(status for status in statuses if status != "observed"),
        "by_part": parts,
        "counts": None,
    }
    if merged["status"] == "observed":
        merged["counts"] = {
            category: {
                key: sum(part["counts"][category][key] for part in parts) for key in parts[0]["counts"][category]
            }
            for category in parts[0]["counts"]
        }
    return merged


def merge_part_anomalies(parts, names):
    """Keep the recording policy and time of each source batch, including previous recovery batches."""
    batches = []
    for part, name in zip(parts, names, strict=True):
        batches.extend({**row, "part": name} for row in part.get("by_batch", [part]))
    # The same aggregation as a single chain: unknown logs propagate, and old policies never count as zero.
    return reduce(batch_recovery.merge_anomaly_counts, batches)


def merge_parts(scored, names, partition_plan=None):
    """One comparison from parts that each ran their own cases, such as one batch chain per OpenHIS instance.

    Every case lies in one part, so the within-case contrasts keep their pairs.
    """
    if len(scored) < 2:
        raise ValueError("A merged report needs at least two parts.")
    first, rows = scored[0], {}
    for part in scored:
        require_same_comparison(first["spec"], part["spec"], partition_plan)
        if (
            part["directory"].descriptor != first["directory"].descriptor
            or part["reference_bytes"] != first["reference_bytes"]
            or part["medication_reference_bytes"] != first["medication_reference_bytes"]
        ):
            raise ValueError("The parts of one comparison must share their catalogue and references.")
        if {case for case, _ in part["rows"]} & {case for case, _ in rows}:
            raise ValueError("A case appears in more than one part.")
        rows.update(part["rows"])
    if partition_plan is not None:
        partition_plan.require_complete([part["spec"]["native_partition"]["part"] for part in scored])
    recoveries = [part["recovery"] for part in scored]
    return {
        **first,
        "rows": rows,
        "halts": merge_part_halts([part["halts"] for part in scored]),
        "anomalies": merge_part_anomalies([part["anomalies"] for part in scored], names),
        "incidents": [incident for part in scored for incident in part["incidents"]],
        "recovery": {"parts": recoveries} if any(recoveries) else None,
        "parts": [
            {"batch": name, "cases": len({case for case, _ in part["rows"]}), "planned": len(part["rows"])}
            for name, part in zip(names, scored)  # noqa: B905
        ],
    }


def write_merged_medication_name_report(
    parts, reference_path, output, *, medication_reference_path=None, partition_plan=None
):
    """Report the parts of one comparison as one.

    ``parts`` lists (batch, case_rows) pairs: the last batch of each part's recovery lineage and that part's cases.
    """
    scored = [
        _assignment_rows(
            batch,
            case_rows,
            reference_path,
            medication_reference_path=medication_reference_path,
            partition_plan=partition_plan,
        )
        for batch, case_rows in parts
    ]
    plan = NativePartitionPlan(partition_plan) if partition_plan is not None else None
    return _write_report(merge_parts(scored, [Path(batch).name for batch, _ in parts], plan), Path(output))


def _write_report(scored, output):
    spec, profiles, directory = scored["spec"], scored["profiles"], scored["directory"]
    reference_bytes = scored["reference_bytes"]
    med_reference_bytes = scored["medication_reference_bytes"]
    halt_counts, incidents = scored["halts"], scored["incidents"]
    rows = list(scored["rows"].values())
    statuses = dict(Counter(row["status"] for row in rows))
    comparisons = [row["comparison"] for row in rows if row.get("comparison") is not None]
    ingredient_comparisons = [
        row["primary_ingredient_comparison"] for row in rows if row.get("primary_ingredient_comparison") is not None
    ]
    note_checks = [row["note_consistency"] for row in rows if "note_consistency" in row]
    note_counts = {
        stage: {
            field: dict(Counter(check[stage][field] for check in note_checks if field in check.get(stage, {})))
            for field in ("medication", "disposition")
        }
        for stage in ("draft", "signed")
    }
    measured = [row for row in rows if "process_measures" in row]
    by_condition = defaultdict(list)
    diagnosis_by_condition = defaultdict(list)
    prescription_by_condition = defaultdict(list)
    disposition_by_condition = defaultdict(list)
    work_by_configuration = defaultdict(list)
    for row in rows:
        conditions = profiles[row["config_id"]]["conditions"]
        diagnosis_by_condition[conditions["preconsult"]["workflow"]].append(row)
        disposition_by_condition[conditions["documentation"]["workflow"]].append(row)
        work_by_configuration[profiles[row["config_id"]]["label"]].append(row)
        if row.get("comparison") is not None:
            prescription_by_condition[conditions["prescription"]["workflow"]].append(row["comparison"])
    for row in measured:
        for task, condition in profiles[row["config_id"]]["conditions"].items():
            by_condition[(task, condition["workflow"])].append(row)
    rationale_rows = [row for row in measured if "approved_medication_rationales" in row]
    frozen_reference = sha256(reference_bytes).hexdigest() if reference_bytes is not None else None
    frozen_med_reference = sha256(med_reference_bytes).hexdigest() if med_reference_bytes is not None else None
    report = {
        "planned": len(rows),
        "assignment_statuses": statuses,
        "medication_name_list_and_note_completed": statuses.get("completed", 0),
        "reference_sha256": frozen_reference,
        "catalogue": directory.descriptor,
        "scoring_rule": SCORING_RULE,
        "initial_ed_diagnosis": initial_ed_diagnosis_summary(rows),
        "initial_ed_diagnosis_by_preconsultation": {
            workflow: initial_ed_diagnosis_summary(subset)
            for workflow, subset in sorted(diagnosis_by_condition.items())
        },
        "final_disposition": disposition_summary(rows),
        "final_disposition_by_documentation": {
            workflow: disposition_summary(subset) for workflow, subset in sorted(disposition_by_condition.items())
        },
        "work_and_time": paper_work_summary(rows),
        "operation_breakdown": operation_breakdown(rows),
        "work_and_time_by_configuration": {
            label: paper_work_summary(subset) for label, subset in sorted(work_by_configuration.items())
        },
        "app_iii_workflow_halts": halt_counts,
        "app_iii_workflow_anomalies": scored["anomalies"],
        "note_consistency": note_counts,
        "verified_openhis_note_medication_plans": sum(
            row.get("openhis_note_medication_plan_verified", False) for row in rows
        ),
        "process_measures": medication_name_process_summary(measured),
        "process_measures_by_condition": {
            f"{task}/{condition}": medication_name_process_summary(subset)
            for (task, condition), subset in sorted(by_condition.items())
        },
        "signed_rationale_verification": {
            "encounters_with_verified_drug_links": len(rationale_rows),
            "verified_drug_links": sum(len(row["approved_medication_rationales"]) for row in rationale_rows),
            "verified_signatures": sum(row["verified_signatures_with_rationale"] for row in rationale_rows),
        },
        "scored": len(comparisons),
        "fully_selectable_references": sum(c["exact_match"] is not None for c in comparisons),
        "exact_name_list_matches": sum(c["exact_match"] is True for c in comparisons),
        "medication_name_discrepancies": name_discrepancy_summary(comparisons),
        "medication_name_discrepancies_by_prescribing": {
            workflow: name_discrepancy_summary(subset) for workflow, subset in sorted(prescription_by_condition.items())
        },
        **{
            key: sum(len(c[key]) for c in comparisons)
            for key in ("matched", "missing_selectable", "additional", "unavailable_reference_names")
        },
        "medication_ingredient_agreement": ingredient_agreement(rows, profiles, ingredient_index(directory)),
    }
    if frozen_med_reference is not None:
        report["medication_reference_sha256"] = frozen_med_reference
    if spec.get("scenario_design") == DESIGN_V4:
        report["fulfilment"] = fulfilment_table(rows)
    if spec.get("scenario_design") in SOAP_DESIGNS:
        report[spec["scenario_design"].replace("-", "_")] = _emergency_v2_summary(rows, profiles, spec)
    if spec.get("document_fact_verification_policy"):
        report["document_fact_verification"] = document_fact_verification.batch_audit_summary(rows, profiles)
    if ingredient_comparisons:
        report["primary_ingredients"] = {
            "scored": len(ingredient_comparisons),
            "fully_selectable_references": sum(c["exact_match"] is not None for c in ingredient_comparisons),
            "exact_ingredient_set_matches": sum(c["exact_match"] is True for c in ingredient_comparisons),
            **{
                key: sum(len(c[key]) for c in ingredient_comparisons)
                for key in ("matched", "missing_selectable", "additional", "unavailable_reference_ingredients")
            },
        }
    if scored["recovery"]:
        report["interruption_recovery"] = scored["recovery"]
    if spec.get("study_comparison"):
        report["study_comparison"] = spec["study_comparison"]
        report["formal_experiment"] = True
    if scored.get("parts"):
        report["merged_parts"] = scored["parts"]
        if spec.get("native_partition"):
            report["partition_plan_sha256"] = spec["native_partition"]["plan_sha256"]
    if frozen_med_reference is not None:
        ref_key = sha256(f"{frozen_reference or ''}:{frozen_med_reference}".encode()).hexdigest()
    else:
        ref_key = frozen_reference
    directory_path = output / (f"medication_names_{ref_key}" if ref_key else "medication_names_workflow")
    _publish_report(
        directory_path, {"summary.json": report, "assignments.private.json": rows, "halts.private.json": incidents}
    )
    print(json.dumps(report, ensure_ascii=False))
    return report


def _publish_report(directory: Path, files: dict) -> None:
    """Publish all three files together, including when refreshing an older plain directory."""
    import fcntl

    directory.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    with TemporaryDirectory(dir=directory.parent, prefix=".report-") as temporary:
        stage = Path(temporary) / "report"
        stage.mkdir(mode=0o700)
        for name, payload in files.items():
            (stage / name).write_text(json.dumps(payload, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")

        with (directory.parent / ".report-publish.lock").open("a") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            if not directory.exists():
                stage.rename(directory)
                return
            summary = directory / "summary.json"
            if summary.exists():
                previous = json.loads(summary.read_bytes())
                identity = previous.get("medication_ingredient_agreement", {}).get("identity", {})
                if previous.get("scoring_rule") != SCORING_RULE or identity.get("rule") != INGREDIENT_RULE:
                    raise ValueError("Use a separate output directory for the new medication scoring rule")

            versions = directory / ".report-versions"
            versions.mkdir(mode=0o700, exist_ok=True)
            current = versions / "current"
            if not current.is_symlink():
                # Preserve the old files while converting their public names to stable links.
                original = versions / "a"
                original.mkdir(mode=0o700, exist_ok=True)
                for name in files:
                    if (directory / name).is_file():
                        backup = stage / ("old-" + name)
                        backup.hardlink_to(directory / name)
                        backup.replace(original / name)
                current.symlink_to(original.name, target_is_directory=True)

            # Only the inactive slot is written. A failed update can be retried in that slot.
            inactive = versions / ("b" if current.readlink() == Path("a") else "a")
            inactive.mkdir(mode=0o700, exist_ok=True)
            for name in files:
                (stage / name).replace(inactive / name)
                public = directory / name
                target = Path(".report-versions") / "current" / name
                if not public.is_symlink() or public.readlink() != target:
                    link = stage / name
                    link.symlink_to(target)
                    link.replace(public)
            pointer = stage / "current"
            pointer.symlink_to(inactive.name, target_is_directory=True)
            pointer.replace(current)
