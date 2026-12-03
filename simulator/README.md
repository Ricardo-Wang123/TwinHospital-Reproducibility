# Prescribing study runner

Run commands below from the `simulator` directory with Python 3.12 and the dependencies in `requirements.txt`. The formal entry point is `python -m handoff.rx_study`. It runs the nine paired ED workflows using the same local `gemma4:26b-a4b-it-qat` model for every role. The runner records the installed weight digest from the local Ollama service. A separate OpenHIS instance provides registration and issued-order readbacks. [Native deployment](../openhis/README.md)

## Run an experiment

Set `ED_COHORT` to the aligned, private single-prescription input directory, `RX_STUDY` to a new private output directory, `OPENHIS_ACCOUNTS` to the credential file for the isolated native instance and `LOCAL_DATA_POLICY` to the existing site configuration for the local endpoint. The cohort contains the cases, shared formulary, native product mapping and `reference.private.json`. The private clinical files are supplied through authorized data preparation. [Case preparation](../data/README.md)

```sh
python -m handoff.rx_study plan --pack "$ED_COHORT" --study "$RX_STUDY"

python -m handoff.rx_study intake --study "$RX_STUDY" \
  --profile config/prescribing.gemma.json --data-policy "$LOCAL_DATA_POLICY"

python -m handoff.rx_study run --study "$RX_STUDY" \
  --profile config/prescribing.gemma.json --data-policy "$LOCAL_DATA_POLICY" \
  --credentials "$OPENHIS_ACCOUNTS"

python -m handoff.rx_study score --study "$RX_STUDY" --comparison mimic \
  --reference "$ED_COHORT/reference.private.json" --output "$RX_STUDY/scores-mimic"
```

Use the diagnosis mapping loaded into the study instance through `--diagnosis-mapping` if it differs from the packaged mapping. Initialize OpenHIS with the native products matching the cohort's `catalog.json` and `products.sql`. The plan and score commands need no inference service. The intake command prepares one report per patient at seed 101. The run command dispatches one encounter at seed 17 per patient and workflow. Use `--case` or `--condition` (for example `A3-B2`) to narrow dispatch. Repeating a completed assignment verifies its stored issuance. A continuation uses the original encounter identity.

After independent physician review, set `CLINICIAN_SHEET` to the completed private workbook. The returned workbook uses the sheet `最终用药` and columns `病例编号` and `最终用药（填写）`. Use `and`, a line break or `、` between required groups and `or` between alternatives within one group. For example, `a and b or c` requires a plus either b or c. The evaluator recognizes whole catalogue names, including compound names containing the word “and”, before splitting medication groups. Separate lines can disambiguate distinct products. The JSON equivalent accepts an array under `medication_names` for a fixed set or a string under `medication_expression` for choices. Scoring ignores capitalization. A blank answer remains pending. The explicit entries `无需用药` and `资料不足` record no medication and insufficient evidence, respectively.

```sh
python -m handoff.rx_study freeze-clinician --study "$RX_STUDY" --reference "$CLINICIAN_SHEET"
python -m handoff.rx_study score --study "$RX_STUDY" --comparison clinician \
  --reference "$CLINICIAN_SHEET" --output "$RX_STUDY/scores-clinician"
```

Both score directories contain a summary and the private encounter-level scores. Compare `signed_readback_sha256` across summaries to verify that both comparisons used the same prescriptions. Intake, inference and OpenHIS signing run once per assignment. [Measures](../results/README.md)

## Fictional example

```sh
cd ..
PYTHONPATH=simulator python3.12 -m pytest -q tests/test_prescribing_study.py
```

The fixture takes one fictional patient through nine workflows once and supplies simulated native receipts. Archived three-seed prescribing plans support retrospective scoring. The retained three-stage protocols in `handoff.run` support their previous artifacts. The formal two-stage study uses `handoff.rx_study`.
