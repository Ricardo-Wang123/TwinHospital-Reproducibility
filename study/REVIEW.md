# Implementation review

1. Check that the manifest contains unique patient and case keys, 20 patients per principal-condition group, one prescribing target and one decision per encounter. Freeze the case, formulary and historical reference before dispatch.
2. Check that the Gemma checkpoint, weight digest, generation settings and seed are bound to the run. The assisted report has one preparation identity per patient. A2 and A3 use the same report hash and distinct release sequences.
3. Follow the proposal and signature calls. B2 provides initial advice to the physician. B3 transmits the physician's proposal to the assistant and transmits the resulting advice back to the physician. The physician signs one nonempty set of distinct available catalogue names.
4. Inspect native registration, order creation and issue receipts. Patient, visit, native request IDs, status and product names must agree with the signed selection. Score these rows against the separate reference. Preserve failed or incomplete assignments in the completion counts.
5. Check that the full plan has 900 distinct patient–workflow assignments at seed 17. Review the four mutually exclusive prescription categories and paired patient comparisons. The fictional test scores the same signed rows against an alternative-drug reference and a reference requiring both drugs. It also checks capitalization, corrupted model routing and incomplete panels.

Run the checks from the software root.

```sh
PYTHONPATH=simulator python3.12 -m pytest -q tests
```

[Trial verifier](../simulator/sandbox/experiments/linked/prescribing_trial.py) · [Study regression tests](../tests/test_prescribing_study.py) · [Scoring](../simulator/handoff/rx_scores.py)
