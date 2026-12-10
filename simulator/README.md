# CAMEL simulator

The simulator runs each visit as a sequence of decisions by the patient, physician, and pharmacist. The frozen case determines what each role can see. The hospital adapter submits clinical actions to OpenHIS and reads the resulting records. [Case format](../data/README.md) · [OpenHIS backend and interfaces](../openhis/README.md)

[Run an experiment](#run-an-experiment) · [Configuration templates](config/)

## Clinical roles

| Role | Responsibility |
| --- | --- |
| [Patient](agents/patient_agent.py) | Answers questions from the patient view of the case. |
| [Treating physician](agents/doctor_agent.py) | Interviews the patient, finalizes the prescription, addresses pharmacist feedback, and signs the note. |
| [Pharmacist](agents/pharmacist_agent.py) | Reviews medication decisions signed by the ED physician and returns issues to that physician. |

The encounter runner schedules these roles and their AI tools. The adapter registers the patient and verifies the signed orders and locked chart. The ED episode closes when the physician’s disposition is read back with that chart. [Encounter coordinator](agents/coordinator.py) · [Shared CAMEL session](agents/base_agent.py)

## AI tools

| Tool | Role in the visit |
| --- | --- |
| Intake | Collects history from the patient. A factorial ED batch freezes one report per patient and uses it for both A2 and A3. |
| Prescribing | In B2, proposes a regimen after evidence review. In B3, reviews the physician's proposed regimen. |
| Documentation | Drafts the note from physician dictation in C2 or from the encounter dialogue and physician addendum in C3. |

The selected workflow controls when the physician sees each tool's output. [AI tools](agents/ai_tools.py) · [Conditions and inputs](../study/README.md)

## Encounter sequence

| Stage | Action |
| --- | --- |
| Registration and intake | Create a patient and encounter. The assigned intake condition determines when the physician can read an AI report. |
| Consultation and prescribing | The physician assesses the main problem and reads the eligible chart evidence. Comorbidities, allergies, and prior medication inform selection. The physician then signs a nonempty prescription using the shared formulary. On the structured-order path, the simulator returns duplicate regimen lines to the original physician for merging with their reasons before every signature; a name-based signature that repeats a name gets a format error instead. The pharmacist reviews the signed version. The physician addresses each returned concern and re-signs the revised prescription at the same decision. |
| Documentation | Each writer receives the original ED reports the treating physician has reviewed. C2 adds the physician’s dictation. C3 adds the encounter dialogue and the physician’s addendum. The treating physician reviews and signs the note. |
| ED disposition and closure | The physician chooses the destination after the first complete draft, with the draft in view, and then reviews and signs the note. Match the signed prescription and locked document to the current patient and encounter and recover the disposition from the signed content. |

During consultation, the physician can inspect dated results, ask the patient about symptoms and medication use, and retrieve historical records. The physician reads the verified opening summary and searches dated chart evidence by keyword when additional information is needed. On the structured-order path, OpenHIS retains prior signed versions, records inactive withdrawn lines, and identifies the current version; name-based runs write only the approved list, and returned versions stay in the trace. The episode uses the final approved version. The historical medication reference is reserved for scoring.

`emergency-v2` changes this sequence. The physician records the diagnosis after the interview, and the S, O and A note is written and confirmed before prescribing. The names and the disposition are signed together, and the system writes the Plan after pharmacist approval. From the consultation start, every input of the physician, the documentation and prescribing tools and the pharmacist shows the triage vital signs and the released ED results with their values. [Changes by condition](../study/README.md#emergency-v2)

## Source

| Component | Entry point |
| --- | --- |
| Role prompts and model calls | [Clinical agents](agents/) · [Role selection](sandbox/experiments/linked/actors.py) · [CAMEL provider](sandbox/experiments/linked/camel_provider.py) |
| Workflow selection and execution | [Clinical conditions](sandbox/experiments/linked/scenario_design.py) · [Coordinator](agents/coordinator.py) · [Stage implementation](sandbox/experiments/linked/clinical.py) |
| Hospital operations | [FHIR R4 bridge](sandbox/experiments/linked/fhir_his.py) · [OpenHIS connector](sandbox/experiments/linked/native_his.py) |
| Case input and reporting | [Input preparation](handoff/inputs.py) · [Experiment runner](handoff/run.py) · [ED reports](handoff/medication_name_results.py) · [Outpatient report](handoff/reader_report.py) |

The source setting is the ED. This OpenHIS distribution uses its ambulatory registration and document services to persist the simulation. Its administrative registration transaction creates the visit identifier. The ED endpoint measures the signed clinical record, orders and destination. Ward admission and medication settlement are outside the measured episode. The legacy `outpatient-v2` configuration retains its paid endpoint.

New runs fingerprint the Python source trees in `agents/`, `handoff/`, `results/`, `sandbox/` and `tools/`. This changes the code fingerprint for new runs. Recover frozen runs with their tagged release.

Every dispatched model call settles its budget reservation. A transport failure with unknown usage accounts for the reserved upper bound.

## Run an experiment

A comparison uses Python 3.12 on macOS or Linux, Docker Compose v2, the OpenHIS 2.0.5 runtime and a model endpoint compatible with Chat Completions. The role model drives the patient, physician and pharmacist. One tool model serves the assisted conditions throughout the comparison.

### Install the runtime

Start in the TwinHospital root directory extracted from the software archive. Set `OPENHIS_RUNTIME_ARCHIVE` to your OpenHIS 2.0.5 runtime archive. Keep the same shell open for the remaining steps. [OpenHIS deployment](../openhis/README.md)

```sh
cd simulator
WORK="$HOME/twinhospital-work"
mkdir -p "$WORK"
tar -xzf "$OPENHIS_RUNTIME_ARCHIVE" -C "$WORK"
OPENHIS="$WORK/openhis-reader"
export TZ=Asia/Shanghai

python3.12 -m venv .venv
.venv/bin/python -m pip install -r requirements.txt
```

### Pack the cases

Set `ED_COHORT` to the prepared single-prescription cohort produced by [case preparation](../data/README.md#index-ed-encounter). Pack its manifest and the OpenHIS fixtures for the same formulary.

```sh
.venv/bin/python -m handoff.inputs pack \
  --manifest "$ED_COHORT/manifest.json" --assets "$OPENHIS" --output "$WORK/inputs" \
  --diagnosis-catalog "$ED_DIAGNOSIS_MAPPING" \
  --catalog "$ED_COHORT/catalog.json" \
  --fixture "$ED_COHORT/products.sql"
```

Set `ED_DIAGNOSIS_MAPPING` to the matching diagnosis mapping from the authorized preparation workspace. The cohort's product fixture and native product map use the same MIMIC medication directory. The packer includes the authorized `history.private.sqlite` beside the manifest and records its checksum. To specify its location explicitly, use `--historical-examples`. For one visit, supply `--case`. Case paths are relative to the manifest. Each output directory holds one frozen private input bundle. [Case preparation](../data/README.md#index-ed-encounter)

### Configure the models

Copy the provider template to `$WORK` and edit that copy. [Provider template](config/provider.custom.example.json)

```sh
PROVIDER="$WORK/provider.local.json"
cp -n config/provider.custom.example.json "$PROVIDER"
```

| Setting | Value |
| --- | --- |
| `endpoint`, `credential_scope.endpoint` | Use the same API base in both fields, ending before `/chat/completions`. Use HTTPS for a remote endpoint. |
| `role_model`, `tool_models.tool_a` | Set model IDs accepted and returned by your endpoint. Agents and tools can use the same model. |
| `generation_policy.models` | Provide one entry for each model. Set its supported token-limit field, context and completion sizes, and request parameters. |
| `pricing_cny_per_million_tokens`, `pricing_evidence` | Set the input and output rates, including billed reasoning, and record their source. The template's zero rates are for a no-charge local endpoint. |

The API must return assistant JSON, the model identifier, completion status and token counts. The [Ollama profile](config/provider.ollama.example.json) uses Gemma 4 26B for clinical roles and Gemma 4 12B for AI tools, with 262,144 context tokens and a 32,768-token completion ceiling. Install the specified model variants before using this profile. Real cases of the `emergency-v2` study use the [vLLM profile](config/provider.vllm.example.json) (`local_runtime: "vllm"`), serving Qwen3.8-27B-FP8 at a loopback endpoint with thinking disabled and per-action `json_schema` constrained decoding ([models and data handling](../study/SOAP_WORKFLOW.md#models-and-data-handling)). For restricted datasets, set `ED_DATA_POLICY` to the endpoint's processing record. [Processing record template](config/data_policy.example.json)

### Run the comparison

The comparison below uses `emergency-v1` over FHIR R4. It assigns every source case to all 27 workflow combinations. Use a fresh batch name and output directory for each run. The `configure` command writes `run.local.json` in that directory for the runner's `--config` argument. [Hospital interfaces](../openhis/README.md#hospital-interfaces)

```sh
.venv/bin/python -m handoff.inputs configure \
  --bundle "$WORK/inputs" --assets "$OPENHIS" --provider "$PROVIDER" --data-policy "$ED_DATA_POLICY" \
  --mode comparison --scenario-design emergency-v1 --his-interface fhir-r4 --medication-names-only --verify-document-facts \
  --batch ed_01 --output "$WORK/ed_01"

RUN="$WORK/ed_01/run.local.json"
.venv/bin/python -m handoff.run --config "$RUN" provision
.venv/bin/python -m handoff.run --config "$RUN" set-key
.venv/bin/python -m handoff.run --config "$RUN" check
.venv/bin/python -m handoff.run --config "$RUN" run --execute
.venv/bin/python -m handoff.run --config "$RUN" status
.venv/bin/python -m handoff.run --config "$RUN" audit --observe-native
.venv/bin/python -m handoff.run --config "$RUN" report --reference "$ED_COHORT/reference.private.json"
```

Enter the API key at the hidden prompt. A loopback endpoint without authentication accepts a local placeholder. Keep OpenHIS running through the state audit, which reads each signed order, locked note and disposition record back from OpenHIS. The ED summary and private encounter comparisons appear under `$WORK/ed_01/ed_results/`. [Report contents and denominators](../results/README.md)

The report charges fixed seconds per activity. To rebuild physician time from the traces at measured human speeds, run `.venv/bin/python -m handoff.timeline "$WORK/ed_01" --output "$WORK/ed_01/timeline.json"` after the audit. Its parameters are in [config/timing_parameters.json](config/timing_parameters.json), and it compares workflows within cases. `--calibrate FITTED` fits the calibration parameters on the A1–B1–C1 runs to the ED audit-log medians and writes them as a parameter file for `--parameters`. With `--output` in the same command, the report uses the fitted values. For a complete comparison split across recovery chains, supply the terminal directories (`<output>/batches/<batch>` for each part) and add `--final-batches` to select each final trace once. Keep its output with the run outputs. [Post-hoc timeline reconstruction](../study/SOAP_WORKFLOW.md#post-hoc-timeline-reconstruction)

The flag `--verify-document-facts` enables source citations at drafting and review, preserves a receipt for the assisted intake report, and scores the first note and native locked note separately. It requires `--medication-names-only`. The citation instructions change the draft text. In `emergency-v1` the physician sees the first complete draft when choosing the disposition. All reports and traces containing source text remain within the authorized data environment. [Verification and denominators](../results/README.md#document-fact-verification)

To run the SOAP-ordered design, pass `--scenario-design emergency-v2` with `--medication-names-only`. Name-only runs of either design need `--his-interface native` or `fhir-r4`, because the WS/T 846.8 order message needs a dose. `--prescribing-diagnosis` chooses what the prescriber treats: `own_assessment`, the default, uses the physician's recorded diagnoses, and `assigned` uses the assigned ED diagnosis. `configure` writes the setting into `run.local.json`. The runner records it in the run specification and in every result, and refuses it for other designs. When reporting `emergency-v2`, pass `--reference "$ED_COHORT/reference.private.json"` for diagnosis and disposition together with `--medication-reference "$CLINICIAN_FORM"` for medication-name scoring. [Visit order and checks](../study/SOAP_WORKFLOW.md#implementation)

The separate nine-condition medication/disposition protocol remains available through `handoff.rx_study` and `handoff.rx_batch`. Its assignments and results belong to that protocol.

For offline note verification, run `.venv/bin/python -m sandbox.experiments.linked.note_verifier RUN_DIRECTORY --output PRIVATE_VERDICTS.json` from `simulator/`. Add `--key-facts REVIEWED.json` for the clinician-reviewed checklist. The command prints counts for each note version and saves detailed verdicts in the private output. [Scoring rules and denominators](../study/NOTE_VERIFIER.md#offline-scoring-policy-v31)

### Recover an interrupted comparison

A comparison can end early in two ways:
- **Stop.** A frozen model service, the budget, an operator stop file or a workflow halt ends the runner normally, and the runner writes the batch summary. The encounters in flight finish first.
- **Runner exit.** A power loss, crash or kill leaves the batch without a summary and its OpenHIS observation session open.

```sh
# After a runner exit only:
.venv/bin/python -m handoff.run --config "$RUN" close
# Only when the batch left its OpenHIS instance quarantined:
.venv/bin/python -m handoff.run --config "$RUN" reconcile
# After any early end:
.venv/bin/python -m handoff.run --config "$RUN" plan-recovery --batch ed_01_r1 --output "$WORK/ed_01_r1"
RUN_R1="$WORK/ed_01_r1/run.local.json"
.venv/bin/python -m handoff.run --config "$RUN_R1" check
.venv/bin/python -m handoff.run --config "$RUN_R1" run --execute
.venv/bin/python -m handoff.run --config "$RUN_R1" audit --observe-native
.venv/bin/python -m handoff.run --config "$RUN_R1" report --reference "$ED_COHORT/reference.private.json"
```

**Workflow halts**
- A halt stops new dispatch. Every assignment not yet started is recorded as `not_run_workflow_halt`.
- The batch specification freezes the halt policy in `execution_policy.app_iii_halt_logging`. A batch keeps the policy it was configured with.
- New name-based batches use `encounter_anomalies_per_assignment_v1`:
  - A model service interruption or an OpenHIS write or readback anomaly halts at its first occurrence. So does a same-encounter resume that reaches its limit.
  - An anomaly of the encounter itself (repeated interaction, model output format, clinical evidence delivery, prescription encoding or validation) does not halt. The session log records it as `workflow_anomaly_recorded`. The attempt keeps its status, and a technical failure gets its fresh retry in the same batch. That retry also counts the technical failures of earlier batches in the chain.
  - A failed model call is a model service interruption, unless the service answered (HTTP 200) with a response the encounter could not use. A completion cut at its length limit is then `model_output_length_limit`, and reasoning returned when disabled or an invalid final-channel boundary is `model_output_channel_invalid`. Both are model output format anomalies, and the attempt stays a final failure. The run records the provider's reason code as `model_call_failure_code`.
  - A rate breaker halts with reason `encounter_anomaly_rate` when anomalies recur more often than a tolerated rate (rule `binomial_tail_v1`). With k anomalies among the n attempts settled in the dispatcher session, it halts when P(X ≥ k) for X ~ Binomial(n, p₀) is below 0.001. One reason code is tested with p₀ = 5%, and all recorded anomalies together with p₀ = 10%. A tail equal to 0.001 does not halt.
  - One reason code halts at 3 anomalies among 3 or 4 settled attempts, 5 among 10, 9 among 50, 14 among 100 and 22 among 200. All recorded anomalies together halt at 4 among 4 or 5, 6 among 10, 14 among 50, 21 among 100 and 35 among 200.
  - The halt records the test, k, n, the tail probability, the tolerated rate and the false alarm probability.
  - An attempt settles when it returns with a result. A pause for a same-encounter resume does not count, and a fresh retry counts as a new attempt.
  - `execution_policy.encounter_anomaly_dispatch` freezes the categories, the model call reason codes and the breaker rule with its parameters. A runner refuses a breaker rule it does not apply. [Module](sandbox/experiments/linked/workflow_events.py)
- Batches configured earlier use `first_classified_terminal_anomaly_per_session`. The first classified anomaly of a session halts, every failed model call is a model service interruption, and a fresh retry counts only the batch's own attempts.

**`close`**
- It writes the summary of an exited runner. It dispatches nothing.
- It refuses a batch that a live runner still holds.
- An attempt that saved its result before the exit is recorded from that result, as the runner would have recorded it.
- It applies the batch's halt policy to those results in the order they were saved, after the attempts that the session log already counts. A halt found this way is recorded with `recorded_after_runner_exit`.
- An assignment that was in flight is recorded as `interrupted_process_exit`. It is never continued, because its hospital effects are unknown.
- It ends the observation session only if no OpenHIS request was in flight. Otherwise the instance stays quarantined until the write is reconciled, and `plan-recovery` refuses.

**`reconcile`**
- A write that OpenHIS refuses, or that goes unanswered, quarantines the instance during a run too. The runner stops new dispatch under either halt policy; every attempt still in flight fails at its next write, which is never sent.
- `reconcile` releases the quarantine and closes the batch's observation session as usual only when every unresolved request left no trace:
  - its request window holds no committed row (the window stays framed, so a late commit would land there);
  - the rows in its scope equal the snapshot taken before it;
  - at least 10 minutes have passed since it ended.
- Otherwise it changes nothing, and a person reconciles the instance. It refuses a batch that a runner holds and an instance that belongs to another batch or deployment.
- The observation journal records the evidence (`business_request_reconciled`), and the batch summary's `native_observation` records the reconciliation. [Module](handoff/native_reconcile.py)

**`plan-recovery`**
- It writes a new run configuration.
- The configuration reuses the source configuration's inputs, provider profile, key file, OpenHIS instance and budget ledger. The cost cap therefore covers the whole chain, and a recovery after a budget stop does not launch until the ledger is reviewed.
- It gets its own batch, model-call log and launcher state, and a fresh dispatch window of the same length.
- The output directory must lie outside the checkout or in a Git-ignored path.
- Do not run `provision` again.

The recovery batch reruns, as new encounters, only assignments without a final result:

| Source status | Rerun |
| --- | --- |
| `not_run_*`: never started | Yes |
| `interrupted_process_exit`, `interrupted_requires_audit`, `waiting_retry`, `stopped_provider` or `stopped_budget`, or a failure from `ProviderUnavailable` or `BudgetExceeded` | Yes |
| A failure only because another request had quarantined OpenHIS (`Instance observation unresolved`) | Yes |
| A technical failure within the retry limit whose fresh retry did not finish, or was never queued because the batch ended first. An OpenHIS reply with an HTTP error status counts as a technical failure (`openhis_request_refused`). | Yes |
| `completed`, `failed`, `incomplete_clinical_decision`, `driver_error`, or `waiting_retry` at its retry limit | No |

An assignment with a final result is never rerun, including a failed one. Choosing reruns by outcome would bias the comparison.

The retry limit covers the whole chain. Each plan row records `prior_technical_attempts`, the assignment's technical failures in earlier batches. A rerun after a technical failure is that assignment's one fresh retry, so a second technical failure is final. Plans written before this count existed get it from the chain's batch summaries.

**Running the recovery batch**
- It copies the source batch's frozen intake reports, so all workflows of a case keep one shared report.
- The runner refuses a recovery batch whose specification differs from the source in anything other than the batch name and the dispatch window. That includes the code hashes, so do not change the code between a batch and its recovery, except through a registered code amendment. [Module](sandbox/experiments/linked/batch_recovery.py)

**Code amendments**

The `ed_continuation_journal_v1` amendment changes persistence in new `emergency-v2` encounters. Each encounter appends its request intent before dispatch and records its response before continuing. The JSON Lines journal compresses large records independently when compression saves space. Replay validates each committed record. A partial final record leaves the preceding durable state in effect. Recovery reads the journal in order and refuses an unresolved business write under the existing reconciliation rules. Older `continuation.json` snapshots keep their original reader. The native and protocol adapters write their private state as one-line JSON. Recovery retains the existing final assignments across the switch.

The encounter journal holds an exclusive directory lock through each dispatch and persists a successful response before releasing it. A second dispatcher that opens the encounter during the operation receives an error. The holder explicitly unlocks its completed operation so that an idle subprocess inheriting the descriptor during `fork` cannot prolong the lock. A process resuming after `fork` opens its own journal and follows the ordinary replay checks.

- `plan-recovery --amendment NAME` plans a recovery batch that runs under a code change registered in `batch_recovery.AMENDMENTS`.
- `plan-recovery` refuses the amendment if the current code differs from the source batch in any file the amendment does not list, or does not differ at all.
- The plan records the amendment and the old and new hashes of its files. The runner and `report` accept that code difference and no other.
- A recovery of a batch that ran under an amendment continues under it: plain `plan-recovery` carries the declaration forward and refuses other code. Declaring the amendment again is refused, because it would rerun assignments the amendment batch already finished.
- The plan covers every assignment of the chain's first batch and reads each one's latest record anywhere in the chain. Besides the usual reruns, it reruns every assignment whose attempts in the chain the change could have altered, whatever their result. Every other result stays final.
- Technical failures before the first altered attempt still count against the retry limit. The failures before a recovery batch count as that batch's plan recorded them, so a later amendment keeps an earlier amendment's count.
- `plan-recovery` stops if an assignment outside the amendment completed only after more technical retries than the limit. A person decides how to count those assignments.
- An amendment may change only how recorded attempts are classified, or which assignments are dispatched. It then alters no attempt, and its plan applies the current rules to every assignment's latest record in the chain.
- In the registered server study, the amendment release is installed in its own directory. Its receipt and manifest go in `chains/TAG/amendments/NAME/`, and `python -m sandbox.experiments.linked.native_partition register-amendment --plan PLAN --amendment NAME`, run from that release, pins its record in the chain state. It refuses a release that differs from the registered one beyond the amendment's files, documentation and tests.
- The recovery batch then runs its code from the amendment release on the registered OpenHIS deployment: the inherited `deploy` folder and the registered `docker` stand-in on `PATH`. Any other batch outside the registered release is refused.

| Amendment | Change | Reruns |
| --- | --- | --- |
| `report_reading_fact_excerpt_v1` | A report-reading receipt that selects an intake fact and quotes a verbatim excerpt of it is accepted. The excerpt ignores case and spacing, and may not start or end inside a Latin word or a number. Earlier code accepted only the whole fact value. The retry limit counts across the chain. | Every A2 or A3 assignment with a rejected physician report-reading reply in any attempt of the chain |
| `openhis_quarantine_recovery_v1` | A failure only because another request had quarantined OpenHIS is an interruption. An OpenHIS reply with an HTTP error status is a technical failure. Earlier code kept both as final failures. Earlier technical failures count as each batch's plan recorded them. | None beyond the usual reruns, applied to the latest record of every assignment in the chain |
| `encounter_anomaly_dispatch_v1` | Batches dispatch under `encounter_anomalies_per_assignment_v1` (**Workflow halts** above): an encounter's own anomaly, including a model call that returned an unusable response, is recorded instead of halting, and a rate breaker halts. The run records the reason code of a failed model call. Earlier code halted at the first classified anomaly and counted every failed model call as a model service interruption. | None beyond the usual reruns, applied to the latest record of every assignment in the chain |
| `continuation_lock_release_v1` | The encounter continuation releases its file locks explicitly (above). Earlier code only closed the descriptor, and a helper forked in that window kept the lock, so the next step of the encounter failed with `Another dispatcher is using this encounter continuation`. Registered for `ed100_v3_srv03` but never run: its rule missed the refusals recorded as driver errors. | Every assignment with an attempt that failed with that refusal, as a new isolated encounter |
| `continuation_lock_release_v2` | The same code change, replacing `continuation_lock_release_v1`. | Every assignment with an attempt that ended with that refusal, as a new isolated encounter: a `failed` attempt whose failure reason, in its record or saved run, is the refusal, or a `driver_error` dispatch with that failure reason and no saved run |

**Reports and audits**
- `report` on the recovery configuration merges the chain. Each assignment's row comes from the last batch that ran it.
- The summary's `interruption_recovery` lists the batches, what each recovery batch reran and any code amendment it ran under.
- A recovery batch can itself be closed and recovered.
- Audit each batch with its own configuration. `audit --observe-native` checks only that batch's encounters.

**Several parts of one comparison**
- A comparison can run as several parts, each with its own cases, batch chain and OpenHIS instance. Batches on one instance queue behind each other, so parts run faster.
- `report --merge CONFIG` reports the parts as one comparison. Give the last configuration of each chain, one `--merge` per further part, and an `--output` folder apart from each part's own results.
- The parts must share code, models, inputs, policies, profiles, catalogue and references, and no case may appear in two parts. The report then counts every assignment once, and each case keeps all its workflows for the within-case contrasts.
- A part whose last batch reran assignments under a declared code amendment compares on the code it was planned under, the amendment's files at their source hashes, so it merges with parts that needed no rerun.
- The summary's `merged_parts` lists each part's last batch, cases and assignments. `interruption_recovery` holds each part's chain, and `app_iii_workflow_halts` sums the halts with each part's counts under `by_part`.

```sh
.venv/bin/python -m handoff.run --config "$PART1_LAST" report --merge "$PART2_LAST" --merge "$PART3_LAST" \
  --reference "$ED_COHORT/reference.private.json" --medication-reference "$CLINICIAN_FORM" --output "$MERGED"
```

### Frozen emergency-v3 server run

Use `--scenario-design emergency-v3`, a single frozen release and a native OpenHIS instance per runner. A routed native plan binds each part to its cases and authorized endpoint before model calls. For the 100-case paper comparison, run `python -m sandbox.experiments.linked.native_partition register-study --plan PLAN` from the installed release's simulator directory before starting any part. Supply the same `plan.json` with `--partition-plan` when combining the terminal batches for reporting or time reconstruction. [Server protocol](../study/EMERGENCY_V3.md)

After `final` and the reports, compute the [analysis plan](../study/EMERGENCY_V3.md#analysis-plan) with `handoff/post_run_analysis.py`. Run it by path from `simulator/`. `PYTHONPATH` names the simulator folder whose code a step uses: main's verifier is v3.2, and the registered release's is v3.1.

```sh
export PYTHONPATH="$PWD"
A=handoff/post_run_analysis.py
.venv/bin/python $A select TIPS... --partition-plan PLAN --output selection.private.json
.venv/bin/python $A notes selection.private.json --output notes_v32.private.json
PYTHONPATH="$RELEASE/simulator" .venv/bin/python $A notes selection.private.json --output notes_v31.private.json
.venv/bin/python $A analyze --rows REPORT/assignments.private.json --summary REPORT/summary.json \
  --selection selection.private.json --notes notes_v32.private.json --notes-v31 notes_v31.private.json \
  --output analysis.private.json
```

- Run `select` and `analyze` once on the final tips for the primary analysis, and once on the registered batches' tips with their report for the study as registered.
- `select` follows attempt records as the report does, so it never reads a saved trace that no record links. The note verifier's own command scores every `run.json` in a folder, so give it explicit files for study data.
- `analyze` checks that its A and C estimates and 95% intervals equal the registered report's, and takes the Bonferroni-adjusted intervals from the same draws.
- `review` takes the same inputs as `analyze` with `--output-dir` and writes the blinded clinician workbook and its private key. The workbook shows sampled statements with the evidence visible when they were written, and the reference label of each case that most workflows miss. It names no arm or workflow.
- `replicates` takes the complete set's report rows, selection and v3.2 note scores, and the same three files of each repeat batch (`--repeat ROWS SELECTION NOTES`, once per batch). It compares runs of one case two at a time: replicate pairs of A1–B1–C1, single-factor pairs and natural replicates ([replicate runs](../study/EMERGENCY_V3.md#replicate-runs)).
- Every step writes a private file and prints counts only.

### Run a comparison as recovery chains

On a Linux host with [native OpenHIS](deploy/openhis-native/README.md), `tools.batch_chains` runs a whole comparison as several recovery chains, one per OpenHIS instance and port. Each part's first batch runs through `tools/native_batch.sh`. When a batch ends, the watcher closes it after a runner exit, reconciles an instance it left quarantined, then plans, checks and runs the next batch, `TAG_pK_rJ`, until every assignment of the part has a final result. The tool reads only statuses, counts, stop codes, error lines of `handoff.run` and file existence from the batches, and prints no case content.

Set the variables of `native_batch.sh` first: `TH_WORK`, `TH_OPENHIS_ASSETS`, `TH_PROVIDER`, `TH_DATA_POLICY`, `TH_API_KEY_FILE` and the optional ones. `prepare` records them in the plan, with any `TH_NATIVE_*` setting of the docker stand-in, so every later command reaches the same instances. It records the key file's path, never the key.

```sh
.venv/bin/python -m tools.batch_chains prepare ed100 --manifest "$ED_COHORT/manifest.json" --parts 3 \
  --first-port 28150 --inherit-native "$TH_WORK/inputs-ed100" -- --workers 12
.venv/bin/python -m tools.batch_chains start ed100
.venv/bin/python -m tools.batch_chains status ed100
```

For one local model endpoint per part, pass `--part-route PART PROVIDER_JSON POLICY_JSON` once per part at preparation. Each pair uses an existing provider profile and its endpoint-specific policy. The tool records the endpoint and file hashes, checks the hashes before launching the first batch, and probes that part's endpoint after a service interruption. With these options, `TH_PROVIDER` and `TH_DATA_POLICY` are optional. The model transport checks the configured policy when a role opens its session.

Preparation verifies each part's bundle against the current source file hashes. The workspace serializes preparation across tags to reserve unique ports. Each launch is recorded before the detached process starts. Recovery commands check the saved OpenHIS project and port against the part's plan. Settings from a later shell cannot change the native state directory.

| Command | Effect |
| --- | --- |
| `prepare TAG --manifest M --parts N --first-port P [--inherit-native B] [--split interleave\|contiguous] [-- OPTIONS]` | Splits the manifest's cases into N parts and packs one bundle per part, `inputs-TAG-pK`. `interleave`, the default, gives case i to part i mod N, which spreads the groups over the parts. `contiguous` gives ranges. Part K uses port P+K−1, which must lie in 28082–28199 and belong to no other chains. OPTIONS go to `handoff.inputs configure`. |
| `start TAG [--no-watch]` | Runs each new part's first batch, `TAG_pK`, and starts the watcher in the background. |
| `watch TAG [--interval 60]` | The watcher. One runs per tag. It exits when every part is done or held. |
| `status TAG [--detail]` | One line per part: state, current batch, assignments the batch started with, assignments left after its last ended batch and hold code. `--detail` adds the hold details. |
| `stop TAG` | The watcher exits after its current tick. Running batches continue. |
| `pause TAG --reason R` | Requests an operator stop of every running batch, or of a batch as soon as its runner starts. R is `implementation_repair`, `user_stop` or `resource_interruption`. Encounters in flight finish, and the rest are recorded as not run. Every active part is then held. |
| `release TAG (PART... \| --all) [--amendment NAME]` | Resumes held parts. The watcher handles each part's ended batch again. An operator or budget stop of that batch no longer holds it, and the next recovery batch runs under the amendment, if given. A batch whose run never began starts again (`run_not_started`). |

The plan and state are in `$TH_WORK/chains/TAG/`, and the log is `$TH_WORK/logs/TAG_chains.log`. Each batch's wrapper logs to `$TH_WORK/logs/BATCH_run.log`, which ends with `BATCH_DONE`. A part waits while the batch's runner works, even after `BATCH_DONE`, so `close` never ends a live batch. After a provider stop, a part waits until `GET <endpoint>/models` answers 200 or 401. The endpoint is the `/v1` API of `TH_VLLM_URL`, or the provider profile's `endpoint`. After a quarantine, a part waits until a late commit can be ruled out.

A held part waits for a person:

| Hold | Cause |
| --- | --- |
| `wrapper_exited` | The batch's wrapper ended without `BATCH_DONE`, and no process works on the batch. A runner that outlives its wrapper keeps the part waiting. The detail is the wrapper's last line. |
| `run_not_started` | The run ended before it created its batch folder, for example on a failed model probe, a closed dispatch window or a ledger stop. The detail is the error line of `run --execute`. `release` plans a recovery batch again from its source batch, under the next index. It runs a first batch again with `run-batch` if `native_batch.sh` reached its run. Otherwise, remove the batch folder and its OpenHIS project first; `release` then runs `native_batch.sh` again. |
| `close_failed` | `close` failed after a runner exit. |
| `operator_stop` · `paused` | The batch ended on an operator stop, or a pause arrived after the batch had ended. |
| `budget_stop` | The budget stopped the batch. |
| `provider_stops_repeated` | Four batches in a row ended on a provider stop. |
| `reconcile_refused` | `reconcile` refused the quarantined instance for a reason other than a possible late commit. |
| `plan_refused` | The recovery planner refused the batch. |
| `no_progress` | Two batches in a row ended without a new final result. |
| `launch_refused` | A prepared provider profile or policy changed. Restore the prepared files before releasing the part. |
| `next_batch_exists` | The next batch's folder exists, and the watcher did not create it. |
| `plan_recovery_failed` · `check_failed` · `launch_failed` | `plan-recovery` or `check` failed, or the next batch did not start. A folder that `plan-recovery` created keeps its index, so `release` plans under the next one. |
| `internal_error` | Handling the part failed in three ticks in a row. |

To change the code during a run:
1. Run `pause TAG --reason implementation_repair`.
2. Wait until `status` shows every part held or done. The watcher then exits.
3. Update the checkout.
4. Run `release TAG --all --amendment NAME` with an amendment registered in `batch_recovery.AMENDMENTS`. `release` refuses an amendment while a watcher runs, because a watcher keeps the code it started with.

The final assignment count follows the recovery planner. Status lists the recorded audit and report exits for ended batches separately, including failures and missing exit records.

Batches, logs and chain state stay on the host's disk under `$TH_WORK`, and a container rebuild loses them. They hold traces of credentialed cases, so back them up from an authorized machine.

### Baseline visits and alternative references

In the name-based ED protocol, the
physician and prescribing AI see exact catalogue names. The physician signs a nonempty name list,
and the pharmacist reviews it. The adapter resolves each approved name to the first exact match in the
frozen catalogue. OpenHIS receives the product identifier and one catalogue unit for its internal
simulated billing. The readback records this quantity as a system default and scoring excludes it.
The physician supplies only the drug name. Dose, route and frequency are left blank.
Completion requires readback of the issued prescription and the locked note.
If the working diagnosis code cannot be verified, the physician can reformulate the catalogue
lookup and explicitly confirm a returned code for the same clinical diagnosis.
Report these runs with the MIMIC reference file to compare the recorded primary-order names. Supply a
clinician reference with a `medication_names` array for each case ID to score the same signed lists again.
Signed names preserve catalogue capitalization. The outcome comparison uses the canonicalized spelling defined by the [name scorer](handoff/prescription_reference.py). The MIMIC report also
compares the active ingredients in the documented primary regimen with those of the signed
catalogue products. It reports coverage gaps separately for literal names and active ingredients.
With either reference, the report also scores the signed catalogue names by active ingredient under
`catalogue-ingredients-v2`. Name-only orders carry no signed route. Use a fresh `--output` directory
to rescore an older report. [Ingredient agreement and denominators](../results/README.md#emergency-department-study)

Adding `--quick` to `handoff.inputs configure` selects three complete workflows per case (`A1–B1–C1`, `A2–B2–C2` and `A3–B3–C3`). The command above selects the full comparison. Set `--workers` at configuration time to select parallelism. With more than five workers, a remote endpoint must space request starts at least one second apart. A loopback endpoint, such as local Ollama or an SSH tunnel to a vLLM server, is not paced. [Workflow definitions](../study/README.md)

To run one baseline visit per case, choose `--mode linked` with its own batch name and output directory. Use `provision`, `set-key`, `run --execute`, `status` and `audit --observe-native`. The batch directory includes `batch_summary.json` and an index to each encounter's `run.json`.

### Fictional example

From the simulator directory, after installing the runtime, generate and freeze a fictional fixture:

```sh
.venv/bin/python -m handoff.prepare_synthetic --output "$WORK/fictional"
.venv/bin/python -m handoff.inputs pack \
  --manifest "$WORK/fictional/manifest.json" --assets "$OPENHIS" \
  --output "$WORK/fictional-inputs"
```

These commands check case preparation and input packing without model calls. The outpatient fixture uses the built-in simulated formulary.

A fictional ED case tries either ED design on any endpoint, because it holds no credentialed data. It has the same layout as a prepared ED case: a patient story that the chart repeats, three report waves and one prescribing checkpoint at ED departure. Its formulary uses generic names (`FICT-` codes), and its diagnosis list uses public ICD-10-CM titles. Its reference is a plausible answer for the invented case, not a clinician judgement.

```sh
.venv/bin/python -m handoff.prepare_synthetic_ed --output "$WORK/fict-ed"
.venv/bin/python -m handoff.inputs pack \
  --manifest "$WORK/fict-ed/manifest.json" --assets "$OPENHIS" --output "$WORK/fict-ed-inputs" \
  --diagnosis-catalog "$WORK/fict-ed/diagnosis_mapping.json" --catalog "$WORK/fict-ed/catalog.json" \
  --fixture "$WORK/fict-ed/products.sql" --fixture "$WORK/fict-ed/conditions.sql"
```

Configure it as in [Run the comparison](#run-the-comparison), without `--data-policy`, and pass `--reference "$WORK/fict-ed/reference.fictional.json"` to `report`. The report requires MIMIC directory products only for batches with MIMIC cases.
