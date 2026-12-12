# CAMEL simulator

The simulator runs each visit as a sequence of decisions by the patient, physician, and pharmacist. The frozen case determines what each role can see. The hospital adapter submits clinical actions to OpenHIS and reads the resulting records. [Case format](../data/README.md) · [OpenHIS backend and interfaces](../openhis/README.md)

[Run an experiment](#run-an-experiment) · [Configuration templates](../src/twinhospital/config/) · [V3 results and v4 configuration in Chinese](emergency-v3-case-and-verifier.zh-CN.md)

## Clinical roles

| Role | Responsibility |
| --- | --- |
| [Patient](../src/twinhospital/agents/patient_agent.py) | Answers questions from the patient view of the case. |
| [Treating physician](../src/twinhospital/agents/doctor_agent.py) | Interviews the patient, finalizes the prescription, addresses pharmacist feedback, and signs the note. |
| [Pharmacist](../src/twinhospital/agents/pharmacist_agent.py) | Reviews medication decisions signed by the ED physician and returns issues to that physician. |

The encounter runner schedules these roles and their AI tools. The adapter registers the patient and verifies the signed orders and locked chart. The ED episode closes when the physician’s disposition is read back with that chart. [Encounter coordinator](../src/twinhospital/agents/coordinator.py) · [Shared CAMEL session](../src/twinhospital/agents/base_agent.py)

## AI tools

The commands and recorded workflows use A for consultation, B for prescribing and C for documentation. The [paper and ward replay](../study/EMERGENCY_V3.md#factor-letters) reverse B and C.

| Tool | Role in the visit |
| --- | --- |
| Intake | Collects history from the patient. A factorial ED batch freezes one report per patient and uses it for both A2 and A3. |
| Prescribing | In B2, proposes a regimen after evidence review. In B3, reviews the physician's proposed regimen. |
| Documentation | Drafts the note from physician dictation in C2 or from the encounter dialogue and physician addendum in C3. |

The selected workflow controls when the physician sees each tool's output. [AI tools](../src/twinhospital/agents/ai_tools.py) · [Conditions and inputs](../study/README.md)

## Encounter sequence

| Stage | Action |
| --- | --- |
| Registration and intake | Create a patient and encounter. The assigned intake condition determines when the physician can read an AI report. |
| Consultation | The physician interviews the patient, sees the reassessment results and records the diagnosis. |
| Documentation | The physician confirms Subjective, Objective and Assessment under the assigned documentation condition. |
| Prescribing and closure | The physician signs medication names and the disposition. The pharmacist reviews the signed decision. OpenHIS stores the approved order, locked disposition and final note. |

## Source

| Component | Entry point |
| --- | --- |
| Role prompts and model calls | [Clinical agents](../src/twinhospital/agents/) · [Role selection](../src/twinhospital/linked/actors.py) · [CAMEL provider](../src/twinhospital/linked/camel_provider.py) |
| Workflow selection and execution | [Clinical conditions](../src/twinhospital/linked/scenario_design.py) · [Coordinator](../src/twinhospital/agents/coordinator.py) · [Stage implementation](../src/twinhospital/linked/clinical.py) |
| Hospital operations | [FHIR R4 bridge](../src/twinhospital/linked/fhir_his.py) · [OpenHIS connector](../src/twinhospital/linked/native_his.py) |
| Case input and reporting | [Input preparation](../src/twinhospital/handoff/inputs.py) · [Experiment runner](../src/twinhospital/handoff/run.py) · [ED reports](../src/twinhospital/handoff/medication_name_results.py) · [Workflow audit](../src/twinhospital/tools/audit_linked_workflows.py) |

The source setting is the ED. This OpenHIS distribution uses its ambulatory registration and document services to persist the simulation. Its administrative registration transaction creates the visit identifier. The ED endpoint measures the signed clinical record, orders and destination. The measured clinical episode ends at verified closure. Ward admission remains outside the simulation. V4 reports subsequent settlement and dispensing separately.

New runs fingerprint every Python source file under `src/twinhospital/`. Recover frozen runs with their tagged release.

Every dispatched model call settles its budget reservation. A transport failure with unknown usage accounts for the reserved upper bound.

## Run an experiment

A comparison uses Python 3.12 on macOS or Linux, Docker Compose v2, the OpenHIS 2.0.5 runtime and a model endpoint compatible with Chat Completions. The role model drives the patient, physician and pharmacist. One tool model serves the assisted conditions throughout the comparison.

### Install the runtime

Start at the root of the TwinHospital repository or extracted archive. Set `OPENHIS_RUNTIME_ARCHIVE` to your OpenHIS 2.0.5 runtime archive. Keep the same shell open for the remaining steps. [OpenHIS deployment](../openhis/README.md)

```sh
WORK="$HOME/twinhospital-work"
mkdir -p "$WORK"
tar -xzf "$OPENHIS_RUNTIME_ARCHIVE" -C "$WORK"
OPENHIS="$WORK/openhis-reader"
export TZ=Asia/Shanghai

uv sync --frozen
```

### Pack the cases

Set `ED_COHORT` to the prepared single-prescription cohort produced by [case preparation](../data/README.md#index-ed-encounter). Pack its manifest and the OpenHIS fixtures for the same formulary.

```sh
uv run twinhospital-inputs pack \
  --manifest "$ED_COHORT/manifest.json" --assets "$OPENHIS" --output "$WORK/inputs" \
  --diagnosis-catalog "$ED_DIAGNOSIS_MAPPING" \
  --catalog "$ED_COHORT/catalog.json" \
  --fixture "$ED_COHORT/products.sql"
```

Set `ED_DIAGNOSIS_MAPPING` to the matching diagnosis mapping from the authorized preparation workspace. The cohort's product fixture and native product map use the same MIMIC medication directory. The packer includes the authorized `history.private.sqlite` beside the manifest and records its checksum. To specify its location explicitly, use `--historical-examples`. For one visit, supply `--case`. Case paths are relative to the manifest. Each output directory holds one frozen private input bundle. [Case preparation](../data/README.md#index-ed-encounter)

### Configure the models

Copy the provider template to `$WORK` and edit that copy. [Provider template](../src/twinhospital/config/provider.custom.example.json)

```sh
PROVIDER="$WORK/provider.local.json"
cp -n src/twinhospital/config/provider.custom.example.json "$PROVIDER"
```

| Setting | Value |
| --- | --- |
| `endpoint`, `credential_scope.endpoint` | Use the same API base in both fields, ending before `/chat/completions`. Use HTTPS for a remote endpoint. |
| `role_model`, `tool_models.tool_a` | Set model IDs accepted and returned by your endpoint. Agents and tools can use the same model. |
| `generation_policy.models` | Provide one entry for each model. Set its supported token-limit field, context and completion sizes, and request parameters. |
| `pricing_cny_per_million_tokens`, `pricing_evidence` | Set the input and output rates, including billed reasoning, and record their source. The template's zero rates are for a no-charge local endpoint. |

The provider returns assistant JSON, model identity, completion status and token counts. The registered server comparison uses a local vLLM endpoint with action-specific JSON schemas. Set `ED_DATA_POLICY` to the processing record for that endpoint. [vLLM profile](../src/twinhospital/config/provider.vllm.example.json) · [Data policy](../src/twinhospital/config/data_policy.example.json)

### Run the comparison

The comparison uses `emergency-v3` over FHIR R4. It assigns every source case to all 27 workflow combinations. Use a fresh batch name and output directory for each run. The `configure` command writes `run.local.json` in that directory for the runner's `--config` argument. [Hospital interfaces](../openhis/README.md#hospital-interfaces)

```sh
uv run twinhospital-inputs configure \
  --bundle "$WORK/inputs" --assets "$OPENHIS" --provider "$PROVIDER" --data-policy "$ED_DATA_POLICY" \
  --mode comparison --scenario-design emergency-v3 --his-interface fhir-r4 --medication-names-only --verify-document-facts \
  --batch ed_01 --output "$WORK/ed_01"

RUN="$WORK/ed_01/run.local.json"
uv run twinhospital-run --config "$RUN" provision
uv run twinhospital-run --config "$RUN" set-key
uv run twinhospital-run --config "$RUN" check
uv run twinhospital-run --config "$RUN" run --execute
uv run twinhospital-run --config "$RUN" status
uv run twinhospital-run --config "$RUN" audit --observe-native
uv run twinhospital-run --config "$RUN" report --reference "$ED_COHORT/reference.private.json"
```

Enter the API key at the hidden prompt. A loopback endpoint without authentication accepts a local placeholder. Keep OpenHIS running through the state audit, which reads each signed order, locked note and disposition record back from OpenHIS. The ED summary and private encounter comparisons appear under `$WORK/ed_01/ed_results/`. [Report contents and denominators](../results/README.md)

#### Reconstruct physician time

The report assigns fixed seconds to each activity. After the audit, use the timeline to estimate physician time from recorded actions and [human-speed parameters](../src/twinhospital/config/timing_parameters.json). It compares workflows within each case.

```sh
uv run python -m twinhospital.handoff.timeline "$WORK/ed_01" --output "$WORK/ed_01/timeline.json"
```

- `--calibrate FITTED` fits parameters to ED audit-log medians using A1–B1–C1 encounters. Reuse the file with `--parameters FITTED`. Supplying `--output` during calibration applies the fitted values immediately.
- For a comparison split across recovery chains, supply one terminal directory (`<output>/batches/<batch>`) per part with `--final-batches`. Use `--partition-plan PLAN` for a routed comparison. Keep the timeline with the run outputs.

The frozen v3 study uses timeline v1.2, which treats four inputs as chart text. Version 1.3 classifies every v3 input. Version 1.4 also replays v4 physician edits and counts citations displayed during review. [Reconstruction method](../study/SOAP_WORKFLOW.md#post-hoc-timeline-reconstruction) · [Frozen study](../study/EMERGENCY_V3.md)

The [v4 methods guide in Chinese](emergency-v4-methods.zh-CN.md) walks through a fictional timing example, within-case comparisons and the limits of agreement between roles using the same model.

#### Verify documents

For v3, the flag `--verify-document-facts` enables source citations at drafting and review, preserves a receipt for the assisted intake report, and scores the first note and native locked note separately. It requires `--medication-names-only`. The citation instructions change the draft text.

The ED design defaults to `emergency-v3`. The prescriber uses the physician’s recorded diagnoses under `own_assessment` or the assigned ED diagnosis under `assigned`. For dual-reference scoring pass `--reference "$ED_COHORT/reference.private.json" --medication-reference "$CLINICIAN_FORM"`. [Server protocol](../study/EMERGENCY_V3.md) For v4, see [cited note checks and field review](../results/README.md#emergency-v4-runs).

For offline v3 note verification, run `uv run python -m twinhospital.linked.note_verifier RUN_DIRECTORY --output PRIVATE_VERDICTS.json` from the repository root. Add `--key-facts REVIEWED.json` for the clinician-reviewed checklist. The command prints counts for each note version and saves detailed verdicts in the private output. [Scoring rules and denominators](../study/NOTE_VERIFIER.md#offline-scoring-policy)

### Recover an interrupted comparison

A comparison can end early in two ways:
- **Stop.** A frozen model service, the budget, an operator stop file or a workflow halt ends the runner normally, and the runner writes the batch summary. The encounters in flight finish first.
- **Runner exit.** A power loss, crash or kill leaves the batch without a summary and its OpenHIS observation session open.

```sh
# After a runner exit only:
uv run twinhospital-run --config "$RUN" close
# Only when the batch left its OpenHIS instance quarantined:
uv run twinhospital-run --config "$RUN" reconcile
# After any early end:
uv run twinhospital-run --config "$RUN" plan-recovery --batch ed_01_r1 --output "$WORK/ed_01_r1"
RUN_R1="$WORK/ed_01_r1/run.local.json"
uv run twinhospital-run --config "$RUN_R1" check
uv run twinhospital-run --config "$RUN_R1" run --execute
uv run twinhospital-run --config "$RUN_R1" audit --observe-native
uv run twinhospital-run --config "$RUN_R1" report --reference "$ED_COHORT/reference.private.json"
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
  - `execution_policy.encounter_anomaly_dispatch` freezes the categories, the model call reason codes and the breaker rule with its parameters. A runner refuses a breaker rule it does not apply. [Module](../src/twinhospital/linked/workflow_events.py)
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
- The observation journal records the evidence (`business_request_reconciled`), and the batch summary's `native_observation` records the reconciliation. [Module](../src/twinhospital/handoff/native_reconcile.py)

**`plan-recovery`**
- It writes a new run configuration.
- The configuration reuses the source configuration's inputs, provider profile, key file, OpenHIS instance and budget ledger. The cost cap therefore covers the whole chain, and a recovery after a budget stop does not launch until the ledger is reviewed.
- It gets its own batch, model-call log and launcher state, and a fresh dispatch window of the same length.
- The output directory must lie outside the checkout or in a Git-ignored path.
- Do not run `provision` again.

The recovery batch reruns, as new encounters, only assignments without a final result. The outcome table in `outcomes.py` applies the retry limit to the recorded status and failure evidence. A continuation-lock refusal stays final under ordinary recovery. The registered lock amendments select the attempts their rules cover.

| Source status | Rerun |
| --- | --- |
| `not_run_*`: never started | Yes |
| `interrupted_process_exit`, `interrupted_requires_audit`, `waiting_retry`, `stopped_provider` or `stopped_budget`, or a failure from `ProviderUnavailable` or `BudgetExceeded` | Yes |
| A failure only because another request had quarantined OpenHIS (`Instance observation unresolved`) | Yes |
| A technical failure within the retry limit whose fresh retry did not finish, or was never queued because the batch ended first. An OpenHIS reply with an HTTP error status counts as a technical failure (`openhis_request_refused`). | Yes |
| `completed`, `failed`, `incomplete_clinical_decision`, `driver_error`, or `waiting_retry` at its retry limit | No |

Ordinary recovery retains every final result, including failures. Only a registered [code amendment](#code-amendments) can specify additional repeats. Choosing reruns by outcome would bias the comparison.

The retry limit covers the whole chain. Each plan row records `prior_technical_attempts`, the assignment's technical failures in earlier batches. A rerun after a technical failure is that assignment's one fresh retry, so a second technical failure is final. Plans written before this count existed get it from the chain's batch summaries.

The dispatcher holds an exclusive encounter directory lock from journal opening through failure handling and attempt recording. A second dispatcher is refused. The owner explicitly unlocks the directory so that a forked helper cannot prolong the lock by retaining a descriptor. A process resuming after a fork opens its own journal and follows the replay checks.

**Previewing the selection**

Run `uv run twinhospital-run --config RUN plan-recovery --preview`. Add `--amendment NAME` to apply its registered selection rule. On an analysis checkout, `--preview-release ROOT` uses the frozen execution release for the planner’s code-hash checks. A finished tip reports zero selected assignments.

The release is hashed with this checkout’s fingerprint rule, which covers every Python file of the simulator. Earlier batches, including the registered `ed100-v3` server study, recorded only a fixed list of runner modules. An amendment preview of such a batch therefore refuses. Plan its recovery with its own release.

| JSON field | Meaning |
| --- | --- |
| `source_statuses` · `recovery_reasons` | Counts among selected assignments. |
| `selected_assignments` | Number of selected pairs. |
| `selected_pairs_sha256` | SHA-256 of the UTF-8 compact JSON array of `[case_id,profile]` pairs sorted by case ID and profile. The encoding preserves Unicode and has no trailing newline. |

`--preview-output FILE` also publishes the sorted assignment rows to a new mode-0600 file outside the checkout. It implies `--preview`. The terminal receives only the counts and digest.

**Running the recovery batch**
- It copies the source batch's frozen intake reports, so all workflows of a case keep one shared report.
- The runner refuses a recovery batch whose specification differs from the source in anything other than the batch name and the dispatch window. That includes the code hashes, so do not change the code between a batch and its recovery, except through a registered code amendment. [Module](../src/twinhospital/linked/batch_recovery.py)

#### Code amendments

The table lists amendments supported by this checkout. An entry here does not establish that a study adopted it. Each registered amendment defines the permitted code changes and the assignments eligible for recovery. Check the [selection rules](../src/twinhospital/linked/batch_recovery.py) for the release that will run the batch.

- `plan-recovery --amendment NAME` plans a recovery batch that runs under a code change registered in `batch_recovery.AMENDMENTS`.
- `plan-recovery` refuses the amendment if the current code differs from the source batch in any file the amendment does not list, or does not differ at all.
- The plan records the amendment and the old and new hashes of its files. The runner and `report` accept that code difference and no other.
- A recovery of a batch that ran under an amendment continues under it: plain `plan-recovery` carries the declaration forward and refuses other code. Declaring the amendment again is refused, because it would rerun assignments the amendment batch already finished.
- The plan covers every assignment in the first batch and reads its latest record across the chain. The table lists additional selections. A technical supplement uses a separate branch and cannot replace a primary result.
- Technical failures before the first altered attempt still count against the retry limit. The failures before a recovery batch count as that batch's plan recorded them, so a later amendment keeps an earlier amendment's count.
- `plan-recovery` stops if an assignment outside the amendment completed only after more technical retries than the limit. A person decides how to count those assignments.
- An amendment may change only how recorded attempts are classified, or which assignments are dispatched. It then alters no attempt, and its plan applies the current rules to every assignment's latest record in the chain.
- In the registered server study, the amendment release is installed in its own directory. Its receipt and manifest go in `chains/TAG/amendments/NAME/`, and the release's `native_partition register-amendment --plan PLAN --amendment NAME` command pins its record in the chain state. Use `python -m twinhospital.linked.native_partition` on main and the [frozen package path](#frozen-emergency-v3-server-run) for the registered v3 release. It refuses a release that differs from the registered one beyond the amendment's files, documentation and tests.
- The recovery batch then runs its code from the amendment release on the registered OpenHIS deployment: the inherited `deploy` folder and the registered `docker` stand-in on `PATH`. Any other batch outside the registered release is refused.

| Amendment | Change | Reruns |
| --- | --- | --- |
| `report_reading_fact_excerpt_v1` | A report-reading receipt that selects an intake fact and quotes a verbatim excerpt of it is accepted. The excerpt ignores case and spacing, and may not start or end inside a Latin word or a number. Earlier code accepted only the whole fact value. The retry limit counts across the chain. | Every A2 or A3 assignment with a rejected physician report-reading reply in any attempt of the chain |
| `openhis_quarantine_recovery_v1` | A failure only because another request had quarantined OpenHIS is an interruption. An OpenHIS reply with an HTTP error status is a technical failure. Earlier code kept both as final failures. Earlier technical failures count as each batch's plan recorded them. | None beyond the usual reruns, applied to the latest record of every assignment in the chain |
| `encounter_anomaly_dispatch_v1` | Batches dispatch under `encounter_anomalies_per_assignment_v1` (**Workflow halts** above): an encounter's own anomaly, including a model call that returned an unusable response, is recorded instead of halting, and a rate breaker halts. The run records the reason code of a failed model call. Earlier code halted at the first classified anomaly and counted every failed model call as a model service interruption. | None beyond the usual reruns, applied to the latest record of every assignment in the chain |
| `continuation_lock_release_v1` | Explicitly release the encounter lock. This declaration for `ed100_v3_srv03` missed driver errors and was replaced before use. | Attempts classified as failed because another dispatcher held the lock |
| `continuation_lock_release_v2` | Same lock fix with corrected selection. | Rerun each affected assignment as an isolated encounter. Include a `failed` attempt with the lock refusal in the record or saved run, or a `driver_error` with the refusal and no saved run. |
| `ed_continuation_journal_v1` | Append durable requests, responses and workflow events. | Ordinary recovery only. Keep final results and replay committed records in order. |
| `v4_result_fields_v1` | Apply the length limit separately to each Objective result field and retain the full rendered text. | Unfinished assignments only. Keep terminal outcomes and prior retry counts. Record the release boundary in the report. |
| `v4_note_item_cutoff_v1` | Retain separate result-field limits. Request a shorter field at the decoding limit and tell the physician when an unfinalized revision has left the note unchanged. | Unfinished v4 assignments only. Preserve final results and historical retry counts. |
| `v4_result_fields_supplement_v1` | Same field validation in a separate technical comparison. | Only terminal failures with a confirmed rejection of an overlong joined result whose individual fields fit. Exclude completed and unfinished assignments. |

**Journal recovery.** The journal stores intent before dispatch and the response before continuing. It compresses individual JSON Lines records when useful. Replay validates committed records, ignores a partial final record and refuses to proceed past an unresolved business write until reconciliation. The native and protocol adapters save compact JSON. Recover older snapshot batches with their own release.

**Technical supplement.** Register `v4_result_fields_supplement_v1` against the same amended release. Run `plan-recovery --amendment v4_result_fields_supplement_v1` on the closed **pre-amendment** batch with a fresh batch name and output directory. Inspect the supplemental attempts separately. The chain controller and report merger reject this branch as a primary replacement.

#### Reports and audits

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
uv run twinhospital-run --config "$PART1_LAST" report --merge "$PART2_LAST" --merge "$PART3_LAST" \
  --reference "$ED_COHORT/reference.private.json" --medication-reference "$CLINICIAN_FORM" --output "$MERGED"
```

### Run emergency-v4

Configure a fresh comparison with `--scenario-design emergency-v4 --medication-names-only --verify-document-facts`. Use the same provider, data policy and packed case inputs. The bundled default workflow template takes the selected design. An explicitly packed workflow policy must match it.

```sh
uv run twinhospital-inputs configure \
  --bundle "$WORK/inputs" --assets "$OPENHIS" --provider "$PROVIDER" --data-policy "$ED_DATA_POLICY" \
  --mode comparison --scenario-design emergency-v4 --his-interface fhir-r4 \
  --medication-names-only --verify-document-facts --batch ed_v4_01 --output "$WORK/ed_v4_01"

RUN="$WORK/ed_v4_01/run.local.json"
uv run twinhospital-run --config "$RUN" provision
uv run twinhospital-run --config "$RUN" set-key
uv run twinhospital-run --config "$RUN" check
uv run twinhospital-run --config "$RUN" run --execute
uv run twinhospital-run --config "$RUN" status
```

The private `run.json` holds each author's table beside its call, each note version and the signed medication and review records. Citations are part of the v4 contracts. The verification flag also retains the assisted intake receipt and checks the locked native note. The report counts distinct assisted intake receipts and labels completed cited-note checks `structurally_verified`. Inspect `cited_field_review` for measurement and narrative discrepancies. Clinical support remains unscored. [V4 fields and checks](../study/EMERGENCY_V4.md) · [Report denominators](../results/README.md)

#### Post-closure pharmacy

V4 settles and dispenses after verified clinical closure by default. Add `--no-pharmacy-npc` to `configure` or to `run --execute` to freeze `pharmacy_npc: false` in the batch specification. The private run records the pharmacy status separately from clinical completion.

To complete disabled or retryable pharmacy work after the batch closes, run `fulfil` with its original configuration and hospital instance.

```sh
uv run twinhospital-run --config "$RUN" fulfil
```

The command rechecks each eligible encounter's locked note, disposition and signed order. It uses the original operation keys, verifies each step and stores results in `fulfilment.private.sqlite` beside the batch summary. Completed run files retain their original contents. The report reads the private file automatically. If the runner exited during a pharmacy write, run `close` first to index the saved clinical closure.

An order signed hours earlier can still be fulfilled. OpenHIS 2.0.5 counts a reservation against stock only while `limit_time` is in the future (`MedicationDispenseQueryService.sumDispenseExeReserveQuantityInSplitUnit`). Settlement checks the charge and request states. Its `promoteToPreparation` step advances a draft slip and gives it a twelve-hour reservation. Preparation checks the slip's `PREPARATION` status, amount and current stock. The original two-hour draft window can already have elapsed.

### Registered emergency-v4 comparison

Prepare the 12 routed partitions with `--scenario-design emergency-v4` and `--release-root` pointing to the frozen release. Once the release and preparation receipts are in place, register the plan from that release before configuring or starting any part.

```sh
uv run python -m twinhospital.linked.native_partition register-study --plan "$PLAN"
```

Configure each part with its chain environment and the full comparison flags shown above. Run `twinhospital-run --config RUN check` for each part. The 12 preflights should cover 100 distinct cases and 2,700 assignments under one registration. Use `plan-recovery` on the same part and release after an interruption.

To produce the cross-endpoint report, pass the first partition's terminal configuration with `--config` and each of the other eleven with `--merge`. Supply `--partition-plan "$PLAN"`, both registered references (`--reference` and `--medication-reference`), and a separate `--output` directory. The report checks each tip against the design, membership and route in its plan.

### Frozen emergency-v3 server run

Use `--scenario-design emergency-v3`, a single frozen release and a native OpenHIS instance per runner. A routed plan pins the provider and data policy of each part. Giving `--scenario-design emergency-v3` or `--release-root` also binds the source manifest, per-part bundle receipts and runtime case hashes for partition reporting. Study registration requires the frozen release. For the 100-case paper comparison, run `python -m sandbox.experiments.linked.native_partition register-study --plan PLAN` from the installed release's simulator directory before starting any part. That module path belongs to `acl-software-20261210-ed100-v3-srv03` (`6a92a3c`). On main use `twinhospital.linked.native_partition`. Supply the same `plan.json` with `--partition-plan` when combining the terminal batches for reporting or time reconstruction. [Server protocol](../study/EMERGENCY_V3.md)

Once the final batches finish and their reports are available, run the analyses in the [confirmed plan](../study/EMERGENCY_V3.md#analysis-plan) with `twinhospital.handoff.post_run_analysis` from the installed package.

```sh
A=twinhospital.handoff.post_run_analysis
uv run python -m "$A" select TIPS... --partition-plan PLAN --output selection.private.json
uv run python -m "$A" notes selection.private.json --output notes.private.json
uv run python -m "$A" analyze --rows REPORT/assignments.private.json --summary REPORT/summary.json \
  --selection selection.private.json --notes notes.private.json --output analysis.private.json
```

- Run `select` and `analyze` once on the final tips for the primary analysis, and once on the registered batches' tips with their report for the study as registered.
- `select` follows attempt records as the report does, so it never reads a saved trace that no record links. The note verifier's own command scores every `run.json` in a folder, so give it explicit files for study data.
- `notes` labels each statement of each selected signed note with the note verifier and marks the statements that copy a visible evidence sentence. It keeps the labels only.
- `analyze` takes the Bonferroni-adjusted intervals from the same draws as its 95% intervals. With `--summary`, it checks that its A and C estimates and 95% intervals equal the registered report's. `--corrected-reference` adds the A sensitivity analysis against the reference groups from the blinded clinician check (JSON `{case_id: group}`).
- `review` takes `--rows`, `--selection`, `--notes` and `--output-dir`, and writes the blinded clinician workbook and its private key. The workbook shows sampled statements with the evidence visible when they were written, and the reference label of each case that most workflows miss. It names no arm or workflow. The sample draws 30 unresolved S/O statements from each documentation arm, 60 flagged and 60 unflagged S/O statements, and 30 Assessment reasoning statements. The key records each item's label and the note policy.
- `replicates` takes the complete set's report rows, selection and note scores, and the same three files of each repeat batch (`--repeat ROWS SELECTION NOTES`, once per batch). It compares runs of one case two at a time: replicate pairs of A1–B1–C1, single-factor pairs and natural replicates ([replicate runs](../study/EMERGENCY_V3.md#replicate-runs)).
- Every step writes a private file and prints counts only.

### Ward replay

Open [page.html](../src/twinhospital/tools/ward_replay/page.html) directly from the checkout for an offline fictional walkthrough. It loads the adjacent assets and `demo.js`. The events, destinations, returns and pharmacy examples are illustrative. They are not study results.

`twinhospital.tools.ward_replay` exports one case through its 27 final runs. Choose a case whose 27 clinical visits all completed.

```sh
W=twinhospital.tools.ward_replay
uv run python -m "$W" events --selection selection.private.json --case CASE --output replay-events.private.json
uv run python -m "$W" render --events replay-events.private.json --output private/ward-replay/replay.html
```

- `events` keeps role actions and decisions, OpenHIS operations with their readback flags, visit markers and the disposition category. For each pharmacist return, the event card compares the exact catalogue names in the returned version and the doctor's next signed version. It lists additions and removals or reports that the names match. Older event files without this comparison show a missing-data message. Regenerate them with `events` to include the changes.
- `render` refuses a flow that misses or repeats a visit stage, runs its stages out of order or has an OpenHIS write that was not read back. `--record-page URL` links each step to `URL#flow/WORKFLOW/STAGE`.
- The page opens on the full floor. Use **跟随** (follow) to follow the active room and **全部标注** (all labels) to show more labels. Staff positions, equipment and paths illustrate the workflow. **推断账号** (inferred account) marks the expected session. **核验账号** (verified account) requires v4 write evidence. Registration uses the cashier session. The dispensing pharmacist submits the preparation slip naming a separate preparer.
- The OpenHIS ledger excludes the simulator queue and intake handoffs, including in older v3 exports. A v4 record claiming completed dispensing must pass both the account and two-person dispensing checks. It adds settlement, preparation, issue and a final read. A disabled or incomplete pharmacy stage is labelled at clinical closure. It does not change that outcome.
- For v4, keep each run under the batch directory named in the selection. When that batch contains `fulfilment.private.sqlite`, extraction checks the signed closure before applying an eligible backfill and marks it **事后补做** (backfilled). A copied run without its batch or database shows only the original visit.
- The selectors use study order (A consultation, B documentation, C prescribing). Changing workflows first matches the same actor and action within the stage, up to the last available occurrence. If there is no match, it uses relative progress through the stage. The role timeline shows one mark per event in log order. Its spacing does not measure elapsed time.
- Use **时间轨** (timeline) to inspect the timeline without losing the current step. Click a mark to return to the floor. A fragment such as `#A3-B2-C1/return` opens the first pharmacist return, or step one if there is none. Numeric steps start at one.
- The export embeds the assets and data, removes the fictional example and pins the script hash. It makes no network requests. Keep the exported file in the authorized environment and never publish it or copy it into the source directory.

### Run a comparison as recovery chains

On a Linux host with [native OpenHIS](../deploy/openhis-native/README.md), `twinhospital.tools.batch_chains` runs a whole comparison as several recovery chains, one per OpenHIS instance and port. Each part's first batch runs through `scripts/native_batch.sh`. When a batch ends, the watcher closes it after a runner exit, reconciles an instance it left quarantined, then plans, checks and runs the next batch, `TAG_pK_rJ`, until every assignment of the part has a final result. The tool reads only statuses, counts, stop codes, error lines of `twinhospital-run` and file existence from the batches, and prints no case content.

Set the variables of `native_batch.sh` first: `TH_WORK`, `TH_OPENHIS_ASSETS`, `TH_PROVIDER`, `TH_DATA_POLICY`, `TH_API_KEY_FILE` and the optional ones. `prepare` records them in the plan, with any `TH_NATIVE_*` setting of the docker stand-in, so every later command reaches the same instances. It records the key file's path, never the key.

```sh
uv run python -m twinhospital.tools.batch_chains prepare ed100 --manifest "$ED_COHORT/manifest.json" --parts 3 \
  --first-port 28150 --inherit-native "$TH_WORK/inputs-ed100" -- --workers 12
uv run python -m twinhospital.tools.batch_chains start ed100
uv run python -m twinhospital.tools.batch_chains status ed100
```

For one local model endpoint per part, pass `--part-route PART PROVIDER_JSON POLICY_JSON` once per part at preparation. Each pair uses an existing provider profile and its endpoint-specific policy. The tool records the endpoint and file hashes, checks the hashes before launching the first batch, and probes that part's endpoint after a service interruption. With these options, `TH_PROVIDER` and `TH_DATA_POLICY` are optional. The model transport checks the configured policy when a role opens its session.

Preparation verifies each part's bundle against the current source file hashes. The workspace serializes preparation across tags to reserve unique ports. Each launch is recorded before the detached process starts. Recovery commands check the saved OpenHIS project and port against the part's plan. Settings from a later shell cannot change the native state directory.

| Command | Effect |
| --- | --- |
| `prepare TAG --manifest M --parts N --first-port P [--scenario-design DESIGN] [--release-root ROOT] [--part-route PART PROVIDER_JSON POLICY_JSON] [--inherit-native B] [--split interleave\|contiguous] [-- OPTIONS]` | Splits the manifest's cases into N parts and packs one bundle per part, `inputs-TAG-pK`. `interleave`, the default, gives case i to part i mod N, which spreads the groups over the parts. `contiguous` gives ranges. Part K uses port P+K−1, which must lie in 28082–28199 and belong to no other chains. OPTIONS go to `uv run twinhospital-inputs configure`. |
| `start TAG [--only PART ...] [--no-watch]` | Start the first batch (`TAG_pK`) for all new parts or just those selected by `--only`. The watcher starts in the background unless disabled. |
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

### Medication references and the quick comparison

In the name-based ED protocol, the
physician and prescribing AI see exact catalogue names. The physician signs a nonempty name list,
and the pharmacist reviews it. The adapter resolves each approved name to the first exact match in the
frozen catalogue. OpenHIS receives the product identifier and one catalogue unit for its internal
simulated billing. The readback records this quantity as a system default and scoring excludes it.
The physician signs exact names with problem bindings, reasons and disposition. Dose, route and frequency are left blank.
Completion requires readback of the issued prescription, locked note and disposition.
If the working diagnosis code cannot be verified, the physician can reformulate the catalogue
lookup and explicitly confirm a returned code for the same clinical diagnosis.
Report these runs with the MIMIC reference file to compare the recorded primary-order names. Supply a
clinician reference with a `medication_names` array for each case ID to score the same signed lists again.
Signed names preserve catalogue capitalization. The outcome comparison uses the canonicalized spelling defined by the [name scorer](../src/twinhospital/handoff/prescription_reference.py). The MIMIC report also
compares the active ingredients in the documented primary regimen with those of the signed
catalogue products. It reports coverage gaps separately for literal names and active ingredients.
With either reference, the report also scores the signed catalogue names by active ingredient under
`catalogue-ingredients-v2`. Name-only orders carry no signed route. Use a fresh `--output` directory
to rescore an older report. [Ingredient agreement and denominators](../results/README.md#emergency-department-study)

Adding `--quick` to `uv run twinhospital-inputs configure` selects three complete workflows per case (`A1–B1–C1`, `A2–B2–C2` and `A3–B3–C3`). The configuration in [Run the comparison](#run-the-comparison) selects all 27 workflows. `--assignment-plan PLAN` runs only the plan's assignments, for example repeated runs of chosen cases and workflows. Its rows name the case, workflow, configuration and source trace (`twinhospital.same-assignment-rerun/1`, `assignment_repeat.py`). A registered study partition refuses a plan. Set `--workers` at configuration time to select parallelism. With more than five workers, a remote endpoint must space request starts at least one second apart. A loopback endpoint, such as a locally served vLLM endpoint, is not paced. [Workflow definitions](../study/README.md)

### Development tests

Run the checks from the repository root after installing uv and Python 3.12.

```sh
uv sync --frozen
uv run pytest -q tests
uv run pytest -q -m "not slow and not camel" tests
uv run ruff check
uv run ruff format --check
uv run pyright
```

The record contract covers the top-level encounter JSON, the per-case attempt index and the case rows in the batch summary. It exercises a completed fictional visit and a dispatch that fails during registration. The status check covers every `AttemptStatus` value.

Each design has a golden sweep of the assigned conditions, SOAP record and readbacks on a fictional study-shaped case with `primary_treatment_decisions_v1` and `post_signature_review_v1`. The fast loop runs nine of its 27 rows. Every pair of factor levels occurs once, including coverage of all three diagonal workflows. The other 18 rows carry the `slow` marker. The `camel` marker covers tests that open real CAMEL agent sessions. The full suite includes both markers.

### Fictional example

The test fixtures exercise spreadsheet answers, alternative medication names, source-only catalogue entries and the patient reply schema. Report fixtures retain unobserved assignments and check the archived workflow against the frozen assignment plan.

The installation check packs one fictional ED case without model calls or credentialed data. It has the same layout as a prepared ED case: a patient story that the chart repeats, three report waves and one prescribing checkpoint at ED departure. Its formulary uses generic names (`FICT-` codes), and its diagnosis list uses public ICD-10-CM titles. Its reference is a plausible answer for the invented case, not a clinician judgment.

```sh
uv run python -m twinhospital.handoff.prepare_synthetic_ed --output "$WORK/fict-ed"
uv run twinhospital-inputs pack \
  --manifest "$WORK/fict-ed/manifest.json" --assets "$OPENHIS" --output "$WORK/fict-ed-inputs" \
  --diagnosis-catalog "$WORK/fict-ed/diagnosis_mapping.json" --catalog "$WORK/fict-ed/catalog.json" \
  --fixture "$WORK/fict-ed/products.sql" --fixture "$WORK/fict-ed/conditions.sql"
```

For the v3 example, configure the fictional bundle and pass `--reference "$WORK/fict-ed/reference.fictional.json"` to its report. The v4 installation check uses the same bundle. The following commands configure all 27 fictional assignments and run preflight.

```sh
uv run twinhospital-inputs configure \
  --bundle "$WORK/fict-ed-inputs" --assets "$OPENHIS" --provider "$PROVIDER" \
  --mode comparison --scenario-design emergency-v4 --medication-names-only --verify-document-facts \
  --batch fict_ed_v4 --output "$WORK/fict-ed-v4"
uv run twinhospital-run --config "$WORK/fict-ed-v4/run.local.json" check
```

[Run the comparison](#run-the-comparison) · [Run emergency-v4](#run-emergency-v4)
