# Implementation review

## Review the study path

The study reports `emergency-v2`. `emergency-v1` stays in the code for earlier runs.

1. Read [the workflow conditions](README.md), [the SOAP-ordered design](SOAP_WORKFLOW.md), [the ED case inputs](../data/README.md) and [the outcome definitions](../results/README.md).
2. Follow the [visit order](../src/twinhospital/agents/coordinator.py) into the [`emergency-v2` visit](../src/twinhospital/linked/soap_visit.py). The physician interviews the patient. The reassessment results are then released, and the physician records the diagnosis alone. The S, O and A sections are written and confirmed. The names are signed with the disposition. The system then writes the Plan and locks the note. The physician reads the opening summary and searches dated chart evidence by keyword. A search with no match leaves the fact unknown. Check the [response contracts](../src/twinhospital/linked/response_contracts.py) and the [model routing](../src/twinhospital/linked/actors.py).
3. Inspect [name-based prescribing](../src/twinhospital/linked/medication_names.py) and the [drug-to-evidence binding](../src/twinhospital/linked/medication_rationale.py). Each signed name cites a recorded problem and the evidence the prescriber saw. The pharmacist reviews every signed version and returns concerns to the same physician. Only the approved name list reaches OpenHIS. Returned versions remain in the trace.
4. Check the [execution checks](../src/twinhospital/linked/scenario_design.py) and `soap_visit.CHECKS`, which prove from the trace that the assigned workflow happened. Check the closure verifier (`soap_visit.verified_closure`), which proves completion by OpenHIS readback. Confirm that the evaluator references never reach a role or tool input ([input boundary](../src/twinhospital/visibility.py)).
5. Inspect the [document verifier](../src/twinhospital/linked/document_fact_verification.py) and the [name-based report](../src/twinhospital/handoff/medication_name_results.py). The verifier scores the intake report against the elicited facts and each note version against the evidence available to its author.
6. Inspect [interruption recovery](../src/twinhospital/linked/batch_recovery.py). A recovery batch reruns only assignments without a final result, and the report merges the batches ([procedure](../docs/simulator.md#recover-an-interrupted-comparison)).
7. Run the [fictional input check](../docs/simulator.md#fictional-example) and the tests. Run a live test in a separate local OpenHIS instance with a fresh batch name.

From the repository root, use Python 3.12 with the simulator dependencies and pytest, on macOS or Linux. On Windows, use WSL.

```sh
uv sync
uv run pytest -q tests
uv run pytest -q -m "not slow and not camel" tests
uv run ruff check
uv run ruff format --check
uv run pyright
```

## Clinician assessment

The `emergency-v2` medication reference is a clinician form with one answer per case ([evaluation references](../data/README.md#evaluation-references-for-emergency-v2)).

To collect further judgments within the authorized data environment, run `uv run python -m twinhospital.handoff.clinician_review` from the repository root. Give it `--cohort`, a fresh `--output` directory and a private `--sheet-inputs` path. The review pages show the principal-condition stratum, the clinical evidence before prescribing, the medication history and the fixed allergy record. The tabular inputs list the same orderable products as the simulator.

The opening medication section lists documented entries. An undocumented opening list is labeled `No medication record`. Medication records released later become queryable at their recorded availability time.

Reviewers independently enter whether medication is indicated, the indicated formulary names, complete reasonable alternatives, and the clinical basis or missing information. Preserve independent judgments for adjudication. Case packets and reviewer annotations stay in the same credentialed-data environment as the cohort.
