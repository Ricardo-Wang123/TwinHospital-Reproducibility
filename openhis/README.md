# OpenHIS runtime and deployment

The three-stage ED study registers the visit, verifies its final pharmacy-approved medication names, and reads back the physician-signed, locked ED note and disposition. [Current study](../study/README.md)

TwinHospital uses OpenHIS 2.0.5 to register visits and store signed orders and notes. The run guide uses the TwinHospital FHIR R4 operation bridge. The bridge translates each request into an OpenHIS business operation and returns the recorded state.

The native registration service creates an ambulatory OpenHIS registration for the simulated ED encounter. This registration links the approved order, the locked note and ED disposition to the same patient and visit.

## Runtime and deployment assets

| Asset | Contents |
| --- | --- |
| `openhis-twinhospital-runtime.tar.gz` | Java 17 backend, PostgreSQL seed and local provisioning files. Extracts to `openhis-reader/`. |
| `openhis-backend-source-2.0.5.tar.gz` | Java and Maven source corresponding to the packaged backend, with upstream notices. |
| [Deployment configuration](../deploy/openhis-experiment/compose.yaml) | Docker Compose services for the isolated backend, database and gateway. |

This repository includes the deployment configuration and bridge. Obtain the OpenHIS 2.0.5 backend source separately for source inspection. Supply the OpenHIS runtime from your installation. Set `OPENHIS_RUNTIME_ARCHIVE` to its archive when following the simulator setup guide.

## Start OpenHIS

The experiment launcher sets `TH_OPENHIS_ASSETS` and provisions the hospital. For direct deployment, set `OPENHIS` to the extracted `openhis-reader/` directory and run the commands below from the repository root. [Run an experiment](../docs/simulator.md#run-an-experiment)

```sh
export TH_OPENHIS_ASSETS="$OPENHIS"
python3 deploy/openhis-experiment/manage.py up
python3 deploy/openhis-experiment/manage.py provision
python3 deploy/openhis-experiment/manage.py status
```

The default gateway address is `127.0.0.1:28081`. If the default TwinHospital deployment is already running, use a separate checkout and set an unused project name and port before configuring, starting, or auditing the new run.

```sh
export TH_OPENHIS_PROJECT=twinhospital-exp-smoke-reader
export TH_OPENHIS_PORT=28082
```

One instance holds one batch's observation session at a time; a second batch stops with `An observation session already owns the instance`. Each instance has its own observation write lock, so batches on separate instances do not wait for one another's OpenHIS writes.

On a Linux host without Docker, put `deploy/openhis-native/bin` first on `PATH`. Its `docker` stand-in runs the same services natively on loopback, and the commands above work unchanged. [Native deployment](../deploy/openhis-native/README.md)

## Database and clinical dictionaries

The startup database uses the matching OpenHIS schema, software terminology, frequencies, access roles, and settings. The virtual institution, registration service, self-pay contract, document type, and pharmacy routing are defined in [reader-bootstrap.sql](../deploy/openhis-experiment/reader-bootstrap.sql). Provisioning adds local role accounts, a rolling schedule, and the simulated formulary. It also registers the ED disposition form type (`TH_ED_DISPOSITION`) when the seed lacks it. OpenHIS creates documents of an unregistered type but shows them without a type name. Patients, encounters, prescriptions, notes, and transactions start empty. [Schedule](../deploy/openhis-experiment/reader-schedule.sql) · [Formulary fixture](../deploy/openhis-experiment/experiment-fixtures.sql)

The reader runtime includes five simulated products and a diagnosis catalogue. Product entries distinguish dose units from dispensing units. Prices and stock belong to the simulated institution. Inputs that add products or diagnoses also supply matching catalogue entries and provisioning fixtures. [Product mappings](../deploy/openhis-experiment/catalog_mapping.json) · [Diagnosis mappings](../deploy/openhis-experiment/diagnosis_mapping.json)

OpenHIS creates new patient and encounter identifiers for each assignment. [Encounter records and readback](#records-supported-across-protocols) · [OpenHIS connector](../src/twinhospital/linked/native_his.py)

## Hospital interfaces

TwinHospital maintains the queue, imported chart, dialogue, handoff, and review decisions. The adapter authenticates with the assigned role, submits hospital operations, and reads back the native encounter, diagnoses, issued medication names, disposition and locked note from OpenHIS. Provisioning and independent audits access the database separately from workflow requests. Browser interactions and form checks require a browser evaluation.

Each assignment starts from a frozen case with a fresh agent context and fresh identifiers for the patient, encounter, and business records. The trace links the intake report to the consultation, pharmacy feedback to prescription revisions, and the approved order and disposition to the locked note. [Case format](../data/README.md)

The ED comparison uses `--his-interface fhir-r4`. The native adapter also accepts name-only orders.

### FHIR R4 workflow operations

The FHIR R4 bridge receives `application/fhir+json` at `POST [base]/$th-…` on an assignment-scoped loopback endpoint. `GET [base]/metadata` returns the `CapabilityStatement`. `GET [base]/OperationDefinition/{id}` describes each operation's parameters and cardinalities. Requests carry `Parameters` with logical `Patient` and `Encounter` references and identifiers for the case, assignment, actor, and target objects. Historical FHIR collections enter as a `Bundle` resource parameter on the project-defined `$th-history-fhir-import` operation. The encounter study store supplies the physician’s chart pages. Other structured workflow artifacts use JSON `Attachment` fields. The response is a `Parameters` receipt with the readback or an `OperationOutcome` on rejection or error. Reconcile transport uncertainty before retrying. [Bridge implementation](../src/twinhospital/linked/fhir_his.py)

| Workflow step | FHIR R4 project operations | OpenHIS action and readback |
| --- | --- | --- |
| Registration and reception | `$th-registration-create`, `$th-encounter-begin-consultation` | Create the patient and registration, then start reception and verify the bound encounter and physician. |
| Diagnosis | `$th-diagnosis-catalogue`, `$th-consultation-save` | Read the hospital diagnosis catalogue, save selected diagnoses, and verify the resulting diagnosis records. The consultation narrative and transcript stay with the simulator. |
| ED disposition | `$th-encounter-record-disposition` | Record admission or ED discharge and retrieve the locked form with its physician, visit and medication-order identifiers. |
| Prescription | `$th-order-save`, `$th-order-attest` | Save mapped medication lines, sign under the registered physician, and verify the native request identifiers and signed state. |
| Documentation | `$th-note-save`, `$th-note-revise`, `$th-note-attest` | Save and retrieve the document, check its version binding, then submit and verify the locked content. |
| Cash settlement (v4) | `$th-charge-settle` | Read the signed requests' charge items, pre-settle and confirm payment. Verify the settled charges, cashier, payment ID, paid amount and recorded cash channel. |
| Pharmacy (v4) | `$th-dispense-prepare`, `$th-dispense-issue`, `$th-dispense-read` | Check the preparer directory, submit the reserved lots, issue and join the completed slips to the dispensing records. |

These are TwinHospital workflow operations over FHIR R4. The adapter checks authorization, identity, version, idempotency, and readback, then translates the operations into OpenHIS application requests. The read-only FHIR exporter supplied with OpenHIS runs as a separate service. A connector for another HIS needs equivalent operations, mappings, role permissions, and receipts.

### Records supported across protocols

OpenHIS reads back the encounter, signed medication order, locked disposition and locked note. The pharmacist’s reviews and the physician’s returned versions stay in the trace. Registration retains the native ambulatory registration and its fee receipt.

## Build the backend from source

For a source build, use JDK 17 and Maven from the extracted backend source directory. The resulting JAR is `whale-health/health-app/target/health-app-2.0.5.jar`.

```sh
mvn -B -ntp -pl whale-health/health-app -am -DskipTests package
```

## Licenses

The OpenHIS package supplies the GNU Lesser General Public License v3 and the GNU General Public License v3 distribution text. [LICENSE](LICENSE) · [LICENSE-distribution](LICENSE-distribution)
