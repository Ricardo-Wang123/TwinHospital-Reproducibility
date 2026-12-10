# Engineering plan after the first end-to-end run

This plan collects the code and presentation work to do once `emergency-v2` runs end to end. It is a proposal, not implemented. The design of the visit itself is in [SOAP_WORKFLOW.md](SOAP_WORKFLOW.md), and the note checks are in [NOTE_VERIFIER.md](NOTE_VERIFIER.md).

## When to start

- Start after one fictional case completes all 27 `emergency-v2` workflows on a hosted model and the 15-encounter local trial completes ([implementation order](SOAP_WORKFLOW.md#implementation-order), steps 2 and 5).
- Until then, change the code only to remove what stops a run. Each refactor below must leave the trace checks and the report unchanged on the same frozen inputs, or say what it changes.
- Order of work: run end to end → this plan → note verifier → MIMIC runs on the local model → post-hoc timing ([post-hoc timeline reconstruction](SOAP_WORKFLOW.md#post-hoc-timeline-reconstruction)).

## Lessons from the fictional runs

On 2026-12-09 the fictional ED case (`handoff.prepare_synthetic_ed`) ran the three diagonal `emergency-v2` workflows on gpt-4.1 (roles) and gpt-4.1-mini (AI tools), in three batches.

| Batch | Result |
| --- | --- |
| First | A1–B1–C1 stopped at signing, and the halt left the other two workflows unrun. 23 calls, about 144,000 input tokens, about 2.25 CNY. |
| Second, after the first three fixes below | A1–B1–C1 completed and passed every check. A2–B2–C2 failed in the C2 writer, and the halt left A3–B3–C3 unrun. |
| Recovery of the second | It reran only the two unfinished workflows and kept the completed one. A3–B3–C3 completed and passed every check. A2–B2–C2 completed in OpenHIS but failed `prescription_condition_observed`, so it is invalidated. |

The report merged the second batch with its recovery, and the live audit read both completed encounters back from OpenHIS. Both scored encounters matched the reference diagnosis (J44.1) and disposition (admit). Both signed prednisone and an antibiotic and omitted the bronchodilator. The three batches used 118 calls and about 10.8 CNY, about 2.2 CNY per encounter.

| Finding | Cause | Status |
| --- | --- | --- |
| Every interview question needed a format correction (7 corrections in 23 calls). | The `ask` shape omitted `recipient`; only the prose asked for it. | Fixed: the shape lists `recipient:'patient'`. |
| The run failed at signing. | The physician signed names it had not searched for, and one correction is allowed. | Fixed: the system looks up an unsearched name once, adds the returned entries and asks again. A name already looked up is an error. |
| The physician made no chart query, so it never saw vital signs, examination, blood gas, laboratory results or the radiograph. The Objective section was empty. | Values were shown only on request; the opening view gave counts and test names. | Fixed, as the user approved on 2026-12-09: physician, scribe and prescribing-tool inputs show the released results with values (`ed_results`), and the note writer cites them as Objective facts. Execution check 11 (`objective_record_shown`) proves it. |
| The C2 writer cited dialogue sequences in both runs. In the second batch its one correction failed too, and the visit ended. | The C2 writer sees no dialogue, so the only allowed `source_sequences` value is an empty list, while the physician's brief cites sequences. The model copied the brief's sequences. | Fixed (`bd5b328`): the writer may cite the sequences that the brief cites, marked as inherited. Other sequences are still rejected. |
| A valid B2 visit failed `prescription_condition_observed`. | The name lookup made the prescribing AI propose a second time, and the check expects one proposal per prescriber. The lookup also ran for exact catalogue names that had not been searched yet, and its instruction said the catalogue did not list them. | Fixed (`bd5b328`): accept an exact catalogue name without another call, record the call that a lookup supersedes, and let the check count only the proposal that stands. |
| Twelve reassessment results appeared in the first complete note as uncited lines. | The writer's fact index keeps at most 12 facts per section (`MAX_FACTS_PER_SECTION`), which drops the reassessment results. Fact coverage is computed over the shortened index. | Known gap in v2.1; superseded by itemized S/O note format and NME-aligned verifier v3. |
| The AI writers in C2 and C3 cited no fact IDs (one run each). The C3 note scored fact coverage 0 (0 of 21 facts); the physician's C1 note scored 1.0 (23 of 23). | gpt-4.1-mini wrote complete and correct prose sections but did not write cited facts as ID-and-text lines. Only the instruction asks for that format; the contract does not require it. | Known gap in v2.1; superseded by itemized S/O note format (`list[string]` enforced by JSON Schema) and lightweight NME-aligned verifier v3. |

Decision on the last two rows (updated 2026-12-09): v2.1 stays unchanged for `emergency-v1`, and its fact coverage is not used to compare documentation conditions. For `emergency-v2`, S and O headings are enforced by JSON Schema as itemized statement lists (`list[string]`), and lightweight verifier v3 checks them against the reviewed MIMIC-Note-Extract key-fact checklists (`draft_key_facts.py`) and visible sources ([NOTE_VERIFIER.md](NOTE_VERIFIER.md)).

General rules from these:

- A response shape must list every field the validator requires. Prose is not enough.
- A single format correction must not end a visit when the model can still take a valid step, such as a search.
- Every required field needs a valid value in every condition. The C2 writer had to cite dialogue it could not see.
- Evidence that a real clinician sees without asking is shown, not left to the model's curiosity.
- A check that counts calls must know the steps that the system adds. Record which call a system step supersedes.
- A measure must not rest on a format that only the instruction asks for. Let the model select IDs, and let the system write the lines.

## Harness

Current state:

- The text of one call comes from four places: the role prompt in `agents/*.py`, the shape in `response_contracts.py`, instructions that `clinical.py` adds behind protocol switches, and in `emergency-v2` the contracts and scope texts that `soap_visit.py` puts in place (`finish_role_input`). `clinical.py` has about 5,400 lines and about 130 references to `post_signature_review`, `primary_treatment_only`, `independent_order_actions`, `ips_on_demand` and `soap_order`.
- `search_formulary` appears 32 times in 8 modules. Its loop and its validation each exist twice (`clinical.py`, `medication_names.py`).
- Many prompt sentences patch format errors, for example on capitalization or repeated keys.

Principles:

1. **Define each concept once.** A tool's schema, meaning, handler, permission and budget live in one place. Prompt text, constrained decoding, validation and execution checks are generated from it.
2. **Prefer structure to prose.** The patient already shows the pattern: it chooses `fact_id`s, and the program supplies the wording.
3. **Treat prompts as experimental material.** Store them as files: one charter per role and one card per action. Add their hashes to `run_batch.code_fingerprint()` and record the prompt version in each trace.
4. **Distinguish roles by capability, not persona.**

Two small abstractions carry these:

| Abstraction | Holds |
| --- | --- |
| `Tool` | name, argument schema, handler, the budget it consumes |
| `Actor` | role, model, allowed tools, whether it can sign, reading budget |

Drug lookup, which the user asked for:

- The directory freezes each product's ingredients and route.
- Lookup splits into `find_drug` (grouped by ingredient) and `list_products`.
- Signing selects product IDs. The system restores the names, so copying errors cannot occur.

[INGREDIENT_PRESCRIBING.md](INGREDIENT_PRESCRIBING.md) proposes the `emergency-v3` version of this lookup: the prescriber chooses an ingredient and a route, and the system binds the product.

Physician and AI tool: today both can be the same model, the tool can do a subset of what the physician does, and chart reading costs the physician almost nothing. Proposal: the same evidence, but different costs and tools.

## Model precision

1. **Constrained decoding.** vLLM `json_schema` allows only the actions valid at the current step, with `fact_id`s, product IDs and diagnosis codes as enumerations. Target: zero format corrections in the trial.
2. **Select IDs, do not copy strings** for names, codes and note facts.
3. **Short, focused prompts.** Give each step only its rules and drop sentences that the schema already enforces. This shortens context and improves prefix caching.
4. **Bind claims to evidence.** Each judgement cites fact IDs (`medication_rationale.py`, `document_fact_verification.py`).
5. **One decoding setting for all workflows.** Fix temperature and seed. Thinking is off for every role; a trial can compare "thinking on for decision steps" as one setting, recording tokens and time.
6. **Two limits.** Corrections fix format only, never clinical content. Evaluation references never reach a role or tool.
7. **Measure.** Report the format-correction rate, diagnosis-group agreement and name agreement in the trial.

## Software engineering

| Item | Where |
| --- | --- |
| `run_batch.main` is 410 lines and combines about a dozen mode switches. | `sandbox/experiments/linked/run_batch.py` |
| Protocol switches branch through `clinical.py`; `emergency-v2` adds its own branches. | `sandbox/experiments/linked/clinical.py` |
| Tool definitions repeat across modules. | see Harness |
| Several sessions edit one working tree and stage their own hunks, and a lead session approves each change. A git worktree per session is safer. | process |

Keep: design versions (`emergency-v1` frozen, `emergency-v2` new), code fingerprints and frozen run specifications, recovery batches that must match their source batch, and tests on fictional fixtures only.

## Visualization

The colleague's pixel-art interface does not yet show the two points of the study: the real HIS data flow and the division of work between physician and AI.

Problems:

- Three styles: a cartoon splash screen, a pixel floor plan and a plain form back end.
- The figures on the floor plan do not correspond to any simulated visit.
- Department labels are hidden behind figures, and the icons have no legend.
- All 24 hourly arrival weights are 1, the number cards show no trend, and the verification table is a wall of text.

Proposals, in order of value:

1. **Replay from the trace.** Opening a patient shows swimlanes for the patient, physician, three AI tools, pharmacist and OpenHIS. Each HIS write is a pulse, and each verified readback a check mark.
2. **Show the division of work.** An AI proposal points to the physician, and acceptance, edit and rejection have three colours.
3. **The 3×3×3 cube.** One case's 27 workflows are cells showing the diagnosis, names and note outcome. Clicking a cell replays that visit.
4. **Smaller changes:** an arrival-weight clock, trend lines on the number cards, a badge view for verification.

The interface reads one compact replay-event JSON exported from traces. Public pages use fictional cases only. ED-100 replays stay in the authorized environment.

## Decisions for the user

1. May the prescribing AI tool (factor B) read the chart and scan all of it?
2. Should the main name measure move from literal names to ingredients? The name-based report gives literal-name and active-ingredient agreement for the same signed lists. [Ingredient agreement](../results/README.md#emergency-department-study).
3. Is the reading budget enforced during the run, or only computed afterwards?
4. Should the trial compare thinking on and off?
