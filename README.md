# TwinHospital

The independent ED server comparison uses [emergency-v3](study/EMERGENCY_V3.md). The laptop emergency-v2 cohort provided the discovery pilot.

TwinHospital is a hospital simulation framework that combines virtual hospital modeling and multi-agent simulation with the data flows of a running hospital information system (HIS). The emergency department (ED) study follows each selected visit in linked MIMIC-IV and MIMIC-IV-ED records through prescribing, signed documentation and the recorded ED disposition. CAMEL coordinates the clinical roles and an isolated OpenHIS instance stores their signed outputs.

## Structure

- **HIS data flow.** Case preparation supplies the patient and chart views that initialize an encounter. OpenHIS records the transactions generated during the encounter.
- **Hospital simulation.** The patient, physician, and pharmacist use their permitted views of the case. The simulator passes the resulting reports, dialogue, and decisions between stages and submits hospital operations to OpenHIS.
- **Optimization and evaluation.** The experiment varies AI assistance across clinical stages. The audit connects each assignment's trace to its OpenHIS records, and the report groups the measures by workflow condition.

## Tools and subpackages

| Subpackage | Contents |
| --- | --- |
| [data/](data/) | Case preparation, input formats, and instructions for obtaining the source data. |
| [simulator/](simulator/) | [CAMEL roles](simulator/agents/), AI tools, configuration templates, and experiment commands. |
| [openhis/](openhis/) | Hospital runtime, clinical catalogues, deployment, and interfaces. |
| [study/](study/) | Workflow conditions and matched comparison design. |
| [results/](results/) | Outcome measures and report generation. |

## Emergency department visit

The study reports the SOAP-ordered design, `emergency-v2`. Its decisions run S/O → Assessment → Plan.

1. Select the index ED visit and freeze separate views. The patient view contains source-reported facts, and the physician starts with prior history and triage. The evaluator-only references stay outside every input: the source ED diagnosis and disposition, a clinician medication form, and arrival key facts from MIMIC-Note-Extract. The one exception is the control setting `--prescribing-diagnosis assigned`, which gives the prescribing steps the source ED diagnosis.
2. Register the encounter. Cross the three consultation, documentation and prescribing conditions. Each configuration gets its own encounter and role memory.
3. The treating physician interviews the patient and reads the results released when the consultation opens. The later results are then released, and the physician records the diagnosis.
4. The S, O and A sections of the note are written under the documentation condition, and the physician confirms them.
5. The physician selects medication names for the recorded problems under the prescribing condition and signs them with the decision to admit or discharge. The pharmacist reviews them. A return goes to the same physician.
6. After approval, the system writes the Plan from the approved order and the disposition, and the note is locked. Completion requires matching readbacks of the order, the locked note and the disposition for this encounter.
7. With `--verify-document-facts`, the facts in the intake report and the note are checked during the visit against the sources available to each author. After closure, the report compares the diagnosis with the source ED diagnosis, the signed names with a reference and the disposition with the source disposition, and reports encounter completion and agreement separately. For `emergency-v2`, `handoff.run report` accepts `--reference` (source diagnosis and disposition) together with `--medication-reference` (clinician medication form).

`emergency-v1`, the design of the earlier runs, signs the medications before the note is written and prescribes for an assigned diagnosis. [Why the order changed](study/SOAP_WORKFLOW.md#why-change-the-order)

The code still runs `emergency-v1` unless a run selects `--scenario-design emergency-v2`. The `emergency-v2` decision chain, dual-reference report measures with paired contrasts, local vLLM runtime (`local_runtime: "vllm"`) and offline lightweight verifier v3 (`note_verifier.py`) are built and tested on fictional fixtures; the 15-encounter local trial and formal runs follow ([implementation order](study/SOAP_WORKFLOW.md#implementation-order)).

[Document verification and denominators](results/README.md#document-fact-verification) · [Data and source boundaries](data/README.md) · [Workflow conditions](study/README.md) · [Run the ED comparison](simulator/README.md#run-an-experiment) · [Outcomes](results/README.md)

## Workflow comparison

Both ED designs cross three choices at each of the consultation, prescribing, and documentation stages. The full comparison assigns **27 encounters per source case**. For a given case, the encounters share its starting inputs and model settings. Each encounter has fresh agent contexts and separate OpenHIS records.

| Stage | Conditions |
| --- | --- |
| Consultation | Direct physician interview, AI intake report read before consultation, or AI intake report read during consultation. |
| Prescribing | Physician decision, AI proposal for physician review, or physician proposal with AI feedback. |
| Documentation | Physician-written note, AI draft from physician dictation, or AI draft from the encounter dialogue and physician addendum. |

To compare a choice at one stage, pair encounters from the same case with the other two stages held fixed. The comparison examines recorded clinical artifacts, modeled workload, and verified encounter completion. The name-based report, which both ED designs use, does not compute these paired contrasts yet; `simulator/handoff/timeline.py` computes them for physician time ([post-hoc timeline reconstruction](study/SOAP_WORKFLOW.md#post-hoc-timeline-reconstruction)).

## Prepare your own dataset

1. **Author one case JSON per source patient.** Record the case identity, partition, and provenance. Define what the patient can report and what the clinician can see in the chart. For an index ED encounter, build the physician’s opening chart from evidence available at that point in the visit.
2. **Define the formulary and evaluation references.** Map medications and diagnoses to the OpenHIS catalogues. Freeze the independent ED outcome reference separately from the agent inputs before running the comparison.
3. **Pack and run the dataset.** List the case files in a manifest and freeze the inputs. Configure the role and tool models, run the assigned encounters, and generate the report after auditing the OpenHIS records. [Run an experiment](simulator/README.md#run-an-experiment)

## Study dataset

The [case preparation guide](data/README.md#index-ed-encounter) describes the hospital tables, time cutoff, opening summary and private outcome reference.

## Reproducibility and review

The software archive contains the simulator, OpenHIS deployment assets, case preparation, reporting and review tooling. Use the fictional example for an initial installation check. For a credentialed study, obtain the source data through PhysioNet and prepare the cohort in the authorized environment. The source ED diagnosis and disposition serve as historical comparisons. The medication reference is a clinician form, answered for each case's principal disease before seeing the source prescriptions.

[Run the fictional example](simulator/README.md#fictional-example) · [Review the implementation](study/REVIEW.md) · [Data access](data/README.md)
