# requires: WORK_DIR ENV_ROOT PYTHON_DIR PYTHON_URL PYTHON_SHA256 JOB_URL WHEEL_URL WHEEL_NAME WHEEL_SHA256 REQS_URL REQS_SHA256 BENCH_CMD RESULT_URL GPU_CSV_URL SAMPLE_GPU MODEL_CACHE_DIR MODEL_REVISION DATA_URL DATA_SHA256 DATA_PATH PROC1_ENVIRON JOB_UID JOB_HOME PROC_ROOT
# Run one LoadJob (`bench job run`) or EvalJob (`bench quality job`) in the pod:
# measured latency has no WAN hop and the engine listens only on loopback. Runs as
# root over SSH; the job itself runs as JOB_UID through `job_exec` (no secrets in
# its environment, PID 1's environ unreadable, no new privileges). Inputs and
# outputs move through presigned URLs handled only here, as root, and never in a
# command line. The client Python is a pinned python-build-standalone build, not
# the engine image's; the virtualenv is built as the job user (no package code
# runs as root) and then made root-owned, so jobs cannot modify it.
# Dependencies come only from requirements.txt, exported from uv.lock with every
# package hash-pinned (pip --require-hashes); the wheel is installed --no-deps and
# `pip check` confirms the two agree. With MODEL_CACHE_DIR set, the job loads the
# tokenizer from the MODEL_REVISION snapshot the engine start downloaded, so a gated
# model needs no token here. With DATA_URL set (a workload's pinned public dataset),
# the first job in the pod downloads it to DATA_PATH, checks DATA_SHA256 and leaves it
# root-owned and world-readable; later jobs reuse it.

assert_job_isolated
echo "loom-sys job_isolation ok"

# Kill every process the job user still runs, so nothing outlives the job.
kill_job_processes() {
  local d
  for d in "$PROC_ROOT"/[0-9]*; do
    [ -d "$d" ] || continue
    if [ "$(ls -nd "$d" 2>/dev/null | awk '{print $3}')" = "$JOB_UID" ]; then
      kill -KILL "${d##*/}" 2>/dev/null || true
    fi
  done
}

rm -rf "$WORK_DIR"
install -d -o "$JOB_UID" -g "$JOB_UID" -m 700 "$WORK_DIR"
fetch "$JOB_URL" "$WORK_DIR/job.json" || fail "could not fetch job.json"
fetch "$WHEEL_URL" "$WORK_DIR/$WHEEL_NAME" || fail "could not fetch the bench wheel"
echo "$WHEEL_SHA256  $WORK_DIR/$WHEEL_NAME" | sha256sum --check --quiet || fail "wheel checksum mismatch"
fetch "$REQS_URL" "$WORK_DIR/requirements.txt" || fail "could not fetch requirements.txt"
echo "$REQS_SHA256  $WORK_DIR/requirements.txt" | sha256sum --check --quiet || fail "requirements checksum mismatch"
chown -R "$JOB_UID:$JOB_UID" "$WORK_DIR"

if [ -n "$MODEL_CACHE_DIR" ]; then
  [ -f "$MODEL_CACHE_DIR/snapshots/$MODEL_REVISION/tokenizer.json" ] \
    || fail "no tokenizer.json in snapshot $MODEL_REVISION under $MODEL_CACHE_DIR: was this model's engine started in this pod?"
fi

if [ -n "$DATA_URL" ] && [ ! -f "$DATA_PATH" ]; then
  data_dir="$(dirname "$DATA_PATH")"
  mkdir -p "$data_dir"
  chmod 755 "$(dirname "$data_dir")" "$data_dir"
  fetch "$DATA_URL" "$DATA_PATH.part" || { rm -f "$DATA_PATH.part"; fail "could not fetch the workload dataset"; }
  echo "$DATA_SHA256  $DATA_PATH.part" | sha256sum --check --quiet \
    || { rm -f "$DATA_PATH.part"; fail "workload dataset checksum mismatch"; }
  chmod 644 "$DATA_PATH.part"
  mv "$DATA_PATH.part" "$DATA_PATH"
fi

if [ ! -x "$PYTHON_DIR/bin/python3" ]; then
  tarball="$WORK_DIR/python.tar.gz"
  fetch "$PYTHON_URL" "$tarball" || fail "could not fetch the client Python"
  echo "$PYTHON_SHA256  $tarball" | sha256sum --check --quiet || fail "client Python checksum mismatch"
  rm -rf "$PYTHON_DIR"
  mkdir -p "$PYTHON_DIR"
  tar -xzf "$tarball" -C "$PYTHON_DIR" --strip-components=1 || fail "could not unpack the client Python"
  rm -f "$tarball"
  chown -R 0:0 "$PYTHON_DIR"
  chmod -R go-w "$PYTHON_DIR"
fi

# One virtualenv per wheel and requirements (so per extra), reused by every job in this pod.
ENV_DIR="$ENV_ROOT/$WHEEL_SHA256-$REQS_SHA256"
if [ ! -x "$ENV_DIR/bin/bench" ]; then
  rm -rf "$ENV_DIR"
  mkdir -p "$ENV_ROOT"
  install -d -o "$JOB_UID" -g "$JOB_UID" "$ENV_DIR"
  {
    job_exec "$PYTHON_DIR/bin/python3" -m venv "$ENV_DIR" \
      && job_exec "$ENV_DIR/bin/pip" install --quiet --no-cache-dir --require-hashes --no-deps \
        -r "$WORK_DIR/requirements.txt" \
      && job_exec "$ENV_DIR/bin/pip" install --quiet --no-cache-dir --no-deps "$WORK_DIR/$WHEEL_NAME" \
      && job_exec "$ENV_DIR/bin/pip" check
  } >>"$WORK_DIR/install.log" 2>&1 || {
    rm -rf "$ENV_DIR"
    fail_log "bench wheel install failed" "$WORK_DIR/install.log"
  }
  kill_job_processes
  chown -R 0:0 "$ENV_DIR"
  chmod -R go-w "$ENV_DIR"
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

# The value of NAME in PID 1's environment, on stdout (captured, never echoed); the same
# as start_engine.sh's.
proc1_value() {
  local kv
  while IFS= read -r -d '' kv; do
    if [ "${kv%%=*}" = "$1" ]; then
      printf '%s' "${kv#*=}"
      return 0
    fi
  done <"$PROC1_ENVIRON"
  return 0
}

# RunPod's pod variables that say where the pod runs (docs.runpod.io, Pods, "Environment
# variables"), by allow-list: never RUNPOD_API_KEY, PUBLIC_KEY, the public IP or port,
# or any other variable.
POD_HOST_VARS=(RUNPOD_DC_ID RUNPOD_POD_HOSTNAME RUNPOD_POD_ID RUNPOD_GPU_COUNT RUNPOD_CPU_COUNT)
pod_host() {
  local name value
  for name in "${POD_HOST_VARS[@]}"; do
    value="$(proc1_value "$name")"
    [ -z "$value" ] || echo "# loom-host $name $(plain "$value")"
  done
}

SMI_PID="" INFO_PID=""
trap 'for p in $SMI_PID $INFO_PID; do kill "$p" 2>/dev/null || true; done' EXIT
if [ "$SAMPLE_GPU" = 1 ]; then
  gpu_host >"$WORK_DIR/gpu-host.csv" || true
  pod_host >>"$WORK_DIR/gpu-host.csv" || true
  gpu_sampler >"$WORK_DIR/gpu-samples.csv" 2>>"$WORK_DIR/gpu.err" &
  SMI_PID=$!
  gpu_info >"$WORK_DIR/gpu-info.csv" 2>>"$WORK_DIR/gpu.err" &
  INFO_PID=$!
fi

rc=0
(cd "$WORK_DIR" && job_exec "$ENV_DIR/bin/bench" "${BENCH_CMD[@]}" \
  --in "$WORK_DIR/job.json" --out "$WORK_DIR/result.json") >>"$WORK_DIR/client.log" 2>&1 || rc=$?
kill_job_processes

stop_gpu_record
if [ "$SAMPLE_GPU" = 1 ]; then
  cat "$WORK_DIR/gpu-host.csv" "$WORK_DIR/gpu-info.csv" "$WORK_DIR/gpu-samples.csv" \
    >"$WORK_DIR/gpu.csv" || fail "could not join the GPU record"
fi
[ "$rc" -eq 0 ] || fail_log "bench ${BENCH_CMD[*]} exited $rc" "$WORK_DIR/client.log"

upload "$WORK_DIR/result.json" "$RESULT_URL" || fail "result upload failed"
if [ "$SAMPLE_GPU" = 1 ]; then
  upload "$WORK_DIR/gpu.csv" "$GPU_CSV_URL" || fail "GPU sample upload failed"
fi
echo "loom-job-done"
