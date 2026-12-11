#!/bin/bash
# Configure, provision and run one ED batch on its own native OpenHIS instance, then status, audit and report.
# Usage: native_batch.sh BATCH PORT BUNDLE [configure options...]
#
# BATCH names the batch and its OpenHIS project twinhospital-exp-smoke-<BATCH with _ as ->. PORT is the
# gateway port (28082-28199). BUNDLE is a packed bundle folder under TH_WORK. The batch folder is
# TH_WORK/BATCH and must not exist; logs go to TH_WORK/logs. The log ends with BATCH_DONE.
#
# Environment:
#   TH_WORK            workspace with bundles and logs/ (required)
#   TH_OPENHIS_ASSETS  extracted OpenHIS runtime, openhis-reader/ (required)
#   TH_PROVIDER        provider profile JSON (required)
#   TH_DATA_POLICY     data-policy JSON covering the provider endpoint (required)
#   TH_API_KEY_FILE    model API key, copied to BATCH/api.key with mode 0600 (required)
#   TH_DIAGNOSIS_SQL   SQL files applied after provisioning, separated by spaces (optional)
#   TH_DIAGNOSIS_ROWS  rows cln_condition_definition must then hold (required with TH_DIAGNOSIS_SQL)
#   TH_REFERENCE, TH_MEDICATION_REFERENCE   report references (optional)
#   TH_NATIVE_BIN      folder holding the docker stand-in (default: deploy/openhis-native/bin)
#   TH_NATIVE_SYSTEM_PATH   system directories searched after the stand-in (optional)
#   TH_SCENARIO_DESIGN   ED design selected by the chain (default: emergency-v3)
# The configuration is the ED comparison of the run guide: the selected design, fhir-r4,
# --medication-names-only --verify-document-facts --prescribing-diagnosis own_assessment, then the extra options.
set -u
umask 077
R=${TH_REPO:-$(cd "$(/usr/bin/dirname "$0")/.." && pwd)}
export PATH="${TH_NATIVE_BIN:-$R/deploy/openhis-native/bin}:${TH_NATIVE_SYSTEM_PATH:-/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin}" TZ=Asia/Shanghai
[ $# -ge 3 ] || { sed -n '2,4p' "$0"; exit 2; }
B=$1; PORT=$2; BUNDLE=$3; shift 3
: "${TH_WORK:?}" "${TH_OPENHIS_ASSETS:?}" "${TH_PROVIDER:?}" "${TH_DATA_POLICY:?}" "${TH_API_KEY_FILE:?}"
W=$TH_WORK
A=$TH_OPENHIS_ASSETS
NAME=twinhospital-exp-smoke-$(echo "$B" | tr 'A-Z_' 'a-z-')
export TH_OPENHIS_PROJECT=$NAME TH_OPENHIS_PORT=$PORT TH_OPENHIS_ASSETS=$A
cd "$R"
mkdir -p "$W/logs"
log() { echo "$(date -u +%FT%TZ) [$B] $*"; }
err() { grep -o -E "[A-Za-z]+(Error|Exception)[^\"]{0,200}" "$1" | tail -2; }
[[ $B =~ ^[a-z0-9_]+$ ]] || { log "batch names use a-z, 0-9 and _"; exit 1; }
test ! -e "$W/$B" || { log "$W/$B exists"; exit 1; }
test -d "$W/$BUNDLE" || { log "no bundle $W/$BUNDLE"; exit 1; }
test -f "$TH_DATA_POLICY" || { log "no data policy"; exit 1; }
# SO_REUSEADDR, as nginx sets it: a port is busy only while a socket is bound to it, not while closed connections wait in TIME_WAIT.
python3 -c "import socket,sys; s=socket.socket(); s.setsockopt(socket.SOL_SOCKET,socket.SO_REUSEADDR,1); s.bind(('127.0.0.1',int(sys.argv[1])))" "$PORT" || { log "port $PORT busy"; exit 1; }
[ -z "$(docker ps -aq --filter label=com.docker.compose.project=$NAME)" ] || { log "project $NAME exists"; exit 1; }
.venv/bin/python -m twinhospital.handoff.inputs configure \
  --bundle "$W/$BUNDLE" --assets "$A" --provider "$TH_PROVIDER" --data-policy "$TH_DATA_POLICY" \
  --mode comparison --scenario-design "${TH_SCENARIO_DESIGN:-emergency-v3}" --his-interface fhir-r4 --medication-names-only --verify-document-facts \
  --prescribing-diagnosis own_assessment "$@" \
  --batch "$B" --output "$W/$B" > "$W/logs/${B}_configure.log" 2>&1 || { log "configure failed"; err "$W/logs/${B}_configure.log"; exit 1; }
chmod 700 "$W/$B"; install -m 600 "$TH_API_KEY_FILE" "$W/$B/api.key"
printf 'TH_OPENHIS_PROJECT=%s\nTH_OPENHIS_PORT=%s\nTH_OPENHIS_ASSETS=%s\nPATH=%s\n' "$NAME" "$PORT" "$A" "$PATH" > "$W/$B/openhis.env"
RUN=$W/$B/run.local.json
.venv/bin/python -m twinhospital.handoff.run --config "$RUN" provision > "$W/logs/${B}_provision.log" 2>&1 || { log "provision failed"; err "$W/logs/${B}_provision.log"; exit 1; }
PSQL=(docker compose -p "$NAME" --env-file deploy/openhis-experiment/runtime/secrets.env -f deploy/openhis-experiment/compose.yaml
      exec -T postgres psql -X -q -U postgres -d openhis_205_local -v ON_ERROR_STOP=1)
ROWS=
if [ -n "${TH_DIAGNOSIS_SQL:-}" ]; then
  : "${TH_DIAGNOSIS_ROWS:?set with TH_DIAGNOSIS_SQL}"
  for f in $TH_DIAGNOSIS_SQL; do
    "${PSQL[@]}" < "$f" > /dev/null 2> "$W/logs/${B}_diagnosis_sql.err" || { log "diagnosis SQL failed: $f"; exit 1; }
  done
  ROWS=$("${PSQL[@]}" -At -c "SELECT count(*) FROM cln_condition_definition")
  [ "$ROWS" = "$TH_DIAGNOSIS_ROWS" ] || { log "cln_condition_definition rows $ROWS, expected $TH_DIAGNOSIS_ROWS"; exit 1; }
fi
.venv/bin/python -m twinhospital.handoff.run --config "$RUN" check > "$W/logs/${B}_check.log" 2>&1 || { log "check failed"; err "$W/logs/${B}_check.log"; exit 1; }
log "ready: rows ${ROWS:-not checked}, $(grep -o -E '"(input_cases|planned_encounters)": [0-9]+' "$W/logs/${B}_check.log" | sort -u | tr '\n' ' ')"
MARK=$W/$B/.run_started; touch "$MARK"
log "run started"
.venv/bin/python -m twinhospital.handoff.run --config "$RUN" run --execute > "$W/$B/run.log" 2>&1
log "run exit=$?"
.venv/bin/python -m twinhospital.handoff.run --config "$RUN" status > "$W/$B/status.log" 2>&1; log "status exit=$?"
.venv/bin/python -m twinhospital.handoff.run --config "$RUN" audit --observe-native > "$W/$B/audit.log" 2>&1
log "audit exit=$? $(grep -o -E 'Live ED closures verified: [0-9]+' "$W/$B/audit.log")"
REPORT=()
[ -z "${TH_REFERENCE:-}" ] || REPORT+=(--reference "$TH_REFERENCE")
[ -z "${TH_MEDICATION_REFERENCE:-}" ] || REPORT+=(--medication-reference "$TH_MEDICATION_REFERENCE")
.venv/bin/python -m twinhospital.handoff.run --config "$RUN" report "${REPORT[@]}" > "$W/$B/report.log" 2>&1
log "report exit=$?"
log "simulator .py files modified during the run: $(find "$R/src/twinhospital" "$R/deploy" -name '*.py' -newer "$MARK" -not -path '*/.venv/*' | sed "s#$R/##" | tr '\n' ' ')"
echo BATCH_DONE
