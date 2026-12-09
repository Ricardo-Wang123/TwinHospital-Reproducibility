# Implementation review

## Review the study path

The study reports `emergency-v2`. `emergency-v1` stays in the code for earlier runs.

1. Read [the workflow conditions](README.md), [the SOAP-ordered design](SOAP_WORKFLOW.md), [the ED case inputs](../data/README.md) and [the outcome definitions](../results/README.md).
2. Follow the [visit order](../simulator/agents/coordinator.py) into the [`emergency-v2` visit](../simulator/sandbox/experiments/linked/soap_visit.py). The physician interviews the patient. The reassessment results are then released, and the physician records the diagnosis alone. The S, O and A sections are written and confirmed. The names are signed with the disposition. The system then writes the Plan and locks the note. The physician reads the opening summary and searches dated chart evidence by keyword. A search with no match leaves the fact unknown. Check the [response contracts](../simulator/sandbox/experiments/linked/response_contracts.py) and the [model routing](../simulator/sandbox/experiments/linked/actors.py).
3. Inspect [name-based prescribing](../simulator/sandbox/experiments/linked/medication_names.py) and the [drug-to-evidence binding](../simulator/sandbox/experiments/linked/medication_rationale.py). Each signed name cites a recorded problem and the evidence the prescriber saw. The pharmacist reviews every signed version and returns concerns to the same physician. Only the approved name list reaches OpenHIS. Returned versions remain in the trace.
4. Check the [execution checks](../simulator/sandbox/experiments/linked/scenario_design.py) and `soap_visit.CHECKS`, which prove from the trace that the assigned workflow happened. Check the closure verifier (`soap_visit.verified_closure`), which proves completion by OpenHIS readback. Confirm that the evaluator references never reach a role or tool input ([input boundary](../simulator/sandbox/experiments/visibility.py)).
5. Inspect the [document verifier](../simulator/sandbox/experiments/linked/document_fact_verification.py) and the [name-based report](../simulator/handoff/medication_name_results.py). The verifier scores the intake report against the elicited facts and each note version against the evidence available to its author.
6. Inspect [interruption recovery](../simulator/sandbox/experiments/linked/batch_recovery.py). A recovery batch reruns only assignments without a final result, and the report merges the batches ([procedure](../simulator/README.md#recover-an-interrupted-comparison)).
7. Run the [fictional input check](../simulator/README.md#fictional-example) and the tests. Run a live test in a separate local OpenHIS instance with a fresh batch name.

From the repository root, use Python 3.12 with the simulator dependencies and pytest, on macOS or Linux. On Windows, use WSL.

```sh
PYTHONPATH=simulator python -m pytest -q tests
```

## Clinician assessment

The `emergency-v2` medication reference is a clinician form with one answer per case ([evaluation references](../data/README.md#evaluation-references-for-emergency-v2)).

To collect further judgments within the authorized data environment, run `python -m handoff.clinician_review` from the simulator directory. Give it `--cohort`, a fresh `--output` directory and a private `--sheet-inputs` path. The review pages show the principal-condition stratum, the clinical evidence before prescribing, the medication history and the fixed allergy record. The tabular inputs list the same orderable products as the simulator.

The opening medication section lists documented entries. An undocumented opening list is labeled `No medication record`. Medication records released later become queryable at their recorded availability time.

Reviewers independently enter whether medication is indicated, the indicated formulary names, complete reasonable alternatives, and the clinical basis or missing information. Preserve independent judgments for adjudication. Case packets and reviewer annotations stay in the same credentialed-data environment as the cohort.
