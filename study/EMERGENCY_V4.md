# Emergency-v4 simulation

`emergency-v4` runs the 27 SOAP workflows with item-level citations. This guide uses the code letters A for consultation, B for prescribing and C for documentation. The [study letters](EMERGENCY_V3.md#factor-letters) reverse B and C.

The physician interviews the patient, records the diagnoses, confirms the Subjective, Objective and Assessment sections, then signs medication names and the ED disposition. The pharmacist reviews each signed version. After approval, the system writes the Plan and locks the note under the physician's account. The order, disposition and locked note must match their OpenHIS readbacks. The analysis plan is not yet written. [Visit order](SOAP_WORKFLOW.md) · [Workflow conditions](README.md) · [Operator guide](../docs/simulator.md#run-emergency-v4)

## Registered server comparison

One frozen native plan assigns 100 cases to 12 partitions on four local model endpoints. Each case stays on its partition for all 27 workflows. Register the plan with `scenario_design` set to `emergency-v4` before starting any partition. The declaration names v4 and pins the plan, release and both evaluation references.

Each partition must pass the full native reader comparison preflight with medication names, document verification and the physician's own assessment. Check for 2,700 planned assignments across the 12 specifications. An interrupted partition uses its original design and registration for recovery. Merge one final batch per partition against the registered references. [Registration and reporting commands](../docs/simulator.md#registered-emergency-v4-comparison)

## What changes from v3

V3 records Subjective and Objective statements under fixed headings and collects dialogue references for the whole draft. V4 records typed facts and cited narrative sentences. The physician reviews the saved version and submits only edits. The physician and scribe receive the typed-note instructions on documentation calls. The designs share the clinical role prompts for other actions, the case format, result releases and workflow factors. Every input up to the recorded diagnosis is identical to v3. After it, `linked/v4_wording.py` replaces whole shared sentences that do not fit the cited, names-only visit. Those inputs are the cited actions and the sessions of the scribe, the prescribing tool and the pharmacist. A product is chosen by its exact listed name, and the interview has ended. The pharmacist approves the signed names or returns them with a cited concern. Only the treating physician diagnoses, signs and chooses the disposition. Note reviewers see the writer's item fields. Recorded diagnoses stay fixed during note review. In B3 the tool reviews the physician's selection and reason.

## Evidence IDs

Each changed action receives its own `observation.evidence`. Each row has an `id`, a `source` and `text`. A row may also carry a status, turn, time or links. Case order fixes the source IDs before the encounter selects the visible subset. A subset can have gaps.

| ID | Source and availability |
| --- | --- |
| `F<n>` | A fact in the case's patient-fact order. The table uses the wording the patient expressed in a dialogue the author sees. A denied fact carries its status. |
| `T<n>` | The patient gave the fixed unknown reply, or the recorded answer at transcript sequence n combined known facts with an unanswered portion. The question gives the reply its context. |
| `R<n>` | A visible measurement or released ED result. A later release keeps the IDs of earlier records. |
| `H<n>` | Chart history from the opening summary or a returned chart page. |
| `M<n>` · `AL<n>` | Visible medication and allergy records. |
| `I<n>` | A delivered intake-report item. Its link identifies the patient fact behind it. |
| `BR<n>` · `AD<n>` | A physician's dictation sentence or addendum sentence. Its links are the physician's citations. |
| `S<n>` · `O<n>` · `A:<problem_id>:<n>` | A confirmed note item or Assessment sentence shown to a prescriber or pharmacist. Its links are the item's citations. |

The private call record stores the delivered table in `evidence_ledger.entries`, the terminal keys in `keys` and the parent IDs in `links`. Following the links reaches a case fact ID, a chart record reference, a fixed component of a case record, or the unknown turn. A C2 scribe can cite a visible brief sentence even when the underlying patient dialogue is available only in the private record. The evaluator's key facts and references stay outside every role input.

## Note fields

Every item carries one to four visible IDs in `cites`. Each heading holds one item per relevant fact the author records from the visible evidence. A single result panel, medication list or dictated sentence may support several distinct items. Empty Subjective and Objective headings render as “None recorded”. Each recorded problem needs at least one Assessment sentence. The physician can add items during review under the same rules. The first v4 pilot recorded fixed heading sizes in its call inputs and replays with those limits.

The limits on authored text are 1,800 characters across Assessment and 12,000 across the note. Each item has a 400-character limit. For Objective Results, `v4_result_fields_v1` applies the 400-character limit separately to the test, value, unit and finding. The full joined text counts toward the note limit. The earlier validator also applied the item limit to the joined text, so adding a test name to an allowed value could reject the whole draft. The amendment preserves the recorded fields and citations.

A separate amendment, `v4_note_item_cutoff_v1`, treats an authored item field that reaches the 400-character decoding limit as potentially truncated. The [response validator](../src/twinhospital/linked/v4_responses.py) requests a shorter version of that field during format correction. This applies to dictation, addenda, drafts and new or replacement items in physician edits. A 399-character field can pass this check. A 400-character field triggers correction even when the joined Results row is otherwise valid. The check uses length alone and cannot establish that text was actually lost.

Under the same amendment, an unfinalized edit that leaves a saved note unchanged adds `previous_revision_unchanged` to the next review. The physician still has to confirm the note. This review saves no new S/O/A version. After approval, the system separately appends a version with the Plan (`plan_from_approved_order_and_disposition`). Count saved physician edits using `note_reviews[].revision_saved`, not the total number of note versions. Check the release and amendment recorded for each batch before applying these rules to historical traces. [Recovery and technical repeats](../docs/simulator.md#code-amendments)

| Section | Heading | Fields besides citations |
| --- | --- | --- |
| Subjective | Chief Complaint | Sentence text |
| Subjective | History of Present Illness | Kind (finding, denial or uncertain) and sentence text, in paragraph order |
| Subjective | Past Medical History | Condition, category (condition, procedure or functional status) and current or past status |
| Subjective | Family History | Relative and condition |
| Subjective | Social History | Substance (tobacco, alcohol, drugs or other), current/past/never status and text |
| Subjective | Medications | Name, dose, unit, route, frequency and as-needed flag |
| Subjective | Allergies | Allergen and reaction, or a true no-known-allergies flag |
| Objective | Vital Signs | Name, written value and unit |
| Objective | Physical Examination | Body system, normal or abnormal status and finding |
| Objective | Results | Test, written value, unit and finding |
| Assessment | Recorded problem ID | Reasoning sentences in paragraph order under the recorded problem |

The application renders temperature in °F and °C and weight in lb and kg when it recognizes the measurement and unit. The written value comes first. Each saved version retains its structured items and their IDs in `content.items`. Its S/O/A text has ordinary clinical headings and sentences. The Plan includes the signed problem bindings and cited IDs.

During physician review, each item points into one evidence table. Unchanged rows persist. Under the recorded `cited_note_edits_v2` policy an addition with identical fields and citations in the same heading adds the fact once. Distinct facts can share a citation, and separate measurements can cite separate records. Only a complete physician response can authorize finalization.

## Changed actions

| Action | Author and record |
| --- | --- |
| `write_brief` | In C2 the treating physician dictates cited sentences. The scribe sees the brief and chart. |
| `dictate_addendum` | In C3 the same physician adds cited findings or reasoning. An empty list records an empty addendum. The scribe also sees the encounter dialogue and chart. |
| `document` | The physician writes in C1. The scribe drafts in C2 and C3. Each author cites IDs in the table delivered on that call. |
| `finalize_note` | The physician reviews each item alongside its cited text. Accept confirms the displayed version. A revision identifies existing items to replace or delete and headings or problems for additions. Edits refer to the displayed IDs. The application numbers the new version after all edits. A finalized revision confirms the saved version. An unfinalized revision needs another review. Rejection follows the existing rework policy. |
| `propose_medication_names` | A physician or prescribing tool proposes exact catalogue names bound to problems, with evidence for indication and safety. |
| `sign_medication_names` | The physician signs the names, problem bindings, citations, reasons and disposition. Duplicate bindings require an explicit physician choice. |
| `review_medication_names` | The pharmacist approves with an empty concern list or returns one cited concern per affected name. Each concern records its type and requested change. A return goes to the same physician. |

The default prescribing setting is `own_assessment`. In the `assigned` control, `t1` becomes visible at prescribing. Its code and coding system must match a recorded problem with Assessment sentences. An unmatched target leaves the encounter clinically incomplete before signing.

While formulary search is open, v4 accepts a medication name as free text. The catalogue resolves an exact entry or presents matches for a new decision. The v3 vLLM schema limits name selection to the available candidates. Cross-design comparisons of prescribing include this difference in the selection process.

Within a v4 prescribing decision, each turn shows the latest formulary results and earlier pages by query and offset. The prescriber can select any returned product, search a different name or request the displayed next page.

A v4 decision does not end on a stuck search. A second repeat of a displayed page, or a thirteenth search request, closes the formulary search for that decision instead of failing the encounter. The next turn offers only the decision and any chart lookup, and its names are limited to the returned entries. The trace records `medication_name_search_closed` with the reason. The formulary trace check requires the closing request, the reason and the closed offer. In v3 the same request remains a technical failure.

The wire schema requires at least one citation per item, one Assessment sentence per problem, a nonempty physician brief, a change for a revision and a concern for a pharmacy return. Note fields are trimmed before rendering. A format retry can fill an empty required list, acknowledge released allergy updates or reformulate a rejected lookup. Existing clinical statements, signed choices and visible citations are preserved within the response limits.

## Execution checks

The encounter retains the v3 visit-order, readback, output-limit, binding and formulary checks. The [trace validators](../src/twinhospital/linked/v4_checks.py) add seven clinical checks and two separate account and dispensing checks. The runner records the latter under `pharmacy_checks`. A missing proof fails an applicable check. The two-person check runs only for completed dispensing. Neither pharmacy check changes the clinical outcome.

| Check | Evidence |
| --- | --- |
| `evidence_table_matches_inputs` | Each changed call's stored entries equal the delivered table and the journaled input hash matches. |
| `note_items_cite_visible_evidence` | Drafts and saved note versions cite entries available to the author. The signing physician can see the citations on the confirmed items. |
| `links_resolve_to_case_ids` | The authored links agree with the source items and terminate at indexed case keys or an unknown turn. |
| `dictation_items_cite_sources` | The assigned dictation or addendum comes from the physician and each item cites the physician's table. |
| `assessment_covers_recorded_problems` | The signed Assessment has cited sentences under every recorded problem ID. |
| `review_changes_applied` | Replaying the physician's decisions yields the saved versions and the items in the locked readback. |
| `signed_names_cite_evidence` | Each signed name carries visible citations, its binding has Assessment sentences, and the pharmacist received the signed rows. |
| `writes_use_designated_accounts` (study check 7) | Every write has an authenticated session for its designated account. Its exposed author, signer, cashier, preparer or dispenser must agree. Each detail identifies the evidence, including writes proved by session alone. |
| `pharmacy_two_person_dispense` | For completed fulfilment, the locked note precedes settlement, preparation and issue. The independent preparer and dispenser, reserved lots, signed quantities and final dispense records agree. All model calls precede settlement. |

These checks establish which evidence an author cited. Clinical support, omissions and disagreements across the 27 notes are questions for the later analysis.

## Post-closure pharmacy

By default a deterministic cashier settles the pending charges for the signed requests in cash. The dispensing pharmacist verifies that the preparation page lists practitioner `8200000000000000215`, names that preparer on the slip, then dispenses under practitioner `8200000000000000210`. The preparer never logs in. Each line uses its signed catalogue quantity and reserved lot. Name-based orders carry one catalogue unit with `billing_quantity.source == "system_default"`. This quantity is for billing and stock.

The bridge reads the preparation and dispensing names on the slips and the dispensing practitioner ID on the issue records. The preparation API exposes the candidate ID and the slip exposes the preparer's name. The observation audit can also inspect `med_medication_dispense.preparer_id`. A failure records its reason and the OpenHIS message. Clinical closure, recovery eligibility and the 27 workflow contrasts use the original clinical outcome.

Use `--no-pharmacy-npc` at configuration or launch to disable the stage. After a batch closes, `twinhospital-run --config RUN fulfil` uses the same signed orders and hospital instance. It can finish a disabled encounter or resume a retryable failure. [Operator guide](../docs/simulator.md#run-emergency-v4)

### Fictional refusal evidence

Use `uv run python -m twinhospital.tools.his_refusal_test --project PROJECT --config RUN --run-id ASSIGNMENT --admin-practitioner-id ID --output TABLE` on a dedicated fictional smoke instance with unsettled slips. The project must match `TH_OPENHIS_PROJECT`, contain `fict` or `refusal`, and use a dedicated smoke port. The command tests self-preparation, an administrator as preparer, preparation before settlement and saving the doctor's own locked note. It also checks two bridge refusals. Each output row records the action, expected and observed decision, layer and message.

Use `evidence_kind` to separate application rejections, HTTP responses, verified readbacks, bridge decisions and imported observations. HTTP 400 retains the historical `refused` label with `http_rejection`. Other generic 4xx responses, including 404 and 429, are inconclusive. Authentication and transport exceptions propagate. An unchanged record and a generic HTTP response alone cannot identify a business rule. Check the application message against the intended rule and starting state. All three preparation probes start with unsettled slips, so a settlement error may mask a different test.

For the four cross-account OpenHIS decisions, `--evidence FILE` reads previously captured observations. The file contains `project` and `observations`. Each observation carries the action ID from the table's `unobserved` list, `layer: "openhis"`, the observed decision and server message. An allowed action also requires `readback_verified: true`. Missing observations remain listed as unobserved.
