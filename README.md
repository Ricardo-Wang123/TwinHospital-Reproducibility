# TwinHospital

The [emergency-v3 study](study/EMERGENCY_V3.md) reports a registered comparison of 27 emergency department workflows. [Emergency-v4](study/EMERGENCY_V4.md) adds cited note items and post-closure pharmacy operations in a separately registered comparison. The earlier `emergency-v2` laptop pilot informed the v3 design. Its results are excluded from both comparisons.

TwinHospital is a hospital simulation framework that combines virtual hospital modeling and multi-agent simulation with the data flows of a running hospital information system (HIS). The emergency department (ED) study follows each selected visit in linked MIMIC-IV and MIMIC-IV-ED records through prescribing, signed documentation and the recorded ED disposition. CAMEL coordinates the clinical roles and an isolated OpenHIS instance stores their signed outputs.

## Structure

- **HIS data flow.** Case preparation supplies the patient and chart views that initialize an encounter. OpenHIS records the transactions generated during the encounter.
- **Hospital simulation.** The patient, physician, and pharmacist use their permitted views of the case. The simulator passes the resulting reports, dialogue, and decisions between stages and submits hospital operations to OpenHIS.
- **Optimization and evaluation.** The experiment varies AI assistance across clinical stages. The audit connects each assignment's trace to its OpenHIS records, and the report groups the measures by workflow condition.

## Tools and subpackages

| Path | Contents |
| --- | --- |
| [docs/](docs/) | [Simulator guide](docs/simulator.md) and Chinese guides to the [v3 study](docs/emergency-v3-case-and-verifier.zh-CN.md), [v4 design](docs/emergency-v4-design.zh-CN.md), [timing methods](docs/emergency-v4-methods.zh-CN.md) and [OpenHIS roles](docs/emergency-v4-his-roles.zh-CN.md). |
| [data/](data/) | Case preparation, input formats, and instructions for obtaining the source data. |
| [src/twinhospital/](src/twinhospital/) | [CAMEL roles](src/twinhospital/agents/), AI tools, configuration templates, and experiment commands. |
| [deploy/](deploy/) | OpenHIS deployment assets and the native stand-in. |
| [scripts/](scripts/) | Native batch and concurrency launchers. |
| [openhis/](openhis/) | Hospital runtime, clinical catalogues, deployment, and interfaces. |
| [study/](study/) | Workflow conditions and matched comparison design. |
| [results/](results/) | Outcome measures and report generation. |

## Emergency department visit

Both designs follow the same clinical decision order. The default is `emergency-v3`. Select `--scenario-design emergency-v4` explicitly for the cited visit. [V3 results and v4 configuration in Chinese](docs/emergency-v3-case-and-verifier.zh-CN.md) · [Fictional ward replay](docs/simulator.md#ward-replay)

1. Select the index ED visit and freeze separate views. The patient view contains source-reported facts, and the physician starts with prior history and triage. The evaluator-only references stay outside every input: the source ED diagnosis and disposition, a clinician medication form, and arrival key facts from MIMIC-Note-Extract. The one exception is the control setting `--prescribing-diagnosis assigned`, which gives the prescribing steps the source ED diagnosis.
2. Register the encounter. Cross the three consultation, documentation and prescribing conditions. Each configuration gets its own encounter and role memory.
3. The treating physician interviews the patient and reads the results released when the consultation opens. The later results are then released, and the physician records the diagnosis.
4. The S, O and A sections of the note are written under the documentation condition, and the physician confirms them.
5. The physician selects medication names for the recorded problems under the prescribing condition and signs them with the decision to admit or discharge. The pharmacist reviews them. A return goes to the same physician.
6. After approval, the system writes the Plan from the approved order and the disposition, and the note is locked. Completion requires matching readbacks of the order, the locked note and the disposition for this encounter.
7. In v4 the cashier settles charges by default after clinical closure. The dispensing pharmacist names a separate preparer, submits preparation and dispenses. The report separates dispensing readback from account verification.

With `--verify-document-facts`, the report checks intake evidence and the locked note. V3 records run-time fact checks and uses a separate [offline verifier](study/NOTE_VERIFIER.md) for the study. V4 checks item structure and visible citations, flags selected field discrepancies for review and leaves clinical support unscored. The registered comparison reports clinical closure separately from agreement with the source diagnosis, disposition and clinician medication reference.

[Document verification and denominators](results/README.md#document-fact-verification) · [Data and source boundaries](data/README.md) · [Workflow conditions](study/README.md) · [Run the ED comparison](docs/simulator.md#run-an-experiment) · [Outcomes](results/README.md)

## Workflow comparison

The ED design crosses three choices at each stage. The table follows visit order. The [factor letters](study/EMERGENCY_V3.md#factor-letters) for documentation and prescribing differ between the study and the code. The full comparison assigns **27 encounters per source case**. For a given case, the encounters share its starting inputs and model settings. Each encounter has fresh agent contexts and separate OpenHIS records.

| Stage | Study | Code and reports | Conditions |
| --- | --- | --- | --- |
| Consultation | A | A | Direct interview, intake report before the interview, or intake report during it. |
| Documentation | B | C | Physician draft, AI draft from dictation, or AI draft from dialogue and a physician addendum. |
| Prescribing | C | B | Physician alone, AI proposes first, or physician proposes first and receives AI feedback. |

To compare a choice at one stage, pair encounters from the same case with the other two stages held fixed. The comparison examines recorded clinical artifacts, modeled workload, and verified encounter completion. The name-based report computes paired contrasts. The timeline reconstructs physician time from the trace. [Outcome measures](results/README.md)

## Prepare your own dataset

1. **Author one case JSON per source patient.** Record the case identity, partition, and provenance. Define what the patient can report and what the clinician can see in the chart. For an index ED encounter, build the physician’s opening chart from evidence available at that point in the visit.
2. **Define the formulary and evaluation references.** Map medications and diagnoses to the OpenHIS catalogues. Freeze the independent ED outcome reference separately from the agent inputs before running the comparison.
3. **Pack and run the dataset.** List the case files in a manifest and freeze the inputs. Configure the role and tool models, run the assigned encounters, and generate the report after auditing the OpenHIS records. [Run an experiment](docs/simulator.md#run-an-experiment)

## Study dataset

The [case preparation guide](data/README.md#index-ed-encounter) describes the hospital tables, time cutoff, opening summary and private outcome reference.

## Reproducibility and review

From the repository root on Linux or macOS with Python 3.12, install the editable package and run the development checks.

```sh
uv sync --frozen
uv run pytest -q tests
uv run pytest -q -m "not slow and not camel" tests
uv run ruff check
uv run ruff format --check
uv run pyright
```

Use `uv run twinhospital-inputs` to pack and configure inputs and `uv run twinhospital-run --config RUN` to operate a batch. The registered server releases keep their own commands at their tags.

This repository contains the simulator, OpenHIS deployment assets, case preparation, reporting and review tooling. Use the fictional example for an initial installation check. For a credentialed study, obtain the source data through PhysioNet and prepare the cohort in the authorized environment. The source ED diagnosis and disposition serve as historical comparisons. The medication reference is a clinician form, answered for each case's principal disease before seeing the source prescriptions.

[Run the fictional example](docs/simulator.md#fictional-example) · [Review the implementation](study/SOAP_WORKFLOW.md#implementation) · [Data access](data/README.md)
