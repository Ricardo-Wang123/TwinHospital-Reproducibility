# ED interview and prescribing workflows

Every patient completes all nine conditions with three sampling seeds. A single fixed Gemma checkpoint serves the simulated patient, physician, prescribing assistant and pre-consultation assistant in separate sessions. The 100-patient cohort contains 20 patients in each of five principal-condition strata. Only a physician-signed, read-back set of catalogue names constitutes the issued prescription.

| Workflow | Observation and action sequence |
| --- | --- |
| A1 | The physician reads the opening IPS and interviews the patient directly. |
| A2 | The physician reads the IPS and the frozen intake report, opens the consultation, selects a follow-up question and receives the answer. |
| A3 | The physician reads the IPS, opens the consultation, selects a follow-up question and receives the answer. The identical intake report is then released. |
| B1 | The physician selects and signs names from the shared hospital formulary. |
| B2 | The assistant proposes names first. The physician considers the proposal and signs the final selection. |
| B3 | The physician proposes names first. The assistant sees this proposal and gives feedback. The physician then signs a final selection. |

Case contents, the source-release policy, formulary, checkpoint and generation settings are fixed. The assisted report is prepared once per patient under a separate seed and shared across all A2/A3 encounters. The three study seeds are 17, 43 and 89. Each trial has separate role contexts, a fresh registration and one terminal issued order. A resumed trial retains its original identity.

Compare A conditions at a fixed B and B conditions at a fixed A. Equal-weight patient estimates keep the three repeats from counting as three independent patients. The reviewing physician sees the same eligible case evidence and shared medication catalogue. The historical medication set and the agent's prescriptions are withheld during physician review. The agent receives neither reference. [Scoring](../results/README.md) · [Implementation](../simulator/sandbox/experiments/linked/prescribing_trial.py)
