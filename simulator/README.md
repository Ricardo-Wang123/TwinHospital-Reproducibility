# Prescribing study runner

Run commands below from the `simulator` directory with Python 3.12 and the dependencies in `requirements.txt`. Use `handoff.rx_study` to freeze inputs and score results, and `handoff.rx_batch` to dispatch the formal queue. It runs the nine paired ED workflows using the same local `gemma4:26b-a4b-it-qat` model for every role. The runner records the installed weight digest from the local Ollama service. An isolated OpenHIS instance returns the visit registration, issued medication names and final physician-selected ED disposition. [Native deployment](../openhis/README.md)

## Run an experiment

Set `ED_COHORT` to the aligned, private single-prescription input directory, `RX_STUDY` to a new private output directory, `OPENHIS_ACCOUNTS` to the credential file for the isolated native instance and `LOCAL_DATA_POLICY` to the existing site configuration for the local endpoint. The cohort contains the cases, shared formulary, native product mapping and `reference.private.json`. The private clinical files are supplied through authorized data preparation. [Case preparation](../data/README.md)

```sh
python -m handoff.rx_study plan --pack "$ED_COHORT" --study "$RX_STUDY"

python -m handoff.rx_batch --study "$RX_STUDY" --workers 4 \
  --profile config/prescribing.gemma.json --data-policy "$LOCAL_DATA_POLICY" \
  --credentials "$OPENHIS_ACCOUNTS" --diagnosis-mapping "$OPENHIS_DIAGNOSIS_MAPPING"

python -m handoff.rx_study score --study "$RX_STUDY" --comparison mimic \
  --reference "$ED_COHORT/reference.private.json" --output "$RX_STUDY/scores-mimic"
```

Set `OPENHIS_DIAGNOSIS_MAPPING` to the diagnosis mapping loaded into the study instance through `--diagnosis-mapping` if it differs from the packaged mapping. Initialize OpenHIS with the native products matching the cohort's `catalog.json` and `products.sql`. The plan and score commands need no inference service. The batch prepares each shared intake once, releases its worker on a recoverable interruption, and places that assignment at the end of the queue. Restart the same batch command to resume its durable queue. Completed assignments retain their signed outputs. Each interrupted case keeps its original run ID and prior native effects. A rejected format or repeated lookup can receive technical correction feedback at that step, with the original clinical input hash checked before inference. The queue retains the rejected attempt and its observed model time. An unresolved native write or failed readback check stops new dispatch for reconciliation. A repeatedly failing model step is held for repair while independent work continues. The queue journal is stored under `$RX_STUDY/queue`. A clinical mismatch never triggers a retry.

During a corrective retry, the physician can select the identifier of a fact in the delivered intake report. After a repeated disposition-stage chart query, each subsequent lookup form carries the requests already answered in that stage and the released test index. It permits a fresh keyword, another eligible source or an available next page. The physician can register either ED destination at every step. After a repeated medication lookup, the current role can select a retrieved drug, search another name or name fragment in the full shared catalogue, or open a remaining page. A previously returned page stays closed for that decision. The recovery receipt records the correction type and the original and submitted input hashes. A provider-confirmed truncated corrective response retains its measured time and its original request binding.

For individual debugging, the `handoff.rx_study intake` command prepares one report per patient at seed 101. The run command dispatches one encounter at seed 17 per patient and workflow. Use `--case` or `--condition` (for example `A3-B2`) to narrow dispatch. Repeating a completed assignment verifies its stored issuance. A continuation uses the original encounter identity.

After independent physician review, set `CLINICIAN_SHEET` to the completed private workbook. The returned workbook uses the sheet `最终用药` and columns `病例编号` and `最终用药（填写）`. Use `and`, a line break or `、` between required groups and `or` between alternatives within one group. For example, `a and b or c` requires a plus either b or c. The evaluator recognizes whole catalogue names, including compound names containing the word “and”, before splitting medication groups. Separate lines can disambiguate distinct products. The JSON equivalent accepts an array under `medication_names` for a fixed set or a string under `medication_expression` for choices. Scoring ignores capitalization. A blank answer remains pending. The explicit entries `无需用药` and `资料不足` record no medication and insufficient evidence, respectively.

```sh
python -m handoff.rx_study freeze-clinician --study "$RX_STUDY" --reference "$CLINICIAN_SHEET"
python -m handoff.rx_study score --study "$RX_STUDY" --comparison clinician \
  --reference "$CLINICIAN_SHEET" --output "$RX_STUDY/scores-clinician"
```

Both score directories contain a summary and the private encounter-level scores. Compare `signed_readback_sha256` across summaries to verify that both comparisons used the same prescriptions. Intake, inference and OpenHIS signing run once per assignment. [Measures](../results/README.md)

The intake assessment and the assigned condition for medication selection are recorded separately. If the physician explicitly confirms that no returned code fits the working diagnosis, the encounter journal preserves the original assessment, proposed code and lookup response. OpenHIS receives a diagnosis record only when the physician confirms a matching primary code. Medication issuance and ED disposition each require their own verified OpenHIS readback.

The simulated patient selects information from the fact identifiers released for that question and can report missing information. A model response that reaches the output limit before completion leaves the decision pending. The dispatcher can resume that step with the same input, retaining earlier decisions and elapsed time. Run `python3 -m handoff.rx_retry_counts --study "$RX_STUDY"` to count encounter stops by reason and condition. The report lists shared intake interruptions separately because multiple workflows use each intake.

## Fictional example

```sh
cd ..
PYTHONPATH=simulator python3.12 -m pytest -q tests/test_prescribing_study.py
```

The fixture takes one fictional patient through nine workflows once and supplies simulated native receipts. Archived three-seed prescribing plans support retrospective scoring. The retained three-stage protocols in `handoff.run` support their previous artifacts. The current `handoff.rx_study` protocol adds a shared ED disposition task after medication issuance. Use a new study directory for this protocol. Earlier medication-only artifacts remain scorable under their original plans.
