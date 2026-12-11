# requires: WORK_DIR ENV_ROOT CLIENT_IMAGE CLIENT_UID JOB_URL WHEEL_URL WHEEL_NAME WHEEL_SHA256 REQS_URL REQS_SHA256 BENCH_CMD RESULT_URL GPU_CSV_URL SAMPLE_GPU MODEL_CACHE_DIR MODEL_CACHE_MOUNT MODEL_FOLDER MODEL_REVISION DATA_URL DATA_SHA256 DATA_PATH DATA_DIR DATA_MOUNT
# Run one LoadJob (`bench job run`) or EvalJob (`bench quality job`) on the GPU
# host: measured latency has no WAN hop, and the engine is only reachable on the
# host's loopback. Inputs and outputs move through presigned URLs. The client
# container runs as CLIENT_UID (denied the metadata service by user-data, so no
# instance-role credentials), gets no secrets or AWS settings in its environment,
# mounts its virtualenv read-only and only WORK_DIR writable, and is removed after.
# With MODEL_CACHE_DIR set (the HF hub cache the engine start downloaded into) it also
# mounts that cache read-only at MODEL_CACHE_MOUNT: the job loads the tokenizer from
# MODEL_FOLDER's MODEL_REVISION snapshot, so a gated model needs no token here. The
# whole hub cache, not the model's folder: huggingface_hub may keep a file's content in
# a hub-level store (snapshots/<rev>/tokenizer.json -> ../../blobs/<etag> ->
# ../../blobs/<xx>/<sha256>), which a folder-only mount leaves dangling. Every snapshot
# file must resolve inside the mount, or the job fails here instead of in the container.
# With DATA_URL set (a workload's pinned public dataset), the first job on the host
# downloads it to DATA_PATH (under DATA_DIR), checks DATA_SHA256 and leaves it
# root-owned and world-readable; later jobs reuse it. DATA_DIR is mounted read-only at
# DATA_MOUNT, where the job's workload path points.
# Dependencies come only from requirements.txt, exported from uv.lock with every
# package hash-pinned (pip --require-hashes); the wheel is installed --no-deps and
# `pip check` confirms the two agree. CLIENT_IMAGE is pinned by digest.

rm -rf "$WORK_DIR"
install -d -o "$CLIENT_UID" -g "$CLIENT_UID" "$WORK_DIR"
curl -fsS --retry 3 -o "$WORK_DIR/job.json" "$JOB_URL" || fail "could not fetch job.json"
curl -fsS --retry 3 -o "$WORK_DIR/$WHEEL_NAME" "$WHEEL_URL" || fail "could not fetch the bench wheel"
echo "$WHEEL_SHA256  $WORK_DIR/$WHEEL_NAME" | sha256sum --check --quiet || fail "wheel checksum mismatch"
curl -fsS --retry 3 -o "$WORK_DIR/requirements.txt" "$REQS_URL" || fail "could not fetch requirements.txt"
echo "$REQS_SHA256  $WORK_DIR/requirements.txt" | sha256sum --check --quiet || fail "requirements checksum mismatch"
chown -R "$CLIENT_UID:$CLIENT_UID" "$WORK_DIR"

MODEL_MOUNT=""
if [ -n "$MODEL_CACHE_DIR" ]; then
  snapshot="$MODEL_CACHE_DIR/$MODEL_FOLDER/snapshots/$MODEL_REVISION"
  [ -f "$snapshot/tokenizer.json" ] \
    || fail "no tokenizer.json in snapshot $MODEL_REVISION under $MODEL_CACHE_DIR/$MODEL_FOLDER: was this model's engine started on this host?"
  hub="$(readlink -f "$MODEL_CACHE_DIR")"
  for f in "$snapshot"/*; do
    real="$(readlink -f "$f" || true)"
    [ -n "$real" ] && [ -e "$real" ] || fail "snapshot file $f is a dangling link"
    case "$real" in
      "$hub"/*) ;;
      *) fail "snapshot file $f resolves outside $MODEL_CACHE_DIR ($real): the client container would not see it" ;;
    esac
  done
  MODEL_MOUNT="$MODEL_CACHE_DIR:$MODEL_CACHE_MOUNT:ro"
fi

DATA_MOUNT_ARG=""
if [ -n "$DATA_URL" ]; then
  case "$DATA_PATH" in "$DATA_DIR"/*) ;; *) fail "dataset path $DATA_PATH is not under $DATA_DIR" ;; esac
  if [ ! -f "$DATA_PATH" ]; then
    data_dir="$(dirname "$DATA_PATH")"
    mkdir -p "$data_dir"
    chmod 755 "$DATA_DIR" "$data_dir"
    curl -fsS -L --proto =https --proto-redir =https --retry 3 -o "$DATA_PATH.part" "$DATA_URL" \
      || { rm -f "$DATA_PATH.part"; fail "could not fetch the workload dataset"; }
    echo "$DATA_SHA256  $DATA_PATH.part" | sha256sum --check --quiet \
      || { rm -f "$DATA_PATH.part"; fail "workload dataset checksum mismatch"; }
    chmod 644 "$DATA_PATH.part"
    mv "$DATA_PATH.part" "$DATA_PATH"
  fi
  DATA_MOUNT_ARG="$DATA_DIR:$DATA_MOUNT:ro"
fi

# One virtualenv per wheel and requirements (so per extra), reused by every job on this host.
ENV_DIR="$ENV_ROOT/$WHEEL_SHA256-$REQS_SHA256"
if [ ! -x "$ENV_DIR/bin/bench" ]; then
  rm -rf "$ENV_DIR"
  install -d -o "$CLIENT_UID" -g "$CLIENT_UID" "$ENV_DIR"
  INSTALL='python -m venv /env'
  INSTALL+=' && /env/bin/pip install --quiet --no-cache-dir --require-hashes --no-deps -r /work/requirements.txt'
  INSTALL+=' && /env/bin/pip install --quiet --no-cache-dir --no-deps "/work/$1" && /env/bin/pip check'
  docker run --rm --user "$CLIENT_UID:$CLIENT_UID" --env HOME=/tmp \
    --volume "$ENV_DIR:/env" --volume "$WORK_DIR:/work:ro" "$CLIENT_IMAGE" \
    sh -c "$INSTALL" sh "$WHEEL_NAME" \
    >>"$WORK_DIR/install.log" 2>&1 || fail_log "bench wheel install failed" "$WORK_DIR/install.log"
fi

# >>> GPU record: the same in aws_scripts/run_job.sh and runpod_scripts/run_job.sh (a
# test compares the two). With SAMPLE_GPU=1 the job's gpu.csv is, in this order: the
# host's facts (gpu-host.csv: CPU model; on RunPod also the pod's allow-listed
# variables), the GPU record taken once at the job's start (gpu-info.csv: ids, power
# limits, max SM and memory clocks, application clocks, ECC mode, CUDA version) and the samples every 1000 ms (gpu-samples.csv);
# loom_bench.metrics.gpu reads it. The record and the sampler run in the background, so
# the job starts when it did before they existed. nvidia-smi refuses a whole query for
# one field it does not know, so each column is queried under the first of its names
# this driver accepts, or left out and named on a "# loom-gpu-rejected" line: a refused
# field never costs the other columns.
GPU_SAMPLE_COLUMNS=(timestamp index utilization.gpu memory.used memory.total power.draw
  "clocks.current.sm clocks.sm" "clocks.current.memory clocks.mem" temperature.gpu
  "clocks_event_reasons.active clocks_throttle_reasons.active"
  "clocks_event_reasons.sw_power_cap clocks_throttle_reasons.sw_power_cap")
GPU_INFO_COLUMNS=(index uuid pci.bus_id name driver_version power.limit enforced.power.limit
  power.default_limit power.min_limit power.max_limit
  "clocks.max.sm clocks.max.streaming_multiprocessor" "clocks.max.memory clocks.max.mem"
  "clocks.applications.graphics clocks.applications.gr"
  "clocks.applications.memory clocks.applications.mem" ecc.mode.current)

smi_accepts() {
  nvidia-smi --query-gpu="$1" --format=csv,noheader,nounits >/dev/null 2>&1 </dev/null
}

# Set SMI_QUERY to the comma-joined --query-gpu list for the columns "$@" (each a
# space-separated list of its names): every first name, when nvidia-smi accepts them in
# one query, else each column's first accepted name. A "# loom-gpu-rejected" line on
# stdout names each column left out.
smi_query() {
  local col f first=() kept=()
  for col in "$@"; do first+=("${col%% *}"); done
  SMI_QUERY="$(IFS=,; echo "${first[*]}")"
  if smi_accepts "$SMI_QUERY"; then
    return 0
  fi
  for col in "$@"; do
    for f in $col; do
      if smi_accepts "$f"; then
        kept+=("$f")
        continue 2
      fi
    done
    echo "# loom-gpu-rejected ${col// /|}"
  done
  SMI_QUERY="$(IFS=,; echo "${kept[*]-}")"
}

# $1 with only plain characters kept, at most 200 of them.
plain() {
  printf '%s' "$1" | tr -cd 'A-Za-z0-9 ._:/()@+-' | cut -c 1-200
}

gpu_host() {
  local cpu
  cpu="$(sed -n 's/^model name[[:space:]]*:[[:space:]]*//p' /proc/cpuinfo 2>/dev/null | head -n 1)" || true
  echo "# loom-host cpu_model $(plain "$cpu")"
}

gpu_info() {
  local cuda
  smi_query "${GPU_INFO_COLUMNS[@]}"
  echo "# loom-gpu-info-fields $SMI_QUERY"
  nvidia-smi --query-gpu="$SMI_QUERY" --format=csv,noheader,nounits </dev/null 2>/dev/null \
    | sed 's/^/# loom-gpu-info /' || true
  cuda="$(nvidia-smi </dev/null 2>/dev/null | sed -n 's/.*CUDA Version: *\([0-9.]*\).*/\1/p' | head -n 1)" || true
  echo "# loom-host cuda_version $cuda"
}

gpu_sampler() {
  smi_query "${GPU_SAMPLE_COLUMNS[@]}"
  echo "# loom-gpu-sample-fields $SMI_QUERY"
  exec nvidia-smi --query-gpu="$SMI_QUERY" --format=csv,noheader,nounits -lms 1000
}

# Kill the GPU record's and the sampler's background processes, if still running.
stop_gpu_record() {
  local pid
  for pid in $SMI_PID $INFO_PID; do
    kill "$pid" 2>/dev/null || true
    wait "$pid" 2>/dev/null || true
  done
  SMI_PID="" INFO_PID=""
}
# <<< GPU record

SMI_PID="" INFO_PID=""
trap 'for p in $SMI_PID $INFO_PID; do kill "$p" 2>/dev/null || true; done' EXIT
if [ "$SAMPLE_GPU" = 1 ]; then
  gpu_host >"$WORK_DIR/gpu-host.csv" || true
  gpu_sampler >"$WORK_DIR/gpu-samples.csv" 2>>"$WORK_DIR/gpu.err" &
  SMI_PID=$!
  gpu_info >"$WORK_DIR/gpu-info.csv" 2>>"$WORK_DIR/gpu.err" &
  INFO_PID=$!
fi

rc=0
docker run --rm --network host --user "$CLIENT_UID:$CLIENT_UID" --env HOME=/tmp \
  --volume "$ENV_DIR:/env:ro" --volume "$WORK_DIR:/work" ${MODEL_MOUNT:+--volume "$MODEL_MOUNT"} \
  ${DATA_MOUNT_ARG:+--volume "$DATA_MOUNT_ARG"} "$CLIENT_IMAGE" \
  /env/bin/bench "${BENCH_CMD[@]}" --in /work/job.json --out /work/result.json \
  >>"$WORK_DIR/client.log" 2>&1 || rc=$?

stop_gpu_record
if [ "$SAMPLE_GPU" = 1 ]; then
  cat "$WORK_DIR/gpu-host.csv" "$WORK_DIR/gpu-info.csv" "$WORK_DIR/gpu-samples.csv" \
    >"$WORK_DIR/gpu.csv" || fail "could not join the GPU record"
fi
[ "$rc" -eq 0 ] || fail_log "bench ${BENCH_CMD[*]} exited $rc" "$WORK_DIR/client.log"

curl -fsS --retry 3 -T "$WORK_DIR/result.json" "$RESULT_URL" || fail "result upload failed"
if [ "$SAMPLE_GPU" = 1 ]; then
  curl -fsS --retry 3 -T "$WORK_DIR/gpu.csv" "$GPU_CSV_URL" || fail "GPU sample upload failed"
fi
echo "loom-job-done"
