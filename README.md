# TwinHospital

TwinHospital links a simulated emergency department interview to a physician-signed medication order in OpenHIS. The study asks how the timing of an intake report and the order of prescribing advice affect the drugs issued for the same patient. All online roles and the intake-report generator use one local Gemma checkpoint.

## Study design

There are 100 patients, 20 each with type 2 diabetes, heart failure, chronic obstructive pulmonary disease, pneumonia or urinary tract infection as the principal ED diagnosis. The study crosses three pre-consultation workflows (A) with three formulary-based medication selection workflows (B). Each patient completes each of the nine workflows once, giving 900 planned encounters at a fixed sampling seed. After the signed medication names are read back, the same physician registers admission to this hospital or discharge from the ED (C). The hospital returns the recorded choice for that visit.

Physicians independently select medications for the assigned principal condition from the same catalogue available to the agent. The primary comparison uses the finalized physician reference. The historical comparison uses recorded MIMIC orders. Both score the original signed OpenHIS prescriptions after converting names to lowercase. In a physician answer, every group joined by `and` is required. One drug from each `or` group satisfies that group. The shared catalogue covers all 169 recorded patient–drug-name pairs in the 100-case cohort.

[Study design](study/README.md) · [Run the study](simulator/README.md) · [Scoring](results/README.md)

## Components

| Component | Contents |
| --- | --- |
| [Simulator](simulator/) | CAMEL role sessions, case-specific evidence, the medication directory and the OpenHIS interface |
| [OpenHIS](openhis/) | Native hospital deployment, product mappings and order readback |
| [Data preparation](data/README.md) | Source tables, reconstruction and controlled-access inputs |
| [Implementation review](study/REVIEW.md) | Reproducible checks and an entirely fictional end-to-end fixture |

Patient-derived inputs, per-encounter transcripts, prescriptions and reference answers belong in the credentialed environment. The software and fictional tests can be used independently.
