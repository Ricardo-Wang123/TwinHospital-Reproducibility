#!/bin/bash
# Throughput test: run N batches at once, each on its own native OpenHIS instance, and sample the load.
# Usage: native_concurrency_test.sh TAG N OFFSET FIRST_PORT [configure options...]
#
# Batch k (1..N) is TAG_bk on gateway port FIRST_PORT+k-1. Its bundle TH_WORK/inputs-TAG-bk holds the
# (OFFSET+k)-th case of every group in manifest order (OFFSET 0 = the first case of each group); it is
# packed once and reused. native_batch.sh runs each batch; native_load_sampler.py writes
# TH_WORK/logs/TAG_samples.jsonl. Ends with CONC_DONE.
#
# Environment: as native_batch.sh, plus
#   TH_MANIFEST         cohort manifest.json; case paths are relative to its folder (required)
#   TH_INHERIT_NATIVE   packed bundle whose native catalogues the small bundles inherit (optional)
#   TH_VLLM_URL         vLLM base URL to sample (optional), TH_GPUS GPU indices to sample (optional)
set -u
umask 077
R=${TH_REPO:-$(cd "$(/usr/bin/dirname "$0")/../.." && pwd)}
export PATH="${TH_NATIVE_BIN:-$R/simulator/deploy/openhis-native/bin}:${TH_NATIVE_SYSTEM_PATH:-/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin}"
[ $# -ge 4 ] || { sed -n '2,3p' "$0"; exit 2; }
TAG=$1; N=$2; OFFSET=$3; PORT0=$4; shift 4
: "${TH_WORK:?}" "${TH_MANIFEST:?}" "${TH_OPENHIS_ASSETS:?}"
W=$TH_WORK
cd "$R/simulator"
mkdir -p "$W/logs"
log() { echo "$(date -u +%FT%TZ) [$TAG] $*"; }
DIRS=()
for k in $(seq 1 "$N"); do
  BUNDLE=inputs-${TAG}-b$k
  if [ ! -d "$W/$BUNDLE" ]; then
    mapfile -t CASES < <(python3 - "$TH_MANIFEST" $((OFFSET + k - 1)) <<'EOF'
import json, sys
from pathlib import Path
manifest, index = Path(sys.argv[1]), int(sys.argv[2])
seen = {}
for row in json.loads(manifest.read_text())['cases']:
    n = seen.get(row['group'], 0)
    seen[row['group']] = n + 1
    if n == index:
        print(manifest.parent / row['path'])
EOF
)
    [ ${#CASES[@]} -gt 0 ] || { log "no case at position $((OFFSET + k - 1))"; exit 1; }
    ARGS=(); for c in "${CASES[@]}"; do ARGS+=(--case "$c"); done
    [ -z "${TH_INHERIT_NATIVE:-}" ] || ARGS+=(--inherit-native "$TH_INHERIT_NATIVE")
    TZ=Asia/Shanghai .venv/bin/python -m handoff.inputs pack "${ARGS[@]}" --assets "$TH_OPENHIS_ASSETS" \
      --output "$W/$BUNDLE" > "$W/logs/pack_$BUNDLE.log" 2>&1 || { log "pack $BUNDLE failed"; exit 1; }
    chmod -R go-rwx "$W/$BUNDLE"
    log "packed $BUNDLE (${#CASES[@]} cases)"
  fi
  DIRS+=(--batch-dir "$W/${TAG}_b$k")
done
SAMPLER=(python3 "$R/simulator/tools/native_load_sampler.py" "$W/logs/${TAG}_samples.jsonl" "${DIRS[@]}")
[ -z "${TH_VLLM_URL:-}" ] || SAMPLER+=(--vllm "$TH_VLLM_URL")
[ -z "${TH_GPUS:-}" ] || SAMPLER+=(--gpus "$TH_GPUS")
nohup setsid "${SAMPLER[@]}" > /dev/null 2>&1 < /dev/null &
log "sampler started"
PIDS=()
for k in $(seq 1 "$N"); do
  B=${TAG}_b$k
  bash "$R/simulator/tools/native_batch.sh" "$B" $((PORT0 + k - 1)) "inputs-${TAG}-b$k" "$@" > "$W/logs/${B}_run.log" 2>&1 &
  PIDS+=($!)
done
log "started ${#PIDS[@]} batches"
for p in "${PIDS[@]}"; do wait "$p"; done
touch "$W/logs/${TAG}_samples.stop"
log "all batches returned"
grep -h -E "ready|run exit|audit exit|failed|BATCH_DONE" "$W"/logs/"${TAG}"_b*_run.log
echo CONC_DONE
