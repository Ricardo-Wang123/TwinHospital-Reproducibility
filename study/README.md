# ED pre-consultation and formulary-based medication selection

Every patient completes each of the nine conditions once. A single fixed Gemma checkpoint serves the simulated patient, physician, prescribing assistant and pre-consultation assistant in separate sessions. The 100-patient cohort contains 20 patients in each of five principal-condition strata, giving 100 encounters per workflow and 900 overall. In formulary-based medication selection (B), the physician selects drug names for the principal ED condition. The recorded selection is the set of names read back from the signed OpenHIS order.

| Workflow | Observation and action sequence |
| --- | --- |
| A1 | The physician reads the opening IPS and interviews the patient directly. |
| A2 | The physician reads the IPS and the frozen intake report, opens the consultation, selects a follow-up question and receives the answer. |
| A3 | The physician reads the IPS, opens the consultation, selects a follow-up question and receives the answer. The identical intake report is then released. |
| B1 | The physician selects and signs names from the shared hospital formulary. |
| B2 | The assistant proposes names first. The physician considers the proposal and signs the final selection. |
| B3 | The physician proposes names first. The assistant sees this proposal and gives feedback. The physician then signs a final selection. |
| C (all workflows) | After OpenHIS returns the issued names, the treating physician uses the released evidence to choose admission or ED discharge. OpenHIS returns the locked disposition record. |

Case contents, the source-release policy, formulary, checkpoint and generation settings are fixed. All encounters use seed 17. Each patient's assisted report is prepared once at seed 101 and shared across A2/A3 conditions. Report preparation is outside the encounter count. Each encounter has separate role contexts, a fresh registration and one issued order and one ED disposition. A resumed encounter retains its original assignment.

Compare A conditions at a fixed B and B conditions at a fixed A. Each patient contributes one signed set per workflow, and comparisons are paired within patients. The reviewing physician sees the same eligible case evidence and shared medication catalogue. The historical medication set and the agent's prescriptions are withheld during physician review. The agent receives neither reference. [Scoring](../results/README.md) · [Implementation](../simulator/sandbox/experiments/linked/prescribing_trial.py)
