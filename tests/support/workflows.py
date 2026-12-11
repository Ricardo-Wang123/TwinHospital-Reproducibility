"""Fictional workflows for the test suite."""

from tests.support.encounters import SoapActors, SoapHIS, profile_for, soap_case, visit_order_holds
from tests.support.pharmacy import Pharmacy
from tests.support.prescribing import MODELS, catalogue
from twinhospital.linked import emergency, soap_visit
from twinhospital.linked import scenario_design as design
from twinhospital.linked.clinical import LinkedEncounterRunner
from twinhospital.linked.ed_protocol import POST_SIGNATURE_REVIEW, PROTOCOL
from twinhospital.linked.formulary_search import FormularyDirectory
from twinhospital.linked.linked_acceptance import linked_profiles


def profiles_v3():
    return linked_profiles(MODELS["tool_models"], factorial=True, scenario_design=design.EMERGENCY_V3)[0]


def run_profile(
    tmp_path,
    label,
    conditions,
    actors=None,
    *,
    scenario_design=design.EMERGENCY_V3,
    pharmacy_npc=True,
    backend=None,
    run_id=None,
):
    directory = FormularyDirectory(catalogue())
    case = soap_case(directory)
    case["his_initial"]["time_basis"].update(
        ed_order_action_protocol=PROTOCOL, ed_pharmacy_review=POST_SIGNATURE_REVIEW
    )
    runner = LinkedEncounterRunner(
        actors or SoapActors(),
        backend or SoapHIS(Pharmacy(tmp_path / "native") if scenario_design == emergency.DESIGN_V4 else None),
        medication_directory=directory,
        close_prescription_loop=True,
        medication_names_only=True,
        verify_document_facts=True,
        scenario_design=scenario_design,
        pharmacy_npc=pharmacy_npc,
        shared_intake_directory=tmp_path / "intake",
        output_dir=tmp_path / "runs",
    )
    run = runner.run_case(
        case, run_id=run_id or "fixture-" + scenario_design.removeprefix("emergency-") + ":" + label, **conditions
    )
    assert run["status"] == "completed", run.get("failure_reason")
    profile = profile_for(label, conditions, run)
    checks = design.execution_checks(run, profile, MODELS)
    assert set(soap_visit.CHECKS) | set(design.V3_EXECUTION_CHECKS) <= checks.keys()
    from twinhospital.linked.v4_checks import PHARMACY_CHECKS

    assert all(ok for name, ok in checks.items() if name not in PHARMACY_CHECKS), checks
    assert run["scenario_design"] == scenario_design and visit_order_holds(run)
    assert emergency.verified_closure(run)["disposition_record"]["code"] == "admit"
    return run, profile, case


def packed_v3_bundle(tmp_path, monkeypatch):
    import sys

    from twinhospital.handoff import inputs, prepare_synthetic_ed

    source, bundle, assets = (tmp_path / name for name in ("source", "bundle", "assets"))
    prepare_synthetic_ed.write(source)
    for name in inputs.RELEASE_REQUIRED:
        file = assets / name
        file.parent.mkdir(parents=True, exist_ok=True)
        file.write_text("fictional release marker")
    monkeypatch.setattr(
        sys,
        "argv",
        list(
            map(
                str,
                [
                    "inputs",
                    "pack",
                    "--manifest",
                    source / "manifest.json",
                    "--assets",
                    assets,
                    "--output",
                    bundle,
                    "--catalog",
                    source / "catalog.json",
                    "--diagnosis-catalog",
                    source / "diagnosis_mapping.json",
                    "--fixture",
                    source / "products.sql",
                    "--fixture",
                    source / "conditions.sql",
                ],
            )
        ),
    )
    inputs.main()
    return bundle, assets


def configure_v3(monkeypatch, bundle, assets, dest, *extra):
    import sys

    from twinhospital.handoff import inputs

    monkeypatch.setattr(
        sys,
        "argv",
        list(
            map(
                str,
                [
                    "inputs",
                    "configure",
                    "--bundle",
                    bundle,
                    "--assets",
                    assets,
                    "--output",
                    dest,
                    "--batch",
                    "fictional-ed-v3",
                    "--mode",
                    "comparison",
                    "--scenario-design",
                    design.EMERGENCY_V3,
                    "--medication-names-only",
                    "--verify-document-facts",
                    "--prescribing-diagnosis",
                    "own_assessment",
                    *extra,
                ],
            )
        ),
    )
    inputs.main()
