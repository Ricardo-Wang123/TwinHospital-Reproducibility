# Native OpenHIS without Docker

This folder runs the OpenHIS experiment deployment on a Linux host without Docker, such as a GPU server that is itself a container. `bin/docker` is a stand-in for the few Docker calls that `deploy/openhis-experiment/manage.py` and `native_observation.py` make. It starts the same three services natively, PostgreSQL 16, the OpenHIS backend jar on Java 17 and an nginx gateway built from `proxy.conf`, all on 127.0.0.1. Any other Docker command fails with exit status 2.

The simulator code is unchanged, so run fingerprints (`run_batch.code_fingerprint()`) equal those of a Docker deployment. [Docker deployment](../openhis-experiment/compose.yaml) · [OpenHIS runtime](../../openhis/README.md)

## Install

Run `install.sh` as root on Ubuntu 24.04. It installs PostgreSQL 16, OpenJDK 17 and nginx without starting a system service or a default cluster. It also generates the `en_US.UTF-8` locale of the seed database, creates the PostgreSQL account (`thpg`) and creates the state folder. Packages live on the host's own disk, so run it again after the host or container is rebuilt.

## Use

From the repository root, put the stand-in and system programs on `PATH` and select the project.

```sh
export PATH="${TH_NATIVE_BIN:-$PWD/deploy/openhis-native/bin}:${TH_NATIVE_SYSTEM_PATH:-/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin}"
export TH_OPENHIS_ASSETS=/path/to/openhis-reader
export TH_OPENHIS_PROJECT=twinhospital-exp-smoke-example TH_OPENHIS_PORT=28150
python3 deploy/openhis-experiment/manage.py up
```

| Docker deployment | Native stand-in |
| --- | --- |
| `postgres:16.2` image and its data volume | Distribution PostgreSQL 16, one cluster per project in `pgdata/`, run by `thpg` |
| `upgrade` service | `openhis-seed/run-upgrades.sh` on every `up` |
| `eclipse-temurin:17-jre` backend | Distribution OpenJDK 17 with the backend command and environment read from `compose.yaml` |
| `nginx:1.27-alpine` gateway | Distribution nginx with `proxy.conf`, listening on the project's port; workers run as `www-data` and reach their temp folders through the project's `nginx` folder (mode 0711) |
| Isolated Docker networks | Loopback ports only |
| Compose labels | `project.json`, which records the `compose.yaml` path of the first `up` |
| `docker compose exec postgres psql` | `psql` over the cluster's Unix socket in `pgdata/`, where local connections are trusted |

A project's first `up` binds it to the checkout that ran it, as Compose labels do. `manage.py` refuses that project from any other checkout.

On a fresh release, the account starting the projects needs write access to `deploy/openhis-experiment/runtime/` or permission to create that directory. The first `manage.py` invocation creates the shared `secrets.env` with mode 0600. Several projects can start together and receive the same complete database password and signing secret. An existing private file is reused. Keep that file with its deployment when recovering existing instances.

To initialize the shared database and signing secrets before launching services, set the environment above and run `python3 deploy/openhis-experiment/manage.py status` once.

The first `manage.py provision` after database startup also initializes the shared clinical accounts. One project completes the identity transaction, schedule and fixtures under a release-local file lock. It then publishes the complete private `runtime/accounts/credentials.json` and creates `runtime/accounts/.provision-ready-v1`. The other projects can then provision their separate databases concurrently. A project that already has credentials reuses them.

After an interrupted first provision, rerun the same command. The operating system releases the lock when the process exits. The next provision can reuse complete account credentials from the private staging directory. Keep the release's runtime directory with the databases it provisioned. On older releases without this account lock, finish one project's full provision before provisioning the remaining projects in parallel.

Native observation runs each SQL statement as three Docker calls: `docker ps` and `docker inspect` for the ownership check in `manage.py`, then `compose exec psql`. `bin/docker` answers these three forms in the shell, from the one-line files `config_file` and `pg_port` that `docker_shim.py` writes beside `project.json`; any other call goes to `docker_shim.py`. This avoids three Python starts and a password login over TCP for each statement: in a Linux server benchmark, the time per statement fell from about 98 ms to 14 ms.

A service counts as running only while its pid file names a process whose command line holds the project's own folder (`pgdata`, `backend/tmp` or `nginx`). A stale pid file whose pid now belongs to another process is ignored, and `stop` never signals that process.

Observation snapshots read the scope column types once per database object. They filter integer and character columns directly. On an idle, populated instance, run `uv run python -m twinhospital.tools.snapshot_equivalence` from the repository root with the project's environment. It compares both queries for each encounter and each patient alone, including patients without an encounter. It prints counts and differing table names. Exit status 0 means all scopes matched, 1 means snapshots differed, and 2 means the comparison could not finish.

Native writes still run one at a time per instance. Gateway journal entries from other workers can appear between a native request's intent and outcome. The audit pairs native entries by request ID and gateway entries by run and action ID. Each journal append holds a file lock and completes its `fsync` before returning.

## Ports and state

| Service | Port |
| --- | --- |
| Gateway | `TH_OPENHIS_PORT` = 28000 + n |
| PostgreSQL | 26000 + n |
| Backend | 27000 + n |

All three ports stay below 32768, outside Linux's default ephemeral range (32768–60999). An outgoing connection can take a port inside that range between the stand-in's free-port check and the service's bind, and the risk grows with the number of open sockets. On a host whose `ip_local_port_range` reaches below 28999, pick gateway ports whose three ports lie outside it. A project keeps the ports in its `project.json` from its first `up`.

Projects other than `twinhospital-exp` need a name `twinhospital-exp-smoke-*` and a gateway port in 28082–28199 (`native_his.isolated_port`). Each project keeps its state in `TH_NATIVE_STATE/<project>/` (default `/srv/twinhospital-native/projects`): `project.json`, `pgdata/`, `pglog/`, `backend/`, `nginx/`, `logs/` and the pid files. Folders are mode 0711, and `pgdata/` and `pglog/` belong to `thpg`, because PostgreSQL refuses to run as root.

| Variable | Default | Meaning |
| --- | --- | --- |
| `TH_NATIVE_BIN` | `deploy/openhis-native/bin` in the checkout | Batch launchers search this directory first for the stand-in |
| `TH_NATIVE_SYSTEM_PATH` | `/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin` | Complete system search path after the stand-in for both batch launchers |
| `TH_NATIVE_STATE` | `/srv/twinhospital-native/projects` | Project state |
| `TH_NATIVE_PGBIN` | `/usr/lib/postgresql/16/bin` | PostgreSQL programs |
| `TH_NATIVE_PG_USER` | `thpg` | Account that runs PostgreSQL |
| `TH_NATIVE_GATEWAY_USER` | `www-data` | Account of the nginx worker processes |

`manage.py stop` (`docker compose stop`) stops the gateway, the backend and PostgreSQL, and keeps the state.

## Batches

| Tool | Use |
| --- | --- |
| `/bin/bash scripts/native_batch.sh BATCH PORT BUNDLE [options]` | Configures an ED comparison batch, provisions its own instance, applies extra diagnosis SQL and checks its row count, then runs check, run, status, audit and report. |
| `/bin/bash scripts/native_concurrency_test.sh TAG N OFFSET PORT [options]` | Runs N such batches at once on small bundles packed from the manifest and samples the load. |
| `src/twinhospital/tools/native_load_sampler.py` | Writes runner, OpenHIS and vLLM load to JSONL: CPU, memory, queue, tokens, prefix cache and GPU. It records numbers only. |
| `uv run python -m twinhospital.tools.batch_chains COMMAND TAG` | Runs a whole comparison as several recovery chains, one per instance and port. It packs one bundle per part and starts each part with `native_batch.sh`. When a batch ends, it closes, reconciles, plans and runs the next recovery batch, until every assignment has a final result or a person must decide. See [recovery chains](../../docs/simulator.md#run-a-comparison-as-recovery-chains). |

One batch runs in one runner process, which uses at most about one CPU core. One instance holds one batch's observation session. For more throughput, run several batches at once, each on its own instance and port.

`native_batch.sh` and `native_concurrency_test.sh` set `PATH` before their first command lookup. Each batch saves that path in `openhis.env`.

| Ubuntu 24.04 package or location | Programs the launchers and stand-in use |
| --- | --- |
| Stand-in directory | `docker` |
| `coreutils` in `/usr/bin` | `chmod`, `date`, `dirname`, `install`, `mkdir`, `nohup`, `seq`, `sort`, `tail`, `touch`, `tr`. `native_batch.sh` and `native_concurrency_test.sh` call `/usr/bin/dirname` to locate the checkout. |
| `bash`, `dash`, `findutils`, `grep`, `sed` in `/usr/bin` | `bash`, `sh`, `find`, `grep`, `sed`. The stand-in runs the release's `openhis-seed/run-upgrades.sh` with `sh`. |
| `util-linux` | `/usr/bin/setsid`, `/usr/sbin/runuser` |
| System Python and simulator virtual environment | `python3` for batch setup and load sampling, `/usr/bin/python3` for the stand-in, `.venv/bin/python` for the handoff commands |
| OpenJDK 17 and nginx from `install.sh` | `/usr/bin/java`, `/usr/sbin/nginx` |
| PostgreSQL 16 server and client from `install.sh` | `initdb`, `pg_ctl`, `postgres`, `pg_isready`, `dropdb`, `createdb`, `pg_restore`, `psql` under `TH_NATIVE_PGBIN`. The client also supplies a `psql` command in `/usr/bin`. |
| Optional NVIDIA driver utilities | `nvidia-smi` for `TH_GPUS`. GPU samples require this program on the system path. |

### Starting partitions in stages

For a routed comparison, prepare every part once with the same design, either `--scenario-design emergency-v3` or `--scenario-design emergency-v4`. Give each part its own OpenHIS port. Several parts may use the same GPU endpoint. Use `--part-route PART PROVIDER_JSON POLICY_JSON` for each part and optionally `--release-root REPOSITORY` to pin the execution checkout. Preparation records hashes of the source manifest, the bundle receipt and manifest, the runtime cases, and each route's provider and policy. The plan stores policy provenance separately for each part.

Start the available parts with `uv run python -m twinhospital.tools.batch_chains start TAG --only p1 p5 p9` from the chosen checkout root. The remaining parts stay new. The same command can be repeated safely, and `start TAG` starts all remaining new parts. Each routed v3 or v4 part receives its own partition identity from the plan when it runs or recovers. Use that same plan for the merged report.
